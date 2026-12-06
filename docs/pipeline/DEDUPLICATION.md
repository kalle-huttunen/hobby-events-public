# Deduplication

> **Module:** Pipeline
> **Cross-cutting:** [Normalization](NORMALIZATION.md)

## Why Dedup Is Hard

The same BJJ seminar might appear on:
- gladiatorfactory.com ("GF Kesäleiri 2026")
- judoliitto.fi ("Gladiator Factory Summer Camp")
- hellokuopio.fi ("Kamppailulajien kesäleiri, Kuopio")
- Facebook Events ("Summer Camp @ Gladiator Factory")

Same event, four different titles, possibly slightly different times. The deduplicator must merge these without accidentally merging two *different* events that happen to share a date and city.

**The same event is on the same day, at the same time.** Every stage merges two events only when they are in the same city on the same local date, and either start at the same minute or at least one of them is all-day. Two timed events at different times are two events whatever their titles and descriptions: a timetable gives one class several times a day and the same class every week, with the same title and text each time.

**False merge is worse than false duplicate.** Showing the same event twice is annoying. Merging two different events into one loses data. When in doubt, keep both.

---

## Three Stages

### Stage 1: Exact Key Match

```python
# an event with a start time (since 2026-12-02)
dedup_key = sha256(lowercase(title) + "|" + date + "|" + HH:MM + "|" + lowercase(city))[:32]
# an all-day event (the form every key had before 2026-12-02)
dedup_key = sha256(lowercase(title) + "|" + date + "|" + lowercase(city))[:32]
```

`dedup_key_for` in `src/events/models.py`. The time is the hours and minutes of `starts_at`, the local wall clock the pipeline writes (normalization converts a start that carries a zone to the wall clock of the source's country, so `starts_at` never carries one, see `NORMALIZATION.md`). It is in the key because a timetable gives one class several times a day, and without it the second session of a day was dropped as a copy of the first.

Fast, deterministic, zero false positives. Catches identical listings across sources.

**Catches:** "BJJ Camp" at 10:00 on 2026-07-15 in Kuopio from source A and source B.
**Keeps apart:** "BJJ Camp" at 10:00 and at 18:00 on the same day (and so do Stages 2 and 3); an all-day "BJJ Camp" and a timed one on the same day (Stage 2 or 3 then merges them, see below).
**Misses:** "BJJ Camp" vs "BJJ Kesäleiri" (different titles), and the same event with two different start times.

**Keys stored before 2026-12-02.** A stored timed row keeps the key without the time until `events recompute-dedup-keys` has run (see `docs/DEPLOYMENT.md`). Until then `Deduplicator._is_known` also counts a timed event as stored when its old-form key (`legacy_dedup_key`) is the key of a stored timed row (`EventDatabase.get_timed_dedup_keys`). Nothing is stored twice on deployment, and a second session of such a row's title on its day in its city is held back as before the change. Such a row also holds back an all-day listing of the same title and day, whose key is the same old form, in Stage 1, until the recompute has run; after it, that pair meets only in Stage 2 or 3, which merge a timed and an all-day event of one day when their titles or texts are similar enough. Stored all-day keys are not asked for the old form, so a stored all-day event never holds back a timed one in Stage 1. The bridge goes once every deployment has recomputed its keys.

### Stage 2: Fuzzy Title Match

For events of this run on the **same date** in the **same city** that start at the **same minute**, or of which at least one is **all-day**, compare titles using Jaccard similarity on word tokens (`Deduplicator._can_be_same_event`). "Yoga  Class" and "Yoga Class", or "Jooga!" and "Jooga", at 10:00 and at 18:00 are two events; at the same minute they are one. A timed and an all-day listing of one day with similar titles (the same title included) are one. The index holds the events registered in this run (`register`), not the stored ones: stored events are found by Stage 1 and Stage 3.

```
similarity("Gladiator Factory Kesäleiri 2026", "GF Kesäleiri") = |intersection| / |union|
```

Tokenization strips Finnish/English noise words (ja, tai, and, the). Threshold: **0.6** (configurable).

**Catches:** Title variations, abbreviations, Finnish/English mixed names.
**Misses:** Completely different titles for the same event.

### Stage 3: Embedding Similarity

Live whenever a database is configured (the registry creates an `Embedder`). The text is title plus description, turned into a 256-dimension vector of character trigram counts (`Embedder` in `src/events/pipeline/dedup.py`; each trigram's bucket comes from a BLAKE2b digest, so a vector is the same in every process and stored vectors compare with new ones). Every inserted event gets its vector stored in `events.embedding` (pgvector). For a new event, `EventDatabase.find_similar_events` asks for stored events of the same city whose start is on the same local date and either at the same minute or of which one of the two is all-day, and whose cosine similarity is at least **0.85** (`embedding_threshold`). The date and time condition is in the query.

**Catches:** the same event under two titles at the same minute ("Kesäleiri Kuopio 2026" and "Lasten kesäleiri" with the same description), and a timed and an all-day listing of one day.
**Never merges:** an occurrence on another day, or another session of the same day, however similar its text.

Rows stored before 2026-12-01 (`ba9e7cc`) have vectors from a per-process hash and match no new vector reliably. The registry embeds only events it inserts, so Stage 3 misses those rows (Stage 1 still sees their keys) until `events recompute-embeddings` has given every stored row the vector the current `Embedder` computes from its stored title and description (`embedding_text`, the same text the pipeline embeds). Run it once after that change and again after any change to `Embedder`; when and how is in `docs/DEPLOYMENT.md`, "Recomputing stored embeddings". A database without pgvector disables Stage 3 (`find_similar_events` returns nothing).

---

## Threshold Tuning

| Threshold | Effect |
|-----------|--------|
| 0.4 | Aggressive — catches more duplicates, higher risk of false merges |
| 0.6 | Default — balanced |
| 0.8 | Conservative — only very similar titles merged |

**Changing the threshold requires human approval**.

### Test Cases for Threshold Changes

Before changing the threshold, verify these cases:

| Title A | Title B | Same Event? | Jaccard |
|---------|---------|-------------|---------|
| "BJJ Summer Camp" | "BJJ Summer Camp" | Yes | 1.0 |
| "GF Kesäleiri 2026" | "Gladiator Factory Kesäleiri" | Yes | ~0.5 |
| "Judo Seminar" | "Karate Seminar" | No | ~0.33 |
| "Kuopion tanssiviikko" | "Kuopio Dance Week" | Yes | ~0.2 (needs embedding) |
| "Aloittelijoiden BJJ" | "BJJ for Beginners" | Yes | ~0.2 (needs embedding) |

---

## Time Window

Fuzzy matching only compares events of the same date, at the same minute unless one is all-day, and within a **24-hour window** (configurable, `time_window_hours`; with the same-date rule it only matters when set below 24). An event on Monday and the same-titled event on Tuesday are different events: they may be recurring classes.

---

## Architecture

```
NormalizedEvent
    │
    ├─ Compute dedup_key (sha256 of title+date+HH:MM+city; all-day: title+date+city)
    │
    ├─ Stage 1: Is dedup_key (or, for a timed event, its old form among
    │           stored timed keys) in known keys?
    │   ├─ Yes → DUPLICATE (exact)
    │   └─ No → continue
    │
    ├─ Stage 2: Candidates of this run (same date + city), same minute or one all-day
    │   ├─ For each candidate: Jaccard similarity ≥ threshold?
    │   │   ├─ Yes → DUPLICATE (fuzzy)
    │   │   └─ No → continue
    │
    ├─ Stage 3 (database configured): stored events, same city + date,
    │           same minute or one all-day, cosine ≥ 0.85?
    │   ├─ Yes → DUPLICATE (embedding)
    │   └─ No → NEW
    │
    └─ Result: NEW → register in index, insert to DB, store its embedding
```

The deduplicator maintains two in-memory indexes:
- `_exact_keys: set[str]` — all known dedup keys (and `_stored_timed_keys`, the keys of stored timed rows, for the bridge)
- `_events_by_date_city: dict[str, list]` — events indexed by `date|city` for fuzzy lookup

The keys are loaded from the database at pipeline start; both indexes are updated as new events are registered. The fuzzy index starts empty in every run.

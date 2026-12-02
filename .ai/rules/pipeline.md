# Pipeline Rules

Domain-specific rules for modifying the event processing pipeline. The pipeline transforms raw source content into deduplicated, geocoded `NormalizedEvent` records.

**Pipeline flow:** Fetch → Extract → Normalize → Geocode → Deduplicate → Store

---

## Layer Responsibilities

Each layer has a single job. Don't mix concerns.

| Layer | Module | Input | Output | Concern |
|-------|--------|-------|--------|---------|
| Fetch | `fetchers/` | `SourceConfig` | `FetchResult` (raw content) | Transport only. No parsing. |
| Extract | `extractors/` | `FetchResult` + `SourceConfig` | `list[RawEvent]` | Parse content into events. No normalization. |
| Normalize | `pipeline/normalize.py` | `RawEvent` + `SourceConfig` | `NormalizedEvent` | Clean, parse dates/prices/cities, assign categories. |
| Geocode | `pipeline/geocode.py` | `NormalizedEvent` + `SourceConfig` | `NormalizedEvent` (with lat/lng) | Resolve addresses to coordinates. |
| Dedup | `pipeline/dedup.py` | `NormalizedEvent` | `DedupResult` (is_duplicate + metadata) | Detect duplicates. No modification. |
| Store | `db.py` | `NormalizedEvent` | DB row | Persist. Upsert on `dedup_key`. |

### Common Mistakes

- **Normalizing in extractors.** Extractors should return raw strings (`"15.6.2026"`, `"25€"`). The normalizer handles parsing.
- **Fetching in extractors.** If the extractor needs to follow links, that's a fetcher concern (pagination or multi-page fetch).
- **Deduplicating before normalization.** Dedup depends on normalized titles, dates, and cities. Raw data is too inconsistent.

---

## Normalization Rules

### Date Parsing Priority

The normalizer (`_parse_datetime`) loads date patterns from the country config (`config/countries/<country>.yaml`). It tries formats in this order:

1. **ISO 8601** — `2026-06-15T18:00:00+03:00` (from APIs)
2. **Country-specific formats** — defined in `date_patterns` in the country config (e.g., `DD.MM.YYYY` for Finland)
3. **Date without year** — defaults to current year
4. **dateutil fallback** — catches most other formats

Some locales use dots for times (`18.00`) — the normalizer converts to colons (`18:00`) before parsing.

### City Normalization

`_normalize_city()` maps known variants to canonical names using the `city_variants` table in the country config (`config/countries/<country>.yaml`). For example, the Finland config maps `hki` → `Helsinki`, `åbo` → `Turku`, etc.

Cities not in the map get title-cased. Missing cities fall back to `SourceConfig.location.default_city`, then to a country-specific unknown placeholder.

### Price Parsing

`_parse_price()` extracts:
- `price_cents`: integer (lowest price in cents) for filtering.
- `price_text`: original string for display.
- `is_free`: True if price is 0, or text matches free-indicator keywords from the country config (e.g., `maksuton`, `ilmainen`, `free` for Finland).

Some locales use comma as decimal separator (`12,50 €` → 1250 cents).

### Category Assignment

`_assign_categories()` keyword-matches against `title + description + config.tags`. Keywords are loaded from the country config and may include multiple languages. Falls back to `OTHER` if no keywords match.

When adding new category keywords:
- Add them to the country config's `category_keywords` section.
- Include the local language form(s) and English equivalents.
- Test against existing sources to avoid false positives.

---

## Deduplication Rules

**Safety Rule 3:** Every event passes through the deduplicator. No direct DB writes that bypass dedup.

### Three Stages

Every stage merges two events only in the same city on the same local date, and only when they start at the same minute or at least one of them is all-day. Two timed events at different times are two events, whatever their titles and texts.

1. **Exact match** — SHA-256 of `lowercase(title) | date | HH:MM | lowercase(city)` for a timed event, `lowercase(title) | date | lowercase(city)` for an all-day one (`dedup_key_for` in `models.py`; the time is the local wall clock, normalization converts a zoned start to the source country's zone). Until `events recompute-dedup-keys` has run, a stored timed row has the form without the time and also holds back the other sessions of its title on its day and an all-day listing of the same title and day (`docs/pipeline/DEDUPLICATION.md`).
2. **Fuzzy match** — Jaccard similarity on word tokens, against events registered in this run, same date+city, same minute or one all-day, within 24h window. Default threshold: 0.6.
3. **Embedding similarity** — cosine similarity of title+description vectors (pgvector, `events.embedding`) against stored events of the same city and date, same minute or one all-day, threshold 0.85. Live whenever a database is configured; the date and time condition is in the query (`EventDatabase.find_similar_events`).

### Threshold Tuning

| Threshold | Effect |
|-----------|--------|
| 0.4 | Aggressive — catches more duplicates but risks merging different events |
| 0.6 | Default — balanced |
| 0.8 | Conservative — fewer merges, more duplicates shown |

**Changing the threshold requires human approval.** A false merge (combining two different events) is worse than a false duplicate (showing the same event twice). See `agent-workflows.md` § "Agent Must Ask Human".

### When Dedup Goes Wrong

- **False merge:** Two different events at the same venue on the same day have similar titles. Fix: raise threshold or add distinguishing words to the title in normalization.
- **Missed duplicate:** Same event from two sources has very different titles (e.g., "Kesäleiri" vs "Summer Camp 2026"). Stage 3 catches it when the descriptions are alike and the two are at the same minute (or one is all-day); two listings of one event at different start times stay two events by design.

---

## Geocoding Rules

### Nominatim Usage

- **Rate limit:** 1 request/second (enforced by geopy's Nominatim client).
- **Cache:** In-memory dict keyed on `(address, city)`. Survives within a pipeline run but not across runs.
- **Country filter:** `country_codes` loaded from the country config (e.g., `["fi"]` for Finland).
- **Search string:** Concatenation of `address`, `location_name`, `city`, and country name from config.

### Fallback Order

1. Geocode the full search string.
2. If no result, try with just `city, <country name>`.
3. If still no result, use `SourceConfig.location.default_lat` / `default_lng` if set.
4. If nothing, leave `latitude`/`longitude` as None (event is still valid, just not spatially searchable).

### When to Skip Geocoding

Set `location.geocode: false` in the source config when:
- All events are at the same location (gym, club) — set `default_lat`/`default_lng` instead.
- The source already provides coordinates (some APIs do).

---

## Error Handling

### Per-Source Isolation

**Safety Rule 7:** One broken source must not crash the pipeline. The adapter catches all exceptions per-source and returns a `PipelineResult` with the error recorded.

### Per-Event Isolation

Within a source, a single bad event should not fail the batch:
- **Normalizer:** Returns `None` for events that can't be normalized (e.g., no parseable date). The adapter counts these as `error_count`.
- **Extractors:** Should catch per-event parse errors and skip the event, logging the error. Return as many valid events as possible.
- **Geocoder:** Falls back to defaults on failure. Never fails an event.

### Logging

All pipeline components use `structlog` with structured key-value pairs:

```python
logger.info("pipeline_complete", source=config.id, raw=10, normalized=8, new=6, dups=2)
logger.warning("normalize_failed", source=config.id, title="...", error="No parseable date")
logger.error("fetch_failed", source=config.id, url=config.url, status=500)
```

---

## Idempotency

**Safety Rule 8:** Running the same source twice produces the same result.

- The deduplicator prevents re-insertion of already-seen events within a run.
- The database uses `ON CONFLICT (dedup_key) DO UPDATE` — re-running updates fields but doesn't create new rows.
- Fetchers should return the same content for the same URL (assuming the source hasn't changed).

---

## Adding Pipeline Stages

If you need to add a new pipeline stage (e.g., language detection, image downloading):

1. Create a module in `src/events/pipeline/`.
2. The stage should take `NormalizedEvent` and return `NormalizedEvent` (or an enriched version).
3. Wire it into `AdapterRegistry.run_source()` in `src/events/adapter.py`, between the appropriate existing stages.
4. The stage must be **idempotent** — running it twice on the same event produces the same result.
5. The stage must **not fail the event** — fall back gracefully.
6. Export from `src/events/pipeline/__init__.py`.
7. Write tests and update docs.

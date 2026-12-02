# Architecture — Hobby Events Finland

## Overview

Event aggregation platform that collects hobby events from thousands of Finnish sources into a single searchable database. The system automatically discovers, classifies, onboards, and extracts events from websites, APIs, and calendar feeds across Finland.

**Current scale:** 1,227 source configs | 61 active sources | 4,739 events (2,617 future) | 50+ cities | 247 tests

```
Discovery Pipeline                    Event Pipeline                     Access Layer
──────────────────                    ──────────────                     ────────────

Lipas API ─────┐                      YAML Config ──→ Fetcher ──→ Extractor
Federation     │                         │              │            │
  lists ───────┼─→ URL Pool ──→ Classify │    ┌─────────┤      ┌─────┤
Municipality   │     2,262      (Haiku)  │    │ HTTP    │      │ LLM │
  scan ────────┘   candidates    │       │    │ Playwright     │ iCal│   REST API
                                 │       │    │ API     │      │ JSON│   (/api/v1)
                         ┌───────┘       │    │ iCal    │      │ map │      │
                         │               │    └─────────┘      └─────┘      │
                    Onboard              │         │                │     Browser UI
                    (auto-generate       │         ▼                │     (localhost:8000)
                     YAML configs)       │    Raw Events            │
                         │               │         │                │
                         ▼               │         ▼                │
                    config/sources/      │    Normalize              │
                    *.yaml (1,219)       │    (dates, cities,       │
                                         │     categories)          │
                                         │         │                │
                                         │         ▼                │
                                         │    Geocode               │
                                         │    (Nominatim + cache)   │
                                         │         │                │
                                         │         ▼                │
                                         │    Deduplicate           │
                                         │    (exact + fuzzy +      │
                                         │     embedding)           │
                                         │         │                │
                                         │         ▼                │
                                         │    PostgreSQL + PostGIS  │
                                         │    (events, geocode_cache,
                                         │     source_runs,         │
                                         │     source_inventory,    │
                                         │     page_hashes)         │
```

---

## Directory Structure

```
hobby-events/
├── config/
│   ├── sources/                 # 1,227 YAML adapter configs (one per source)
│   │   ├── helsinki-linkedevents.yaml    # API source
│   │   ├── suomisport.yaml              # API source (3,148 events)
│   │   ├── kideapp.yaml                 # API source (867 events)
│   │   ├── judoliitto.yaml              # iCal source
│   │   ├── painiliitto.yaml             # HTTP+LLM source
│   │   ├── kunta-*.yaml                 # 145 municipality configs
│   │   ├── visit*.yaml                  # City/regional visit portals
│   │   └── ... (900+ auto-discovered)
│   ├── countries/               # Country-specific locale configs
│   │   └── finland.yaml         # Finnish months, cities, keywords, paths
│   └── discovery_state.json     # Discovery pipeline state (2,262 candidates)
│
├── src/events/
│   ├── models.py                # Pydantic models: SourceConfig, RawEvent, NormalizedEvent
│   ├── adapter.py               # AdapterRegistry: loads configs, runs pipeline per source
│   ├── config.py                # Shared config: .env loading, get_dsn(), fetch tunables, model names, time_ago()
│   ├── country.py               # CountryConfig model + YAML loader
│   ├── cli.py                   # Typer CLI: run, status, sources, serve, discover, validate
│   ├── api.py                   # FastAPI REST API + browser UI
│   ├── db.py                    # PostgreSQL + PostGIS (asyncpg)
│   ├── maintenance.py           # Source health checker + chronic failure detection
│   ├── config_generator.py      # Auto-generate YAML from URLs
│   │
│   ├── fetchers/                # Layer 1: Get raw content
│   │   ├── base.py              # FetchResult dataclass + Fetcher protocol
│   │   ├── gate.py              # Request gate: robots.txt, per-host delay, retries
│   │   ├── http.py              # Static HTML (pagination: next_link, page_param)
│   │   ├── playwright.py        # JS-rendered pages (wait_selector, scroll)
│   │   ├── api.py               # REST APIs (cursor + page_param pagination)
│   │   └── ical.py              # iCal/webcal feeds
│   │
│   ├── extractors/              # Layer 2: Parse content → RawEvent[]
│   │   ├── llm.py               # Claude-based extraction (Haiku 5.5 by default)
│   │   ├── ical.py              # iCal VEVENT parsing, recurring events expanded 90 days ahead (free)
│   │   └── json_map.py          # API field mapping with dot notation (free)
│   │
│   ├── pipeline/                # Layer 3: RawEvent → NormalizedEvent
│   │   ├── normalize.py         # Dates, cities, categories, prices
│   │   ├── dedup.py             # 3-stage: exact key + fuzzy Jaccard + embedding
│   │   └── geocode.py           # Nominatim with DB cache + rate limiting (country-aware)
│   │
│   ├── discovery/               # Layer 0: Find sources automatically
│   │   ├── models.py            # URLCandidate, ClassificationResult, OnboardingResult
│   │   ├── seeds.py             # Lipas API, federation member lists
│   │   ├── classifier.py        # Haiku-based site classification
│   │   ├── prober.py            # Site probing: API, iCal, WP REST, platform detection
│   │   ├── onboarder.py         # Auto-generate configs + validate (uses prober)
│   │   └── orchestrator.py      # Full pipeline: seed → classify → onboard
│   │
│   └── static/
│       └── index.html           # Event browser UI (single page, click-to-expand)
│
├── tests/
│   ├── test_pipeline.py         # Normalization, dedup, price parsing (19 tests)
│   ├── test_extractors.py       # json_map, iCal extraction (12 tests)
│   ├── test_fetchers.py         # HTTP, API, iCal fetchers (7 tests)
│   └── test_discovery.py        # Prober, onboarder, classification (12 tests)
│
├── docs/
│   ├── ARCHITECTURE.md          # This file
│   ├── AUTONOMOUS_EXPANSION.md  # Full autonomous expansion design (5 phases)
│   ├── COUNTRY_EXPANSION_PLAN.md # Country config system design
│   ├── discovery/
│   │   ├── DISCOVERY_PIPELINE.md
│   │   └── SOURCE_DISCOVERY_STRATEGY.md  # Source taxonomy + outreach strategy
│   └── tasks/
│       └── CURRENT_TASK_01.md   # Remaining country-agnostic work
│
├── deploy/
│   ├── events-api.service       # systemd: REST API server
│   ├── events-scheduled.service # systemd: pipeline run (oneshot)
│   └── events-scheduled.timer   # systemd: every 4 hours
│
├── Dockerfile                   # Python 3.12 + Playwright
├── docker-compose.yaml          # PostgreSQL + PostGIS + pgvector
├── pyproject.toml               # Python 3.12+, 20 dependencies
├── .env                         # ANTHROPIC_API_KEY, DATABASE_URL
└── CLAUDE.md                    # Project rules and coding standards
```

---

## Data Flow

### 1. Source Config (YAML)

Every source is a YAML file. Adding a new source = adding a file. No code changes.

```yaml
id: suomisport
name: "SuomiSport"
url: "https://www.suomisport.fi/api/public/v3/"
fetch:
  method: api              # http | playwright | api | ical
  max_pages: 70
  pagination: page_param   # cursor | page_param | next_link | scroll
api:
  base_url: "https://www.suomisport.fi/api/public/v3"
  endpoint: "/event"
  params: { size: "50" }
  response_path: "content"
  field_map:
    title: "name"
    start_date: "startDateTime"
    city: "municipalityNameFi"
extract:
  method: json_map         # llm | ical | json_map
location:
  default_city: ""
  geocode: false
schedule: "0 */6 * * *"
enabled: true
tags: [sports, nationwide, platform]
```

### 2. Fetch → Extract → Normalize → Geocode → Dedup → Store

```
SourceConfig
    │
    ├─ api    → ApiFetcher    → JsonMapExtractor  ─┐
    ├─ ical   → IcalFetcher   → IcalExtractor     ├─→ RawEvent[]
    ├─ http   → HttpFetcher   → LlmExtractor      │      │
    └─ playwright → PlaywrightFetcher → LlmExtractor┘      │
                                                           ▼
                                                    normalize_event()
                                                    (dates, cities, categories)
                                                           │
                                                           ▼
                                                    geocode_event()
                                                    (Nominatim + DB cache)
                                                           │
                                                           ▼
                                                    dedup.check()
                                                    Stage 1: exact key (SHA-256)
                                                    Stage 2: fuzzy Jaccard (0.6 threshold)
                                                    Stage 3: embedding cosine (pgvector, 0.85)
                                                    (2 and 3: same day, same minute
                                                     unless one is all-day)
                                                           │
                                                           ▼
                                                    db.upsert_batch()
                                                    (ON CONFLICT dedup_key DO UPDATE,
                                                     one transaction per source)
```

The exact key (Stage 1) is title, date, start time and city for an event with a start time, and title, date and city for an all-day event (`dedup_key_for` in `src/events/models.py`, since 2026-12-02). Two sessions of one title on one day in one city are two events; the same title at the same minute on the same day in the same city is one, from any source. Stage 2 (events of this run) and Stage 3 (stored events with an embedding, asked through `find_similar_events` with the date and time in the query) compare only events of the same city and local date that start at the same minute or of which one is all-day, so neither merges two sessions of a day or two occurrences of a weekly class. Rows stored before 2026-12-02 keep the key without the time until `events recompute-dedup-keys` has run; until then `Deduplicator._is_known` also counts a timed event as stored when its old-form key (`legacy_dedup_key`) is the key of a stored timed row, so nothing is stored twice, and a second session of such a row's title on its day, and an all-day listing of the same title and day, are held back as before. The keys are computed on the local wall clock: normalization converts a start with a zone to the source country's zone, so `starts_at` never carries one.

### 3. Cost Optimization

```
Page fetched (free)
    │
    ├─ Hash unchanged? → Skip (free) ← change detection
    │
    ├─ iCal source? → Parse directly (free)
    │
    ├─ API source? → json_map (free)
    │
    └─ HTML source → LLM extraction (~$0.01/page with Haiku)
                     ├─ Future events only (prompt optimization)
                     ├─ CSS selector scoping (reduce tokens)
                     └─ 8K char max for dry-runs
```

### 4. Concurrent Runs

`AdapterRegistry.run_many` (used by `events run` and `events run --scheduled`; `events run --source` runs one source through `run_source`) splits each source run in two steps:

- `_fetch_and_extract`: fetch, page-hash check, extraction. It never raises; an exception becomes an entry in the result's errors.
- `_process`: normalize, geocode, dedup, store, embed, then `record_run`.

Sources are taken in batches of `EVENTS_CONCURRENCY` (default 5, `--concurrency`/`-j` overrides it). The `_fetch_and_extract` steps of a batch run at once; then `_process` runs for each source of the batch, one at a time, in the order of the source list. Deduplication therefore gives the same result as a serial run, whichever source finished fetching first. The next batch starts after the previous one is processed. Geocoding, dedup and storing stay serial.

`_process` runs for every enabled source, so every run is recorded in `source_runs`: a failed fetch or extraction as a failed run with its error, an unchanged page as a successful run with zero counts. For `llm` and `smart` sources the page hash is written before extraction; when extraction or storing then fails, the hash is cleared (`last_changed` stays) and the next run extracts the page again.

A failed LLM call, a refusal, an answer cut off before one complete event, or an answer that is not a JSON array of objects (`llm_error: unreadable answer`, category `llm_answer`) raises `LlmError` (`llm_error: ...`), so it is an error on the source, never "no events". The Anthropic SDK client retries passing faults itself (two retries); the extractor adds no retries of its own. `events health --auto-fix` disables a source after three consecutive failures, except when the latest error is in the category `llm`, `timeout`, `connection`, `http_5xx` or `rate_limited` (`llm_answer` is not among them: it is about the page). A source whose runs succeed without events fails nothing; `events health` lists it as silent once it has brought no event for 30 days (`--silent-days`), and leaves it enabled.

### 5. Request Gate

Every request to a website or data API goes through `gate.get` / `gate.head` in `src/events/fetchers/gate.py`: the fetchers, discovery, the config generator and the maintenance URL check.

- **robots.txt** is fetched once per origin for the agent `HobbyEventsFI`, shared by concurrent callers, and read with `protego` by RFC 9309: the longest matching rule wins (`Allow` on a tie), `*` and `$` are special in paths, and a `User-agent: HobbyEventsFI` group replaces the `*` group. A robots.txt that answers 404 or another 4xx allows everything. A disallowed URL is never requested: the source fails with `robots_disallowed` (category `robots`, not healable). A robots.txt that answers 5xx or 429 raises `robots_unreachable` and the site is skipped for that run. Data API requests pass `check_robots=False`, and so does `IcalFetcher` for a Google Calendar public iCal address (`https://calendar.google.com/calendar/ical/<id>/public/basic.ics` only), a feed the calendar's owner published for other applications ([37083](https://support.google.com/calendar/answer/37083), [37648](https://support.google.com/calendar/answer/37648)); the reason is in `docs/sources/CONFIG_REFERENCE.md`.
- **Per-host delay:** `EVENTS_MIN_DELAY` (1.0 s), `EVENTS_PLAYWRIGHT_MIN_DELAY` (2.0 s) for Playwright page loads; at most `EVENTS_PLAYWRIGHT_CONCURRENCY` (1) browsers at once.
- **Retries:** timeouts, connection and read errors, 5xx and 429, up to `EVENTS_FETCH_RETRIES` (2) times. After a 429 every later request to that host waits out the pause (a numeric `Retry-After`, capped at 30 s).
- **User-Agent:** `config.user_agent()`, which names `EVENTS_CONTACT` when it is set.

Limits: the delay holds within one process. Only the URL handed to the gate is checked against robots.txt: for a Playwright source the page URL, not the requests the page makes on its own, and no redirect target. `Crawl-delay` is not read. Geocoding goes to Nominatim through geopy, outside the gate, with the geocoder's own 1.1 s limiter.

---

## Database Schema

```sql
-- Core event storage (8 tables total)
events (
    id, dedup_key, title, description,
    starts_at, ends_at, is_all_day,
    location_name, address, city, latitude, longitude, geom,
    price_text, price_cents, is_free, registration_url,
    categories[], age_group, organizer, image_url,
    source_id, source_url, source_event_id, fts_config,
    embedding vector(256),  -- pgvector (optional)
    created_at, updated_at
)

-- Indexes: temporal, spatial (GIST), FTS (each event's fts_config), categories (GIN), dedup_key

-- Supporting tables
geocode_cache    (address_key, latitude, longitude, created_at)
source_runs      (source_id, started_at, duration, raw/new/error counts, success)
source_inventory (source_id, name, url, fetch/extract method, city, enabled, tags)
page_hashes      (source_id, content_hash, last_changed, last_checked)

-- Extensions
postgis          -- spatial queries (ST_DWithin, ST_MakePoint)
vector           -- pgvector for embedding dedup (optional)
```

---

## Country Configuration

All locale-specific behavior is driven by `config/countries/{country}.yaml`:

```yaml
# config/countries/finland.yaml
id: finland
languages: [fi, en, sv]
timezone: Europe/Helsinki              # IANA zone; iCal times in UTC or another zone are written in it
country_codes: [fi]                    # Geocoding
months: { tammikuu: 1, ... }           # Date parsing
city_variants: { Helsinki: [hki, helsingfors], ... }  # City normalization
category_keywords: { sports: [urheilu, sport, ...], ... }
fts_config: finnish                   # Full-text search: a PostgreSQL 16 configuration (pg_ts_config); simple if none
discovery:
  event_paths: [/tapahtumat, /events, /ajankohtaista, ...]
  municipality_domains: ["www.{name}.fi", "{name}.fi"]
llm:
  geocode_suffix: "Finland"
```

Adding a new country = creating one YAML file. No code changes needed.

---

## Discovery Pipeline

```
Seeds (free)                    Classify (Haiku, $0.0001/site)     Onboard (mostly free)
────────────                    ──────────────────────────────     ─────────────────────

Lipas API ──────┐               Fetch homepage                     Probe for API (free)
(sports venues) │               Extract nav + meta                     │
                │               Send to Haiku:                     Probe for iCal (free)
Federation      ├─→ 2,262      "Has events?                           │
member lists    │   URLs        Has both calendar                  Probe for WP REST (free)
                │               AND news pages?"                       │
Municipality    │                   │                              Check date regex (free)
scan            │                   ├─ Yes (1,432) ──→ Onboard         │
scan            │                   │                              Scan ALL event paths
(from config)───┘                   └─ No (830)                    per site (/tapahtumat,
                                                                   /ajankohtaista, /kalenteri)
                                                                       │
                                                                   Generate YAML config
                                                                   per page with smart hints:
                                                                   - calendar → "Event calendar"
                                                                   - news → "Extract only upcoming events"
                                                                   - courses → "Courses/classes page"
                                                                       │
                                                                   957 auto-enabled
```

### Key Discovery Patterns

1. **Regional aggregators replace many individual sources** — one config for `tapahtumat.pohjois-karjala.fi` covers 13 municipalities
2. **Platform clustering** — one vendor email (e.g. Eventz.today) unlocks all cities on that platform
3. **Free extraction hierarchy** — always try: API → iCal → WP REST → regex → LLM (last resort)
4. **Multi-page scanning** — sites often have events on both `/tapahtumat/` (calendar) AND `/ajankohtaista/` (news with camps/competitions)

---

## CLI Commands

```bash
# Pipeline
events run                           # Run all enabled sources
events run --source suomisport       # Run one source
events run --scheduled               # Only run sources whose cron is due
events run -j 10                     # Fetch and extract 10 sources at once (default 5)
events run --dry-run                 # Extract without saving to DB

# Monitoring
events status                        # Source health dashboard (last run stats)
events sources                       # Full inventory (1,219 sources + stats)
events list-sources                  # Simple table of all configs
events validate                      # Validate all YAML configs

# Discovery
events discover seeds                # Collect seed URLs (Lipas + federations)
events discover classify --limit 500 # Classify candidates with Haiku
events discover onboard --limit 200  # Auto-generate + test configs
events discover run                  # Full pipeline: seed → classify → onboard
events discover status               # Show candidate pool stats

# Other
events serve                         # Start REST API + browser UI on :8000
events init-db                       # Create/update database schema
events generate-config <url>         # Generate starter YAML for a URL
```

---

## REST API

```
GET /                              # Event browser UI
GET /api/v1/health                 # Status + event/source counts
GET /api/v1/events                 # Search: city, category, q (FTS), dates, free_only
GET /api/v1/events/nearby          # Spatial: lat, lng, radius_km
GET /api/v1/events/cities          # City breakdown with counts
GET /api/v1/events/categories      # Category breakdown with counts
GET /api/v1/sources                # Source inventory with event stats
```

---

## Active Free Sources (zero ongoing cost)

| Source | Type | Events | Update Frequency |
|--------|------|--------|-----------------|
| SuomiSport | REST API | ~3,148 | Every 6 hours |
| Helsinki LinkedEvents | REST API | ~2,680 | Every 4 hours |
| Kide.app | REST API | ~867 | Every 6 hours |
| 35 iCal feeds (municipalities, clubs) | iCal | ~850 | Daily/weekly |
| 5 city visit portals (Playwright+LLM) | LLM | ~50 | Weekly |
| 6 federation sources (HTTP+LLM) | LLM | ~80 | Weekly |
| **Total active** | **61 sources** | **~4,739** | |

## Pending Sources (need LLM credits to activate)

| Category | Count | Est. events | Est. cost (first run) |
|----------|-------|-------------|----------------------|
| Auto-discovered clubs/gyms | ~900 | ~2,000 | ~$9 |
| Municipality event pages (HTTP+LLM) | ~125 | ~1,200 | ~$1.25 |
| Regional visit portals | ~8 | ~300 | ~$0.50 |
| **Total pending** | **~1,033** | **~3,500** | **~$10.75** |

With change detection, subsequent runs cost ~$2-3/week (only re-extract pages that changed).

---

## Tech Stack

- **Python 3.12+** with asyncio throughout
- **Pydantic v2** for all data models and config validation
- **httpx** for async HTTP (fetchers, probing, discovery)
- **Playwright** for JS-rendered pages (Eventz platform, some city portals)
- **Anthropic Claude** (Haiku 5.5 for extraction, classification and onboarding by default; model names from `EVENTS_LLM_MODEL`, `EVENTS_CLASSIFIER_MODEL`; `EVENTS_LLM_MODEL=claude-haiku-4-5-20251001` goes back to Haiku 4.5)
- **PostgreSQL 16 + PostGIS** for spatial queries and full-text search in each country's language
- **pgvector** for embedding-based dedup (optional)
- **FastAPI + uvicorn** for REST API and browser UI
- **asyncpg** for async database access
- **structlog** for structured logging
- **croniter** for schedule-based source execution
- **geopy** for Nominatim geocoding with rate limiting
- **BeautifulSoup + lxml** for HTML parsing and CSS selector analysis
- **PyYAML** for source config and country config loading

## Deployment

- **Docker**: `Dockerfile` with Python 3.12 + Playwright
- **Docker Compose**: PostgreSQL + PostGIS + pgvector
- **systemd**: `events-api.service` (REST API), `events-scheduled.timer` (pipeline every 4h)
- **Config**: `.env` file for `ANTHROPIC_API_KEY`, `DATABASE_URL`, `EVENTS_CONTACT` and the fetch and model settings listed in `.env.example`

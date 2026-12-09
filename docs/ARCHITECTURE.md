# Architecture: Hobby Events

## Overview

Multi-country event aggregation platform that collects hobby events from thousands of sources into a single searchable database. Country-specific behavior (date formats, month names, city aliases, category keywords, full-text search stemming, geocoding scope, and discovery seeds) is driven by YAML configs under `config/countries/`.

**Current scale:** 1,342 source configs (1,228 Finland, 114 Estonia) | 1,314 active sources | 76 deterministic free sources + 1,266 smart/LLM HTML sources | 617 tests

```
Discovery Pipeline                    Event Pipeline                     Access Layer
──────────────────                    ──────────────                     ────────────

Country seeds ──┐                     YAML Config ──→ Fetcher ──→ Extractor
Federation      │                        │              │            │
  lists ────────┼─→ URL Pool ──→ Classify│    ┌─────────┤      ┌─────┤
Registers &     │   (per country, (Haiku)│    │ HTTP    │      │Smart│
municipality    │    5K-15K URLs)   │    │    │ Playwright     │ iCal│   REST API
  scan ─────────┘                   │    │    │ API     │      │ JSON│   (/api/v1)
                          ┌─────────┘    │    │ iCal    │      │ map │      │
                          │              │    └─────────┘      │JSON-│      │
                     Probe & Onboard     │         │           │ LD  │   Browser UI
                     (auto-generate      │         ▼           └─────┘   (localhost:8000)
                      YAML + dry-run)    │    Raw Events
                          │              │         │
                          ▼              │         ▼
                     config/sources/     │    Normalize
                     *.yaml (1,342)      │    (dates, cities,
                                         │     categories, tz)
                                         │         │
                                         │         ▼
                                         │    Geocode
                                         │    (Nominatim + cache,
                                         │     country-scoped)
                                         │         │
                                         │         ▼
                                         │    Deduplicate
                                         │    (exact + fuzzy +
                                         │     embedding)
                                         │         │
                                         │         ▼
                                         │    PostgreSQL + PostGIS
                                         │    (events, geocode_cache,
                                         │     source_runs,
                                         │     source_inventory,
                                         │     page_hashes)
```

---

## Directory Structure

```
hobby-events/
├── config/
│   ├── sources/                 # 1,342 YAML adapter configs (1,228 Finland, 114 Estonia)
│   │   ├── helsinki-linkedevents.yaml    # REST API source (Finland)
│   │   ├── suomisport.yaml              # REST API source (nationwide sports)
│   │   ├── kideapp.yaml                 # REST API source (student/hobby tickets)
│   │   ├── judoliitto.yaml              # iCal source
│   │   ├── ee-*.yaml                    # 114 Estonian municipality, federation, and club sources
│   │   ├── kunta-*.yaml                 # Municipality event page configs
│   │   └── ... (auto-discovered clubs, venues, and regional portals)
│   ├── countries/               # Country-specific locale and discovery configs
│   │   ├── finland.yaml         # Finnish months, cities, keywords, FTS, PRH/Lipas seeds
│   │   └── estonia.yaml         # Estonian months, cities, keywords, FTS, municipality/curated seeds
│   └── discovery_state.json     # Discovery candidate pool state
│
├── src/events/
│   ├── models.py                # Pydantic models: SourceConfig, RawEvent, NormalizedEvent
│   ├── adapter.py               # AdapterRegistry: batched fetch/extract, serial normalize/dedup/store
│   ├── config.py                # Shared config: .env loading, get_dsn(), fetch tunables, user_agent()
│   ├── country.py               # CountryConfig model + cached YAML loader
│   ├── cli.py                   # Typer CLI: run, status, sources, serve, discover, heal, outreach, validate
│   ├── api.py                   # FastAPI REST API + browser UI
│   ├── db.py                    # PostgreSQL + PostGIS + pgvector (asyncpg)
│   ├── maintenance.py           # Source health checker + error categorization
│   ├── config_generator.py      # Starter YAML generator from a URL
│   │
│   ├── fetchers/                # Layer 1: Get raw content
│   │   ├── base.py              # FetchResult dataclass + Fetcher protocol
│   │   ├── gate.py              # Request gate: robots.txt (protego), per-host delay, retries
│   │   ├── http.py              # Static HTML (pagination: next_link, page_param)
│   │   ├── playwright.py        # JS-rendered pages (wait_selector, scroll)
│   │   ├── api.py               # REST APIs (cursor + page_param pagination)
│   │   └── ical.py              # iCal/webcal feeds
│   │
│   ├── extractors/              # Layer 2: Parse content → RawEvent[]
│   │   ├── smart.py             # Cost-tiered cascade: JSON-LD → CSS template → auto-CSS → Haiku
│   │   ├── jsonld.py            # Schema.org Event JSON-LD extraction (free)
│   │   ├── css_template.py      # Configured CSS container + field selector extraction (free)
│   │   ├── quality.py           # QualityGate validating Stages 1–3 before short-circuiting
│   │   ├── html_clean.py        # Noise stripping + country-aware date DOM scoping
│   │   ├── llm.py               # Claude Haiku extraction with unscoped retry on scoping loss
│   │   ├── ical.py              # iCal VEVENT parsing, recurring events expanded 90 days ahead (free)
│   │   └── json_map.py          # API field mapping with dot notation (free)
│   │
│   ├── pipeline/                # Layer 3: RawEvent → NormalizedEvent
│   │   ├── normalize.py         # Country-aware dates, timezone wall-clock conversion, cities, categories
│   │   ├── dedup.py             # 3-stage: exact key + fuzzy Jaccard + pgvector embedding
│   │   └── geocode.py           # Nominatim with DB cache, 1.1 s limiter, country YAML lookup, user_agent()
│   │
│   ├── discovery/               # Layer 0: Find sources automatically
│   │   ├── models.py            # URLCandidate, ClassificationResult, OnboardingResult
│   │   ├── seeds.py             # COUNTRY_SEEDS registry (Lipas, federations, registers, search)
│   │   ├── classifier.py        # Haiku-based site classification
│   │   ├── prober.py            # Site probing: API, iCal, JSON-LD, WP REST, platform detection
│   │   ├── onboarder.py         # Auto-generate configs + dry-run validation
│   │   └── orchestrator.py      # Full pipeline: seed → classify → onboard
│   │
│   ├── expansion/               # Municipality & regional coverage helpers
│   │   └── municipality_scanner.py
│   │
│   ├── healing/                 # Layer 5: Self-healing broken sources
│   │   ├── models.py            # FailureDiagnosis, HealAttempt, HealResult
│   │   ├── detector.py          # Chronic healable-failure detection
│   │   ├── diagnoser.py         # Headless Claude diagnosis against live HTML
│   │   ├── validator.py         # Dry-run verification of proposed YAML patch
│   │   └── healer.py            # Orchestrator with .yaml.bak backup + heal_log recording
│   │
│   ├── outreach/                # Structured feed & API outreach workflow
│   │   ├── models.py            # ContactCandidate, OutreachMessage, ReplyAction
│   │   ├── researcher.py        # Organization contact discovery
│   │   ├── drafter.py           # Feed/API request drafting
│   │   ├── mailer.py            # Outbound delivery adapter
│   │   └── reply_processor.py   # Inbound feed URL extraction
│   │
│   └── static/
│       └── index.html           # Event browser UI (single page, click-to-expand)
│
├── tests/                       # 24 test modules (617 tests)
│   ├── test_adapter.py          # Batching, page hashes, error recording, geocode cache flush
│   ├── test_api.py              # FastAPI search, FTS, spatial, source endpoints
│   ├── test_country.py          # Country YAML schema, FTS validation, yearless_past_days
│   ├── test_db.py               # PostGIS + FTS + dedup storage integration
│   ├── test_discovery.py        # Prober, onboarder, classification, Estonia discovery
│   ├── test_gate.py             # RFC 9309 robots.txt, per-host rate limits, retry backoff
│   ├── test_healing.py          # Detector, diagnoser, validator, healer workflow
│   ├── test_llm_extractor.py    # Streaming/block parsing, unscoped retry, LlmError handling
│   ├── test_outreach.py         # Outreach researcher, drafter, reply processing
│   ├── test_pipeline.py         # Dates, time ranges, rollover, locale isolation, geocoder, dedup
│   ├── test_smart_extractor.py  # Cascade order, QualityGate, slash & month-name date detection
│   └── ... (13 additional extractor, CLI, config, and maintenance suites)
│
├── docs/
│   ├── ARCHITECTURE.md          # This file
│   ├── diagrams/                # Pipeline, smart cascade, and discovery SVG diagrams
│   ├── discovery/               # Discovery pipeline & source strategy docs
│   ├── extractors/              # Smart & LLM extraction deep dives
│   ├── healing/                 # Self-healing architecture
│   ├── outreach/                # Outreach design doc
│   ├── pipeline/                # Normalization, dedup, and geocoding docs
│   └── sources/                 # Adding sources & YAML config reference
│
├── deploy/
│   ├── events-api.service       # systemd: REST API server
│   ├── events-scheduled.service # systemd: pipeline run (oneshot)
│   └── events-scheduled.timer   # systemd: every 4 hours
│
├── Dockerfile                   # Python 3.12 + Playwright
├── docker-compose.yaml          # PostgreSQL + PostGIS + pgvector
├── pyproject.toml               # Python 3.12+ dependencies and CLI entrypoint
└── .env.example                 # ANTHROPIC_API_KEY, DATABASE_URL, EVENTS_CONTACT, tunables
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
    ├─ api        → ApiFetcher        → JsonMapExtractor ──────────────────┐
    ├─ ical       → IcalFetcher       → IcalExtractor ─────────────────────┼─→ RawEvent[]
    ├─ http       → HttpFetcher       ─┐                                   │      │
    └─ playwright → PlaywrightFetcher ─┴─→ SmartExtractor / LlmExtractor ──┘      │
                                            ├─ 1. JsonLdExtractor  ─┐             │
                                            ├─ 2. CssTemplate      ─┼─→ QualityGate
                                            ├─ 3. Auto-CSS         ─┘    (pass → done)
                                            └─ 4. LlmExtractor (if dates exist)   │
                                                                                  ▼
                                                                           normalize_event()
                                                                           (dates, tz, cities, categories)
                                                                                  │
                                                                                  ▼
                                                                           geocode_event()
                                                                           (Nominatim + DB cache, country YAML)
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
Page fetched (free, via RequestGate)
    │
    ├─ Hash unchanged? → Skip extraction (free, recorded as 0-event run)
    │
    ├─ API / iCal / JSON-LD source? → Deterministic parser (free)
    │
    └─ HTML source (method: smart or llm)
         ├─ Stages 1–3 (smart): JSON-LD → CSS template → auto-CSS
         │    └─ Validated by QualityGate; passing result returns at zero LLM cost
         ├─ Date guard (smart): skip LLM when page has 0 date matches (dotted, slash, ISO, month names)
         └─ Stage 4: Claude Haiku (~$0.01/page)
              ├─ Noise stripping + DOM scoping to date-containing blocks
              └─ Unscoped retry when ≥5 dates appear on page and scoped pass returned ≤1 event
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
Seeds (free, per country)       Classify (Haiku, $0.0001/site)     Onboard (mostly free)
─────────────────────────       ──────────────────────────────     ─────────────────────

Lipas & curated ─┐              Fetch homepage                     Probe for API / WP REST (free)
  portals        │              Extract nav + meta                     │
                 │              Send to Haiku:                     Probe for iCal / JSON-LD (free)
Federation       ├─→ 5K–15K    "Has upcoming events?                   │
  member lists   │    URLs      Calendar and news URLs?"           Default HTML → method: smart
                 │                  │                                  │
Registers &      │                  ├─ Yes (~40%) ──→ Onboard      Scan configured event paths
municipality     │                  │                              (/tapahtumat, /uritused, /events)
  scan ──────────┘                  └─ No (~60%)                       │
                                                                   Generate YAML + dry-run test
                                                                       │
                                                                   1,342 configs (1,314 active)
```

### Key Discovery Patterns

1. **Regional aggregators replace many individual sources:** one config for `tapahtumat.pohjois-karjala.fi` covers 13 municipalities.
2. **Platform clustering:** one vendor integration or outreach agreement unlocks every city on that platform.
3. **Free extraction hierarchy:** always try API → iCal → JSON-LD → CSS template → auto-CSS → LLM (last resort).
4. **Multi-page scanning:** sites often publish events on both `/tapahtumat/` (calendar) and `/ajankohtaista/` (news with camps and competitions).

---

## CLI Commands

```bash
# Pipeline
events run                           # Run all enabled sources
events run --source suomisport       # Run one source
events run --scheduled               # Only run sources whose cron is due
events run -j 10                     # Fetch and extract 10 sources at once (default 5)
events run --dry-run                 # Extract without saving to DB

# Monitoring & self-healing
events status                        # Source health dashboard (last run stats)
events sources                       # Full inventory (1,342 sources + stats)
events list-sources                  # Simple table of all configs
events validate                      # Validate all source and country YAML configs
events health                        # Detect chronic failures and silent sources
events heal                          # Diagnose and dry-run self-healing patches

# Discovery
events discover seeds                # Collect seed URLs for configured countries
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

## Source Inventory (1,342 YAML configs)

### By Extraction Strategy

| Extraction method | Configs | Active | Cost per run | Typical sources |
|-------------------|---------|--------|--------------|-----------------|
| `json_map` (REST API) | 7 | 4 | Free | SuomiSport, Helsinki LinkedEvents, Kide.app |
| `ical` (.ics / webcal) | 58 | 41 | Free | Municipality, federation, and club calendar feeds |
| `jsonld` (Schema.org Event) | 11 | 11 | Free | Event pages embedding structured JSON-LD |
| `smart` (free cascade → Haiku) | 111 | 111 | Free → ~$0.01 | Newly onboarded Finnish and Estonian HTML pages |
| `llm` (Claude Haiku with hash skip) | 1,155 | 1,147 | $0 unchanged / ~$0.01 changed | Unstructured club, venue, and municipal HTML pages |
| **Total** | **1,342** | **1,314** | | **28 disabled (awaiting tuning or credentials)** |

### By Country

| Country | Config file | Total sources | Active sources | FTS stemmer |
|---------|-------------|---------------|----------------|-------------|
| Finland | `config/countries/finland.yaml` | 1,228 | 1,201 | `finnish` |
| Estonia | `config/countries/estonia.yaml` | 114 | 113 | `simple` |

With MD5 page-hash change detection on `smart` and `llm` sources, unchanged pages skip extraction completely, keeping recurring runs across all 1,314 active sources to roughly $2–5 per sweep depending on how many HTML pages changed.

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

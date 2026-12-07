# Hobby Events

Aggregate hobby events from multiple countries into a single, searchable database.

Sports, martial arts, dance, music, art, crafts, outdoor activities, gaming, tech workshops: if it's a hobby event, it belongs here. Country-specific behavior (date formats, city names, categories, discovery seeds) is driven by config in `config/countries/`.

## Architecture

The system uses a **plugin-based adapter pattern** with a smart extraction pipeline that minimizes LLM costs:

```
Sources (1,340+ across multiple countries)
    │
    ▼
Adapter Registry (YAML configs)
    │
    ├─ API sources ──────→ JSON field mapping          (free)
    ├─ iCal feeds ───────→ Standard iCal parsing       (free)
    └─ HTML pages ───────→ Smart Extraction Pipeline   (free → paid fallback)
                              ├─ 1. JSON-LD (Schema.org)  (free)
                              ├─ 2. CSS template           (free)
                              ├─ 3. Auto-detect patterns   (free)
                              └─ 4. LLM (Claude Haiku)     (~$0.01/page)
                              │
                              ▼
                          Quality Gate
         │
         ▼
    Normalize → Geocode → Deduplicate → PostgreSQL + PostGIS
    (country-aware: locale, geocoding, and LLM context read from per-source country config)
```

**Adding a new source = writing a YAML config file.** No code changes needed for most sources.

## Quick start

```bash
# 1. Clone and install (uv: https://docs.astral.sh/uv/)
git clone https://github.com/kalle-huttunen/hobby-events-public
cd hobby-events-public
uv venv --python 3.12
uv pip install -e ".[dev]"
source .venv/bin/activate

# 2. Start PostgreSQL with PostGIS
docker compose up -d

# 3. Set up environment
cp .env.example .env
# Edit .env with your ANTHROPIC_API_KEY, and set EVENTS_CONTACT (an email address or URL named in the User-Agent)

# 4. Initialize database
events init-db --dsn postgresql://events:events@localhost:5432/hobby_events

# 5. Install Playwright browsers (only needed for JS-rendered sources)
playwright install chromium

# 6. Run the pipeline
events run                          # Run all sources
events run --source gladiator-factory-events  # Run one source
events run --tags martial_arts      # Run sources by tag
events run --dry-run                # Fetch + extract without DB writes
events run --json                   # Output results as JSON
events run -j 10                    # Fetch and extract 10 sources at once (default: EVENTS_CONCURRENCY, 5)
```

### How a run proceeds

`events run` takes sources in batches of `EVENTS_CONCURRENCY` (default 5, or `--concurrency`/`-j`). The sources of a batch fetch and extract at the same time. The batch is then normalized, geocoded, deduplicated and stored one source at a time, in the order of the source list, so which source keeps a shared event never depends on timing. The next batch starts after that. Geocoding stays serial.

Every run of an enabled source is recorded in `source_runs`, failed fetches and failed extractions included. A page that has not changed since the last run is recorded as a successful run with zero events. `llm` and `smart` sources skip extraction when the page hash is unchanged; when extraction or storing fails, the hash written in that run is cleared so the next run extracts the page again.

The LLM extractor uses Claude Haiku 5.5 (`claude-haiku-5-5`, effort `low`) by default. `EVENTS_LLM_MODEL=claude-haiku-4-5-20251001` goes back to Haiku 4.5. A failed LLM call is an error on the source (`llm_error: ...`), never "no events".

## Adding a new source

### Option 1: Auto-generate config (recommended)

```bash
events generate-config https://example-gym.fi/events --name "Example Gym"
```

This fetches the page and produces a starter YAML config. Review and adjust it.

### Option 2: Manual config

Create a YAML file in `config/sources/`:

```yaml
id: example-gym
name: "Example Gym"
url: "https://example-gym.fi/events"

fetch:
  method: http          # http | playwright | api | ical
  max_pages: 3

extract:
  method: smart         # smart | llm | ical | json_map | jsonld | css_template
  hint: "Only extract courses and workshops, not regular class schedules."
  css_selector: ".events-list"  # Scope HTML before extraction

location:
  default_city: "Tampere"
  geocode: true

schedule: "0 8 * * *"  # Cron: daily at 8am
enabled: true
tags:
  - fitness
  - gym
```

### Validate your config

```bash
events validate
```

## Extraction strategies

| Strategy | When to use | Cost |
|----------|------------|------|
| **json_map** | Source has a JSON API (LinkedEvents, REST endpoints) | Free |
| **ical** | Source publishes .ics calendar feeds | Free |
| **jsonld** | HTML page has Schema.org Event JSON-LD in `<script>` tags | Free |
| **css_template** | HTML with repeating event containers (configurable selectors) | Free |
| **smart** | Default for HTML: tries free methods first, LLM fallback | Free → ~$0.01 |
| **llm** | Force LLM extraction (unstructured HTML, last resort) | ~$0.01/page |

The **smart extractor** is the recommended default for HTML sources. It tries JSON-LD → CSS template → auto-detected CSS patterns → LLM, stopping at the first method that passes the quality gate. Each extracted event is tagged with the method that produced it for cost tracking.

### Cost estimate

API and iCal sources are free. Smart extraction eliminates LLM costs for sites with structured data (~25-35% of HTML sources). For the remaining sources, LLM extraction costs ~$0.01 per page. A full run across 1,340+ sources costs roughly $5–15, depending on how many fall through to LLM.

## Fetch methods

| Method | Use case |
|--------|----------|
| **http** | Static HTML pages, WordPress sites, server-rendered content |
| **playwright** | SPAs, JavaScript-rendered calendars, embedded widgets |
| **api** | JSON REST APIs (with pagination support) |
| **ical** | .ics calendar feeds (webcal://, .ics files) |

### Fetching etiquette

Every request the tool makes to a website or data API, in the pipeline and in discovery, goes through one request gate (`src/events/fetchers/gate.py`):

- **robots.txt.** Checked once per site for the agent `HobbyEventsFI`. A disallowed URL is never requested; the source fails with `robots_disallowed`. When robots.txt answers 5xx or 429, the site is skipped for that run. Requests to data APIs (fetch method `api`, and in discovery the Lipas API, business registers and search APIs) skip this check. So does a Google Calendar public iCal address (`https://calendar.google.com/calendar/ical/<calendar id>/public/basic.ics`): its owner made the calendar public, Google describes the address as the way to open the calendar in other applications ([37083](https://support.google.com/calendar/answer/37083), [37648](https://support.google.com/calendar/answer/37648)), and `calendar.google.com`'s robots.txt addresses crawlers of Google's web pages. Other addresses on that host and other iCal feeds keep the check (see `docs/sources/CONFIG_REFERENCE.md`).
- **Delay per host.** At least `EVENTS_MIN_DELAY` seconds (default 1.0) between requests to one host, also between paginated pages and between sources running at the same time. Playwright page loads wait `EVENTS_PLAYWRIGHT_MIN_DELAY` (default 2.0), with at most `EVENTS_PLAYWRIGHT_CONCURRENCY` browsers open (default 1).
- **Retries.** Timeouts, connection errors, 5xx and 429 are retried up to `EVENTS_FETCH_RETRIES` times (default 2). After a 429 every later request to that host waits out the pause (a numeric `Retry-After`, at most 30 s).
- **User-Agent.** `HobbyEventsFI/0.1 (hobby event aggregator; +<EVENTS_CONTACT>)`.

Limits: the delay holds within one process, and only the URL handed to the gate is checked against robots.txt. For a Playwright source that is the page URL; the requests the page makes on its own are not checked, and neither are redirect targets.

## Deduplication

Events flow through a multi-stage dedup pipeline:

1. **Exact match.** SHA-256 of `lowercase(title) + date + start time + city` (an all-day event has no time in the key). Catches identical listings across sources.
2. **Fuzzy match.** Jaccard similarity on word tokens for events of the same run. Threshold: 0.6 (configurable). Catches "GF Kesäleiri" vs "Gladiator Factory Kesäleiri 2026".
3. **Embedding similarity.** Character trigram vectors stored with pgvector, compared with stored events at cosine similarity 0.85 or more. Catches the same event under two different titles.

Every stage merges two events only when they are in the same city on the same day and start at the same minute, or one of them is all-day: two sessions of one class are two events. A false merge is worse than a false duplicate. Details in `docs/pipeline/DEDUPLICATION.md`.

## Database

PostgreSQL with PostGIS enables:

- **Spatial queries**: "events within 25km of my location"
- **Full-text search**: Language-specific `tsvector` index on title + description
- **Category filtering**: GIN index on the categories array
- **Temporal queries**: B-tree index on `starts_at`

## Project structure

```
hobby-events/
├── config/
│   ├── countries/            # Country configs (locale, categories, city variants)
│   │   ├── finland.yaml
│   │   └── estonia.yaml
│   └── sources/              # YAML adapter configs (one per source)
│       ├── helsinki-linkedevents.yaml
│       ├── basket-ee-et-optibet-liiga.yaml
│       └── ...
├── src/events/
│   ├── models.py             # Pydantic models (SourceConfig, RawEvent, NormalizedEvent)
│   ├── adapter.py            # Central registry + pipeline orchestration
│   ├── api.py                # FastAPI search and event API
│   ├── cli.py                # Typer CLI
│   ├── country.py            # Country config loader (locale, FTS, timezone)
│   ├── db.py                 # PostgreSQL + PostGIS + pgvector operations
│   ├── maintenance.py        # Source inventory and health maintenance
│   ├── config_generator.py   # Config YAML from a page analysis
│   ├── discovery/            # Autonomous source discovery, classification, onboarding
│   ├── expansion/            # Municipality calendar scanner
│   ├── healing/
│   │   ├── detector.py       # Find sources with chronic healable failures
│   │   ├── diagnoser.py      # Claude Code headless diagnosis
│   │   ├── validator.py      # Dry-run proposed fixes
│   │   └── healer.py         # Orchestrator
│   ├── outreach/
│   │   ├── researcher.py     # Claude Code headless org research
│   │   ├── drafter.py        # Draft personalized outreach emails
│   │   ├── mailer.py         # SMTP send + IMAP receive
│   │   └── reply_processor.py # Parse replies, extract URLs, auto-onboard
│   ├── fetchers/
│   │   ├── base.py           # FetchResult dataclass + Fetcher protocol
│   │   ├── gate.py           # Request gate: robots.txt, per-host delay, retries
│   │   ├── http.py           # Static HTML (with pagination)
│   │   ├── playwright.py     # JS-rendered pages
│   │   ├── api.py            # JSON REST APIs
│   │   └── ical.py           # iCal feeds
│   ├── extractors/
│   │   ├── smart.py          # Smart extractor (cost funnel orchestrator)
│   │   ├── jsonld.py         # Schema.org JSON-LD extraction (free)
│   │   ├── css_template.py   # CSS selector-based extraction (free)
│   │   ├── quality.py        # Quality gate (validates extracted events)
│   │   ├── llm.py            # Claude-based extraction (paid fallback)
│   │   ├── ical.py           # iCal parsing, recurring events expanded 90 days ahead
│   │   └── json_map.py       # API field mapping
│   └── pipeline/
│       ├── normalize.py      # Date parsing, city normalization, categorization
│       ├── dedup.py          # Exact, fuzzy, and trigram embedding deduplication
│       └── geocode.py        # Nominatim geocoding with caching
├── tests/
├── docker-compose.yaml       # PostgreSQL + PostGIS for local dev
└── pyproject.toml
```

## Current deployment (~1,340 sources)

### Finland (~1,228 sources)
- **API sources:** Helsinki LinkedEvents (12,000+ events), SuomiSport (3,000+), Kide.app (900+)
- **iCal feeds** (~55): Municipality calendars, federation event feeds, club calendars
- **HTML sources** (~1,100): Gyms, dance studios, music schools, individual clubs
- Discovered via Lipas API, federation member lists, and search seeds

### Estonia (~112 sources)
- **Municipal calendars:** Tallinn, Tartu, Parnu, Narva, Haapsalu, and others
- **Sports federations:** Basketball, football, swimming, tennis, wrestling
- **Cultural venues:** Concert halls, theaters, folk events
- Discovered via OpenDataSeed (Estonian business register CSV, 2,200+ orgs scanned)

### Adding a new country

No orchestrator or pipeline code changes needed. Three steps:

1. Create `config/countries/<country>.yaml` (date formats, city variants, category keywords)
2. Register discovery seeds in `COUNTRY_SEEDS` (search terms, business registers, curated URLs)
3. Run `events discover --country <code>` to scan and auto-generate source configs

## Self-healing pipeline

Sources break: sites redesign, URLs change, SSL certs expire. The self-healing pipeline automatically detects and repairs broken sources without manual intervention.

```
Detect → Diagnose → Validate → Apply

1. Detect: sources with 3+ consecutive failures in healable categories
   (parse errors, 404s, 403s, SSL; not site-down/timeout)
2. Diagnose: Claude Code headless fetches the page, compares to config,
   proposes: update_config | disable | flag_human | no_action
3. Validate: dry-run proposed config through the real extraction pipeline
4. Apply: write new config (backup kept as .yaml.bak), log to heal_log DB table
```

```bash
events heal                    # Auto-heal all failing sources
events heal --dry-run          # Diagnose without applying changes
events heal --source <id>      # Heal a specific source
events heal --report           # Output JSON report
```

Runs weekly via systemd timer (`deploy/events-heal.timer`). See `docs/healing/SELF_HEALING.md` for details.

## Scaling to production

For a production deployment:

1. **Scheduler**: Replace cron with a proper job queue (e.g., Celery, Temporal, or cloud-native like Cloud Run Jobs)
2. **Monitoring**: Alert on source failures (broken HTML, API changes, 404s)
3. **Rate limiting**: The per-host delay and the robots.txt answers live in one process. Several workers need a shared limiter (e.g., in Redis or PostgreSQL)
4. **Geocoding cache**: Move from in-memory to database-backed cache
5. **Admin UI**: Dashboard showing source health, dedup stats, and a queue for manual review of low-confidence matches

## How it was built

Built with AI coding agents, working to architecture specs, project rules, plans, and code reviews I wrote and approved. The prompt of the self-healing step (`src/events/healing/diagnoser.py`) points its runtime diagnosis agent to this README; the private version points to an internal rules file.

## This repository

This is a snapshot of a private working repository, published without its history. Internal planning and agent instruction files are left out.

## Licence

All rights reserved. The code is published for viewing only; see `LICENSE`.

# Hobby Events — Project Rules

## System

Multi-country event aggregation platform. Collects hobby events (sports, arts, music, etc.) from thousands of sources into a single searchable database. Country-specific behavior (date formats, city names, categories, discovery seeds) is driven by YAML config in `config/countries/`.

Pipeline: Source Configs (YAML) → Fetchers → Extractors → Normalize → Geocode → Dedup → PostgreSQL + PostGIS.

Stack: Python 3.12 + asyncio + Pydantic v2 + httpx + Playwright + Claude API + PostgreSQL/PostGIS.

---

## Top 5 — Never Forget

1. **Adapters are YAML configs, not code.** Adding a new source should never require writing Python. If it does, the framework is missing a capability — fix the framework.
2. **Match extraction to structure.** API → `json_map`. iCal → `ical`. JSON-LD → `jsonld`. Repeating HTML → `css_template`. Unknown → `smart` (tries free methods, then LLM). Never waste LLM tokens on already-structured data.
3. **Dedup is sacred.** Every event gets a `dedup_key` (title + date + start time + city hash; an all-day event has no time in it). Fuzzy matching (this run) and embedding similarity (stored events) catch near-duplicates, but only on the same day and at the same minute unless one of the two is all-day: two sessions or two weekly occurrences of a class are two events. A false merge (combining two different events) is worse than a false duplicate (showing the same event twice).
4. **Respect source sites.** Rate-limit requests, use descriptive User-Agent, honour `robots.txt`. We are guests on their servers. The request gate does all three (Safety Rule 4).
5. **Schema is the contract.** `NormalizedEvent` is the canonical shape. All extractors produce `RawEvent`, all pipelines output `NormalizedEvent`. No shortcuts.

---

## Read-First Chain

1. **This file** — safety rules, architecture, coding standards
2. **Domain-specific:** `.ai/rules/sources.md` (adding sources), `pipeline.md` (pipeline changes)
3. **Multi-step tasks:** `.ai/rules/agent-workflows.md`
4. **Deep dives:** Module-local `docs/` folders
5. **Doc strategy:** `docs/DOCUMENTATION_STRATEGY.md`
6. **File inventory:** `README.md`

---

## Quick-Start Routing

| Your task involves... | Read these files (in order) |
|---|---|
| Adding a new event source | `docs/sources/ADDING_SOURCES.md` → `.ai/rules/agent-workflows.md` § "Adding a New Source" |
| Running automated discovery | `docs/discovery/DISCOVERY_PIPELINE.md` → `.ai/rules/agent-workflows.md` § "Running Discovery" |
| Modifying a fetcher | `src/events/fetchers/base.py` (protocol) → `.ai/rules/agent-workflows.md` § "Adding a Fetcher Type" |
| Modifying an extractor | `src/events/extractors/` → `.ai/rules/agent-workflows.md` § "Adding an Extractor Type" |
| Changing the event schema | `src/events/models.py` → `.ai/rules/agent-workflows.md` § "Changing NormalizedEvent" |
| Pipeline changes (normalize, dedup, geocode) | `src/events/pipeline/` → relevant `docs/` |
| Database changes | `src/events/db.py` → `.ai/rules/agent-workflows.md` § "Database Schema Changes" |
| LLM prompt changes | `src/events/extractors/llm.py` → `docs/extractors/LLM_EXTRACTION.md` |
| Discovery classifier/onboarder | `src/events/discovery/` → `docs/discovery/DISCOVERY_PIPELINE.md` |
| Self-healing pipeline | `src/events/healing/` → `docs/healing/SELF_HEALING.md` |
| Outreach (contacting orgs) | `src/events/outreach/` → `docs/outreach/OUTREACH.md` |
| CLI changes | `src/events/cli.py` |

---

## Architecture — The Pipeline

```
Discovery (automated, per-country via COUNTRY_SEEDS registry)
    │
    ├─ Seed functions ──→ URL candidates  (e.g. Lipas for FI, municipality scanners)
    ├─ Federations ─────→ URL candidates
    └─ Search ──────────→ URL candidates
         │
         ▼
    Classify (Haiku — has events? ~$0.0001/site)
         │
         ▼
    Auto-generate YAML configs + dry-run test
         │
         ▼
Sources (YAML configs)
    │
    ├─ API ──────→ ApiFetcher ──────→ JsonMapExtractor   (free)
    ├─ iCal ─────→ IcalFetcher ────→ IcalExtractor       (free)
    ├─ HTML ─────→ HttpFetcher ────→ SmartExtractor       (free → paid fallback)
    │                                  ├─ 1. JsonLdExtractor    (free)
    │                                  ├─ 2. CssTemplateExtractor (free)
    │                                  ├─ 3. Auto-detect CSS      (free)
    │                                  └─ 4. LlmExtractor        (~$0.01/page)
    │                                  │
    │                                  ▼
    │                              QualityGate (validate before continuing)
    │
    └─ JS/SPA ──→ PlaywrightFetcher → SmartExtractor     (same cascade)
         │
         ▼
    Normalize (dates, cities, categories, prices — country-aware via country_id)
         │
         ▼
    Geocode (Nominatim, cached — country-scoped for accuracy)
         │
         ▼
    Deduplicate (exact key → fuzzy Jaccard → embedding sim)
         │
         ▼
    PostgreSQL + PostGIS (spatial queries, language-specific FTS)

Self-Healing (weekly, automated via Claude Code headless)
    │
    ├─ Detect ──→ Sources with 3+ consecutive failures (healable errors only)
    ├─ Diagnose ─→ Claude Code fetches page, compares to config, proposes fix
    ├─ Validate ─→ Dry-run proposed config through real pipeline
    └─ Apply ────→ Write new config (with .yaml.bak backup), log to heal_log
```

### The 5 Layers

| # | Layer | Directory | Responsibility |
|---|-------|-----------|----------------|
| 0 | Discovery | `src/events/discovery/` | Find sources automatically. Seeds, classification, auto-onboarding. |
| 1 | Fetch | `src/events/fetchers/` | Get raw content. HTTP, Playwright, API client, iCal download. |
| 2 | Extract | `src/events/extractors/` | Parse raw content → `RawEvent[]`. Smart (JSON-LD → CSS → LLM), iCal, JSON map. QualityGate validates output. |
| 3 | Pipeline | `src/events/pipeline/` | `RawEvent` → `NormalizedEvent`. Dates, cities, categories, geocoding, dedup. |
| 4 | Storage | `src/events/db.py` | Upsert to PostgreSQL. Spatial + FTS indexes. |
| 5 | Healing | `src/events/healing/` | Self-healing: detect failing sources, diagnose via Claude Code, validate fix, apply. |

**Orchestration:** `src/events/adapter.py` — `AdapterRegistry` loads YAML configs and runs the full pipeline per source. Each source carries a `country_id` that threads through normalize (date formats, city variants), geocode (country-scoped lookups), and LLM extraction (locale-appropriate prompts).

Sources run in batches of `EVENTS_CONCURRENCY`: a batch fetches and extracts at once, then is processed one source at a time in list order, so dedup gives the same result as a serial run.

---

## Safety Rules (Violations = Bugs)

1. **YAML configs, not code.** New sources must not require Python changes. Config → pipeline → database.
2. **Match extraction to structure.** Structured data (API, iCal, JSON-LD, CSS templates) uses deterministic extractors. `smart` method tries free extraction first. LLM only as last resort.
3. **Dedup before insert.** Every event passes through the deduplicator. No direct DB writes that bypass dedup.
4. **Every request to a website or data API goes through the request gate.** Use `gate.get` / `gate.head` from `src/events/fetchers/gate.py`, never `client.get` directly (`tests/test_gate_coverage.py` fails if you do). The gate checks `robots.txt` for `HobbyEventsFI`, keeps `EVENTS_MIN_DELAY` (default 1 s) between requests to one host and `EVENTS_PLAYWRIGHT_MIN_DELAY` (default 2 s) between Playwright page loads, and retries timeouts, connection errors, 5xx and 429 (`EVENTS_FETCH_RETRIES`, default 2). Requests to data APIs pass `check_robots=False`, and so does `IcalFetcher` for a Google Calendar public iCal address (`https://calendar.google.com/calendar/ical/<id>/public/basic.ics`, a feed its owner published; reason and links in `docs/sources/CONFIG_REFERENCE.md` § robots.txt). Send `config.user_agent()` as the User-Agent. Limits: the delay holds within one process, and only the URL handed to the gate is checked against `robots.txt` (not redirect targets, not the requests a Playwright page makes on its own).
5. **Validate at the boundary.** All YAML configs are validated by `SourceConfig` (Pydantic). All extracted events are validated by `RawEvent`. All pipeline output is validated by `NormalizedEvent`.
6. **No hardcoded URLs or keys.** API keys in env vars. Source URLs in YAML configs. Database DSN in env vars.
7. **Fail gracefully per source.** One broken source must not crash the pipeline. Log the error, skip the source, continue.
8. **Idempotent pipeline runs.** Running the same source twice produces the same result. Upsert on `dedup_key`, not blind insert.
9. **Locale from country config.** Date patterns, city name variants, category keywords, and FTS language are defined in `config/countries/<country>.yaml`. Never hardcode locale-specific values in Python — read them from the country config.
10. **Definition of Done.** Every task must pass the checklist in `.ai/rules/agent-workflows.md` before completion.

---

## Coding Standards

- **Python 3.12+.** Type hints everywhere. `from __future__ import annotations` in every file.
- **Pydantic v2** for all data models. No dataclasses for validated data.
- **async/await** for all I/O. No blocking calls in the pipeline.
- **structlog** for all logging. Structured key-value pairs, not format strings.
- **Target ~250 lines per file.** Split if larger, except for models and tests.
- **Tests:** `pytest` + `pytest-asyncio`. One test file per module. Test normalization and dedup thoroughly — they're the most bug-prone.
- **Config:** All tunables (thresholds, timeouts, model names, schedules) must be configurable, not hardcoded.

---

## Landmines

| Trap | Correct Pattern |
|---|---|
| LLM for structured data | Use `json_map` for APIs, `ical` for feeds, `jsonld` for Schema.org, `smart` to auto-detect |
| Direct DB insert | Always go through `Deduplicator.check()` first |
| Date without year (e.g. `15.6.`) | Default to current year in `_parse_datetime()` |
| City name variations (aliases, other-language names) | Normalize via `city_variants` in country config |
| LLM returns markdown-wrapped JSON | Strip ` ```json ` fences in `LlmExtractor` |
| Playwright timeout on slow sites | `wait_selector` in config + generous timeout |
| Nominatim rate limit (1 req/sec) | Geocoder cache prevents repeated lookups |
| LLM call failed (API error, refusal, answer cut off before one complete event, answer that is not a JSON array of objects) | `LlmExtractor` raises `LlmError` (message starts with `llm_error:`). The source run fails and the page is extracted again next run. Never return `[]` for a failed call or an unreadable answer: that reads as "no events" |

---

## Environment

- **Python:** 3.12+
- **Database:** PostgreSQL 16 + PostGIS 3.4 (`docker compose up -d`)
- **DSN:** `DATABASE_URL` env var (default: `postgresql://events:events_dev@localhost:5432/hobby_events`)
- **LLM:** `ANTHROPIC_API_KEY` env var. Models: `EVENTS_LLM_MODEL` (extraction) and `EVENTS_CLASSIFIER_MODEL` (discovery), both default `claude-haiku-5-5`; `EVENTS_CLASSIFIER_MIN_DELAY` (1.0 s between the starts of two classification calls); `EVENTS_CLASSIFY_MAX_ATTEMPTS` (3 failed attempts before a site is `classify_failed`); `EVENTS_CLASSIFIER_STOP_AFTER` (3 failed calls in a row stop a classification run); `EVENTS_LLM_EFFORT` (default `low`, empty sends no effort); `EVENTS_LLM_MAX_TOKENS` (default 64000, the extraction call's answer limit, thinking included; at most the model's output limit, 128000 or 64000 for Haiku 4.5; the call streams). `EVENTS_LLM_MODEL=claude-haiku-4-5-20251001` goes back to Haiku 4.5.
- **Fetching:** `EVENTS_CONTACT` (named in the User-Agent), `EVENTS_MIN_DELAY` (1.0), `EVENTS_PLAYWRIGHT_MIN_DELAY` (2.0), `EVENTS_FETCH_RETRIES` (2), `EVENTS_CONCURRENCY` (5, sources fetched and extracted at once; `events run -j` overrides it), `EVENTS_PLAYWRIGHT_CONCURRENCY` (1). All are read from the environment at call time; see `.env.example`.
- **CLI:** `events run`, `events list-sources`, `events validate`, `events generate-config`, `events heal`

---

## Tasks

Template: `docs/tasks/EXAMPLE_TASK.md`. Naming: `CURRENT_TASK_XX.md`.

---

## Documentation Index

### Architecture Diagrams

| Diagram | File |
|---------|------|
| Event Extraction Pipeline | `docs/diagrams/1_event_extraction_pipeline.svg` |
| Smart Extraction & Self-Healing | `docs/diagrams/2_smart_extraction_cascade.svg` |
| Source Discovery Pipeline | `docs/diagrams/3_source_discovery_pipeline.svg` |

### Module-Local Docs

| Topic | File |
|-------|------|
| Discovery Pipeline | `docs/discovery/DISCOVERY_PIPELINE.md` |
| Adding Sources (guide) | `docs/sources/ADDING_SOURCES.md` |
| Source Config Reference | `docs/sources/CONFIG_REFERENCE.md` |
| LLM Extraction | `docs/extractors/LLM_EXTRACTION.md` |
| Optimization Log | `docs/OPTIMIZATION_LOG.md` |
| Deduplication | `docs/pipeline/DEDUPLICATION.md` |
| Normalization | `docs/pipeline/NORMALIZATION.md` |
| Locale Handling | `docs/pipeline/FINNISH_LOCALE.md` |
| Database Schema | `docs/database/SCHEMA.md` |
| Self-Healing Pipeline | `docs/healing/SELF_HEALING.md` |
| Outreach Pipeline | `docs/outreach/OUTREACH.md` |
| Deployment | `docs/DEPLOYMENT.md` |

### Source Configs (config/sources/)

Sources are organized per country. Currently ~1,228 Finnish and ~112 Estonian sources are configured. New countries are added via `config/countries/<country>.yaml` + discovery pipeline — see `docs/discovery/DISCOVERY_PIPELINE.md`.

### Extraction Methods

| Method | Config key | Cost | When to use |
|--------|-----------|------|-------------|
| `json_map` | API JSON | Free | REST APIs (LinkedEvents, SuomiSport) |
| `ical` | iCal feeds | Free | .ics calendar feeds |
| `jsonld` | Schema.org JSON-LD | Free | Sites with `<script type="application/ld+json">` Event data |
| `css_template` | CSS selectors | Free | Repeating HTML with configurable container + field selectors |
| `smart` | Cost funnel | Free → paid | Tries jsonld → css_template → auto-CSS → LLM fallback |
| `llm` | Claude Haiku | ~$0.01/page | Last resort for unstructured HTML |

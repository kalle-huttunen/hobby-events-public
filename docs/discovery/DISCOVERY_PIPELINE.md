# Automated Source Discovery

> **Module:** Discovery
> **Cross-cutting:** [Adding Sources](../sources/ADDING_SOURCES.md) | [CLAUDE.md](../../CLAUDE.md)

## Overview

The discovery pipeline automates finding, classifying, and onboarding event sources for configured countries. It replaces manual URL hunting with a three-stage automated process. Discovery is country-aware: pass `--country <id>` (e.g. `--country estonia`) to target a specific country.

```
Seed databases → URL candidate pool → Classify (has events?) → Onboard (generate config + test)
```

## Three Stages

### Stage 1: Seed collection (free)

Collects candidate URLs from public databases. Available seeds vary per country and are registered in the `COUNTRY_SEEDS` registry in `seeds.py`. The orchestrator calls `get_seeds_for_country(country_id)` to get the right set of seed collectors — no if/elif branches needed. To add seeds for a new country, add an entry to `COUNTRY_SEEDS` (or `_LATE_SEEDS` for seeds in other modules).

**Finland seeds:**

| Seed Source | What It Provides | Expected Yield |
|-------------|-----------------|----------------|
| Lipas API | Sports facility websites (gyms, halls, pools, rinks) | 2,000-5,000 URLs |
| Federation member lists | Club websites from ~20 sport federations | 1,000-3,000 URLs |
| Search engine | Results for "{city} harrastukset tapahtumat" queries | 500-2,000 URLs |
| Business register CSV | Hobby-related companies from PRH open data | Variable |

**Estonia seeds:**

| Seed Source | What It Provides | Expected Yield |
|-------------|-----------------|----------------|
| OpenDataSeed (business register CSV) | Active MTU/SA organizations with hobby keywords from Estonian register bulk download (18MB, cached 24h) | 2,200+ URLs |
| Search engine | Results for "{city} trennid sündmused" etc. from country config | 500-2,000 URLs |
| Business register CSV | Hobby organizations from e-Business Register | Variable |

Cost: free (public APIs and web fetches).

### Stage 2: Classification (very cheap)

For each candidate URL, the classifier:
1. Fetches the homepage
2. Scans for event-related links (`/tapahtumat`, `/events`, `/kalenteri`, `.ics` feeds)
3. If an iCal link is found → instantly classified as "has events"
4. Otherwise → sends condensed page content to Haiku for classification

`events discover classify --concurrency 5` classifies five sites at once, but the Claude calls start at least `EVENTS_CLASSIFIER_MIN_DELAY` seconds apart (default 1.0, so at most 60 calls a minute). The calls do not pass the request gate's robots.txt check or retries; the gate only spaces them. The SDK retries a 429 twice with backoff.

An attempt that says nothing about the site leaves it `new` and counts against it: the homepage could not be fetched (an error status, a network error, robots.txt answering 5xx), the Claude call failed after the SDK's retries, or the answer is not a JSON object of the expected shape (logged as `classify_json_error`). The count and the last error are kept in the state file (`classify_attempts`, `classify_error`). After `EVENTS_CLASSIFY_MAX_ATTEMPTS` (default 3) such attempts the site is set `classify_failed` and costs nothing more; `events discover reset-failed` puts every `classify_failed` site back to `new` with a fresh count. A homepage that robots.txt forbids is `no_events`.

The run also stops calling Claude when the API itself fails: at once on an authentication or permission error, and after `EVENTS_CLASSIFIER_STOP_AFTER` (default 3) failed calls in a row. The sites not yet tried keep their state and their count, and an authentication or permission error counts against no site. `events discover classify` prints the reason.

The LLM call is tiny: ~2,000 input tokens (just nav links + headings), ~50 output tokens. One Messages API call per site (not the Batch API): **~$0.0001 per site**.

Classifying 15,000 sites costs ~$1.50.

### Stage 3: Onboarding (moderate)

For sites classified as "has events":
1. Generate a YAML source config (using classification data: fetch method, extract method, URL)
2. Run a dry-run extraction to validate the config
3. If events are extracted → **auto-enable**
4. If extraction has issues → **needs-tuning** (agent or human fixes later)
5. If no events extracted → **skip**

The dry-run is the most expensive step (~$0.003 per page with Haiku Batch). For 4,000 sites: ~$12.

## CLI Commands

```bash
# Full pipeline (defaults to --country finland)
events discover run                     # Seed + classify + onboard
events discover run --country estonia   # Run discovery for Estonia
events discover run --cities Kuopio,Tampere  # Filter Lipas to specific cities
events discover run --classify-limit 100     # Process in batches

# Individual stages
events discover seeds                   # Collect seed URLs only
events discover seeds --country estonia # Estonia seeds
events discover classify                # Classify NEW candidates
events discover onboard                 # Onboard HAS_EVENTS candidates

# Management
events discover status                  # Show candidate pool summary
events discover add-urls urls.txt       # Add URLs from a text file
events discover reset-failed            # Put classify_failed candidates back to new
```

Each country maintains its own state file (`config/discovery_state_<country>.json`).

## State Management

The discovery pipeline maintains state in `config/discovery_state_<country>.json` (e.g. `discovery_state_finland.json`). This tracks every URL candidate and its status through the pipeline:

| Status | Meaning |
|--------|---------|
| `new` | Collected from seed, not yet classified (or fewer than `EVENTS_CLASSIFY_MAX_ATTEMPTS` attempts failed) |
| `has_events` | Classified as having event pages |
| `no_events` | Classified as having no events, or robots.txt forbids the homepage |
| `classify_failed` | `EVENTS_CLASSIFY_MAX_ATTEMPTS` attempts failed (page not fetched, call failed, answer unreadable); says nothing about the site; `events discover reset-failed` retries it |
| `auto_enabled` | Config generated, tested, and enabled |
| `needs_tuning` | Config generated but extraction needs work |
| `skipped` | Failed or not useful |

Re-running any stage only processes candidates in the appropriate status — it's safe to run repeatedly.

## Monthly Re-Discovery

Set up a monthly cron that:
1. Re-collects seeds (catches newly registered venues and clubs)
2. Classifies the new candidates. A `no_events` candidate is not classified again (nothing in the code does that yet), so a site that adds event pages later is missed.
3. Onboards any new `has_events` candidates

```bash
# Monthly discovery sweep
events discover run --classify-limit 500 --onboard-limit 100
```

Cost: ~$5/month.

## Cost Summary

| Operation | Per-site cost | 15,000 sites |
|-----------|--------------|-------------|
| Seed collection | Free | $0 |
| Classification (Haiku) | $0.0001 | $1.50 |
| Config generation + test | $0.004 | $16 (4,000 sites) |
| **Total one-time discovery** | | **~$18** |
| Monthly re-discovery | | ~$5 |

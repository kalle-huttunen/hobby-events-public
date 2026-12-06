# Autonomous Country Expansion — High-Level Design

## Goal

Expand the hobby event platform to any new country with one YAML file and one command. The system handles everything else: discovering sources, probing for free APIs, emailing organizations for API access, onboarding configs, activating sources, and continuously self-healing broken ones. Human involvement is limited to creating the initial country config and optionally reviewing outreach emails.

---

## Current State vs Target State

```
ACHIEVED (Finland + Estonia)               STATUS
────────────────────────────               ──────

Auto-probe + auto-onboard (hours)          ✅ Implemented (Phases 1-2)
Auto-generated YAML configs from probes    ✅ Implemented (SourceOnboarder)
Seed discovery from country config         ✅ Implemented (COUNTRY_SEEDS registry)
Country config drives all locale logic     ✅ Implemented (config/countries/*.yaml)
Continuous discovery loop                  ✅ Implemented (events discover run)
Change detection skips unchanged pages     ✅ Implemented (page hash comparison)
Basic health monitoring                    ✅ Implemented (events health CLI)
Deploy scripts (systemd services)          ✅ Implemented (deploy/)

REMAINING (not yet built)                  STATUS
─────────────────────────                  ──────

Auto-outreach emails to orgs               ✅ Implemented (simplified: drafts to user, manual forward)
Platform clustering by CMS vendor          📋 Planned (no code exists)
Self-healing with fallback chain           ✅ Implemented (src/events/healing/)
Source scoring formula                     📋 Planned (not implemented)
```

**Current scale:** ~1,228 Finnish sources + ~114 Estonian sources across ~1,342 YAML configs. Discovery state files are per-country (`discovery_state_{country}.json`). Pipeline is country-aware — normalize, geocode, and LLM extraction all read `location.country` from config. Seed registry uses `COUNTRY_SEEDS` with late-import support for country-specific seeds.

---

## System Overview

```
┌─────────────────────────────────────────────────────────────────────────┐
│                         EXPANSION ORCHESTRATOR                         │
│                   events expand --country estonia                      │
│                                                                        │
│   Reads: config/countries/estonia.yaml                                 │
│   Drives all phases below in sequence                                  │
│   Runs autonomously on schedule after initial launch                   │
└──────────┬──────────┬──────────┬──────────┬──────────┬─────────────────┘
           │          │          │          │          │
           ▼          ▼          ▼          ▼          ▼
      ┌─────────┐┌─────────┐┌─────────┐┌─────────┐┌─────────┐
      │ Phase 1 ││ Phase 2 ││ Phase 3 ││ Phase 4 ││ Phase 5 │
      │ Discover││ Probe & ││Research ││ Outreach││ Ongoing │
      │ Sources ││ Onboard ││ & Draft ││ & Track ││  Maint  │
      │         ││         ││ Emails  ││         ││         │
      │  FREE   ││  FREE   ││Claude CC││Gmail MCP││Claude CC│
      │   ✅    ││   ✅    ││   ✅    ││   📋    ││   ✅    │
      └─────────┘└─────────┘└─────────┘└─────────┘└─────────┘
```

---

## Phase Breakdown

### Phase 1 — Source Discovery (fully autonomous, free)

**Status: Implemented** — working end-to-end for Finland and Estonia.

Key implementation files:
- `src/events/discovery/seeds.py` — `COUNTRY_SEEDS` registry, `LipasSeed`, `FederationSeed`, `SearchSeed`
- `src/events/expansion/municipality_scanner.py` — municipality URL generation and probing
- `src/events/discovery/opendata_seed.py` — `OpenDataSeed` for Estonian business register CSV
- `src/events/discovery/orchestrator.py` — `DiscoveryOrchestrator` drives the full flow
- CLI: `events discover seeds --country estonia`, `events discover run --country estonia`

**Input:** Country config (municipalities, platforms, seed strategies)
**Output:** URL candidate pool in `discovery_state_{country}.json` (per-country state files)

```
Country Config
    │
    ├─ Known platforms         → Add directly to candidate pool
    │  (from country YAML)       (kultuurikava.ee, piletilevi.ee, ...)
    │
    ├─ Municipality scan       → Generate {name}.ee URLs
    │  (public data API)         Check /sundmused, /events, /kalender
    │                            Filter by date-pattern presence (regex)
    │
    ├─ Federation/umbrella     → Fetch member lists from known sports
    │  discovery                 DB or federation index for that country
    │                            (e.g., Eesti Sport → member clubs)
    │
    └─ Web search seeds        → "{city} events {country}" queries
       (optional, uses          for each major city in country config
        search tool)
```

**Key decision:** No LLM calls in Phase 1. All discovery is structural — URL patterns, regex, HTTP probes. The candidate pool is built entirely for free.

### Phase 2 — Probe & Onboard (fully autonomous, mostly free)

**Status: Implemented** — working end-to-end. Ran Estonia discovery producing ~114 sources from ~100 domains.

Key implementation files:
- `src/events/discovery/prober.py` — `SiteProber` with waterfall (API, iCal, structured data, RSS, regex/DOM, LLM)
- `src/events/discovery/classifier.py` — `EventPageClassifier` with LLM classification (Haiku)
- `src/events/discovery/onboarder.py` — `SourceOnboarder` auto-generates YAML configs with dry-run validation
- CLI: `events discover onboard --country estonia`, `events discover run --country estonia`

**Input:** URL candidate pool
**Output:** YAML source configs in config/sources/

For each candidate URL, run the probe waterfall — stop at the first success:

```
Candidate URL
    │
    ├─ 1. API probe (FREE)
    │     Try known platform patterns from country config:
    │     LinkedEvents, WP REST, WP Tribe, custom /api/events
    │     If JSON with event-like fields → json_map config → DONE
    │
    ├─ 2. iCal probe (FREE)
    │     Scan HTML for .ics links, webcal://, "calendar feed"
    │     Fetch and validate BEGIN:VCALENDAR
    │     If valid → ical config → DONE
    │
    ├─ 3. Structured data probe (FREE)
    │     Check for JSON-LD, Schema.org Event, Open Graph event tags
    │     If structured data → json_map config → DONE
    │
    ├─ 4. RSS/Atom probe (FREE)
    │     Check for event-like RSS feeds
    │     If events in RSS → custom extractor config → DONE
    │
    ├─ 5. Regex + DOM analysis (FREE)
    │     Count date patterns on page
    │     Detect repeating DOM structures (event cards)
    │     Generate CSS selectors for event containers
    │     If high confidence → http+llm config (deferred activation) → DONE
    │
    └─ 6. LLM classification (Haiku, ~$0.0001)
          Only for ambiguous sites (~20% of candidates)
          "Does this page contain event listings?"
          If yes → http+llm config (deferred activation)
          If no → mark as non-event, skip
```

Probe results feed into Phase 3. Sites that have events but no API/iCal are prime outreach targets — we know they have events, we just need better access.

**Source scoring** (determines priority for activation and outreach) — **not yet implemented:**

```
Score = data_richness × update_signal × extraction_cost × estimated_events

Where:
  data_richness:    API with full fields = 1.0, iCal = 0.8, HTML = 0.5
  update_signal:    Frequent new events = 1.0, static = 0.3
  extraction_cost:  Free = 1.0, LLM = 0.3
  estimated_events: log(event_count) normalized
```

### Phase 3 — Research & Draft Outreach (autonomous, Claude Code headless)

**Status: Implemented (simplified)** — `src/events/outreach/` module researches orgs, drafts emails, and sends to user for manual forwarding. Reply processing via IMAP polling auto-onboards API/iCal URLs. See `docs/outreach/OUTREACH.md`.

For every source stuck on HTTP+LLM extraction (expensive, fragile), the system researches the org and drafts an outreach email requesting API or iCal access.

**Input:** Onboarded sources with extract.method: llm or failed probes for known-event sites
**Output:** Email drafts in api_outreach DB table

```
High-value LLM sources (sorted by score)
    │
    ├─ Platform clustering
    │    Group sources by detected platform/CMS
    │    (e.g., 30 municipalities all run WordPress → one email to vendor)
    │    (e.g., 15 clubs on same booking system → one email to platform)
    │
    ├─ Contact research (per org or per platform vendor)
    │    1. Fetch /about, /contact, /yhteystiedot, /kontakt pages
    │    2. Extract email addresses (regex + LLM fallback)
    │    3. Look for technical/IT/webmaster contacts (preferred)
    │    4. Look for general info@ as fallback
    │    5. Detect platform vendor (e.g., "Powered by Timmi")
    │
    ├─ Outreach strategy selection
    │    ┌─ Platform vendor detected + 5+ sites on same platform
    │    │  → VENDOR_EMAIL: "Your platform powers 30 Finnish sports clubs.
    │    │     Would you provide API access for event aggregation?"
    │    │     (One email unlocks many sources)
    │    │
    │    ├─ Org has events + no API + contact found
    │    │  → DIRECT_EMAIL: "We're building a free hobby event aggregator.
    │    │     Would you share an API endpoint or iCal feed?"
    │    │
    │    ├─ Org has iCal but it's broken/partial
    │    │  → FIX_REQUEST: "We found your calendar feed but it's missing
    │    │     some events. Could you check the feed at {url}?"
    │    │
    │    └─ Municipality / public org
    │       → OPEN_DATA_REQUEST: "Under Finland's/Estonia's open data
    │          principles, would you publish your events as open data?"
    │
    └─ Email drafting (Claude, via headless mode)
         Inputs: org name, org URL, detected events, strategy type,
                 country, language preference
         Output: subject line + body, personalized, in correct language
         Tone: professional, brief, clear value proposition
         Stored in: api_outreach table with status "drafted"
```

**Platform clustering is the highest-leverage move.** If 30 municipalities use the same vendor, one successful email gives you 30 free API sources.

### Phase 4 — Outreach Execution & Tracking (Gmail MCP + autonomous follow-up)

**Status: Planned** — design only, not yet built. No Gmail MCP integration, no `events outreach` CLI commands.

**Input:** Approved email drafts
**Output:** Sent emails, tracked responses, new API configs

```
┌─────────────────────────────────────────────────────────┐
│                    OUTREACH LIFECYCLE                     │
│                                                          │
│  drafted → [human review] → approved → sent → tracking   │
│                                          │               │
│              ┌───────────────────────────┘               │
│              │                                           │
│              ├─ No reply after 10 days → auto follow-up  │
│              │  (max 1 follow-up per org)                │
│              │                                           │
│              ├─ Reply received → flag for processing     │
│              │  ├─ Contains API URL → auto-onboard       │
│              │  ├─ Contains iCal URL → auto-onboard      │
│              │  ├─ Positive but vague → draft follow-up  │
│              │  └─ Declined → mark declined, move on     │
│              │                                           │
│              └─ Bounced → try alternate contact          │
│                                                          │
│  REVIEW MODES:                                           │
│  ├─ Strict: human approves every email (default)         │
│  ├─ Relaxed: human approves first 5, then auto-send     │
│  │           if templates are working well               │
│  └─ Auto: no review (for low-stakes, small clubs)       │
└─────────────────────────────────────────────────────────┘
```

**Review interface** (CLI-first, web UI optional):

```bash
events outreach review                    # Show pending drafts
events outreach review --approve-all      # Batch approve
events outreach approve <id>              # Approve one
events outreach edit <id>                 # Open in $EDITOR, then approve
events outreach stats                     # Sent/replied/converted rates
events outreach stats --country estonia   # Per-country breakdown
```

**Gmail integration:**

```bash
events outreach send                      # Send all approved emails via Gmail MCP
events outreach check-replies             # Scan inbox for replies to outreach
```

**Scheduled via cron or Claude Code /loop:**
- **Daily:** check for replies, flag new responses
- **Weekly:** send follow-ups for non-replies
- **Weekly:** draft new batch for next round of sources

### Phase 5 — Ongoing Maintenance (fully autonomous)

**Status: Implemented** — health monitoring, self-healing pipeline, and deploy scripts all working.

What exists today:
- `events health` CLI with `--auto-fix` to disable sources with consecutive failures
- **Self-healing pipeline** (`src/events/healing/`) — detect → diagnose via Claude Code headless → validate → apply config fixes automatically
- `events heal` CLI command with `--dry-run`, `--source`, `--max`, `--report` options
- `deploy/events-heal.timer` — runs weekly (Sunday 04:00) via systemd
- `heal_log` DB table tracks all healing attempts and outcomes
- Change detection via page hash comparison (skips re-extraction of unchanged pages)
- Deploy scripts in `deploy/` — systemd services for API, discovery, health monitoring, healing, watchdog, and scheduled runs

What is not yet built: cost optimizer, platform migration detection, weekly status reports.

Once sources are live, the system maintains itself:

```
CONTINUOUS LOOPS (cron / Claude Code /loop)
─────────────────────────────────────────

Every 4-6 hours:
  └─ Run all enabled free sources (API + iCal)
     Track success/failure in source_runs

Daily:
  ├─ Run LLM sources within budget
  ├─ Check source health (source_runs failure rate)
  │   └─ If source fails 3x → attempt self-repair:
  │      1. Re-probe for API/iCal (site may have added one)
  │      2. Re-analyze page structure (CSS selectors may have changed)
  │      3. Regenerate config
  │      4. If still failing → disable + flag for review
  ├─ Check outreach replies
  └─ Onboard any newly granted API access

Weekly:
  ├─ Re-discover: scan for new municipality sites, new clubs
  ├─ Draft new outreach batch (10-20 orgs)
  ├─ Platform analysis: detect if sites migrated to new CMS
  └─ Generate status report (sources added, events gained, costs)

Monthly:
  ├─ Full re-probe all LLM sources for API/iCal upgrades
  ├─ Outreach effectiveness review (conversion rates)
  └─ Cost optimization: disable low-yield expensive sources
```

---

## New Database Tables

**Status: Planned** — these tables (`api_outreach`, `platform_clusters`, `expansion_runs`) are not yet created in the database. They are needed for Phase 3-4 outreach functionality.

```sql
-- Outreach tracking
api_outreach (
    id              SERIAL PRIMARY KEY,
    source_id       TEXT REFERENCES source_inventory(source_id),
    country         TEXT NOT NULL,

    -- Organization info
    org_name        TEXT NOT NULL,
    org_url         TEXT NOT NULL,
    contact_email   TEXT,
    contact_name    TEXT,
    contact_role    TEXT,           -- e.g. "webmaster", "IT", "general"

    -- Platform clustering
    platform        TEXT,           -- detected CMS/platform name
    platform_vendor TEXT,           -- vendor company if known
    cluster_id      TEXT,           -- groups sources on same platform

    -- Outreach strategy
    strategy        TEXT NOT NULL,  -- vendor_email | direct_email | fix_request | open_data
    priority_score  FLOAT,         -- from source scoring

    -- Email content
    email_subject   TEXT,
    email_body      TEXT,
    email_language  TEXT DEFAULT 'en',

    -- Lifecycle
    status          TEXT NOT NULL DEFAULT 'researched',
                    -- researched → drafted → approved → sent
                    -- → replied → onboarded | declined | bounced
    sent_at         TIMESTAMPTZ,
    followup_sent   BOOLEAN DEFAULT FALSE,
    followup_at     TIMESTAMPTZ,
    reply_received  TIMESTAMPTZ,
    reply_summary   TEXT,

    -- Result
    api_url_granted TEXT,          -- if they provided an API endpoint
    ical_url_granted TEXT,         -- if they provided an iCal feed
    new_config_id   TEXT,          -- config generated from granted access

    created_at      TIMESTAMPTZ DEFAULT now(),
    updated_at      TIMESTAMPTZ DEFAULT now()
);

-- Platform clusters (one email can unlock many sources)
platform_clusters (
    id              TEXT PRIMARY KEY,  -- e.g. "timmi-fi", "wp-events-ee"
    platform_name   TEXT NOT NULL,
    vendor_name     TEXT,
    vendor_url      TEXT,
    vendor_contact  TEXT,
    source_count    INT,               -- how many sources use this platform
    country         TEXT,
    outreach_status TEXT DEFAULT 'pending',
    created_at      TIMESTAMPTZ DEFAULT now()
);

-- Expansion runs (track progress per country)
expansion_runs (
    id              SERIAL PRIMARY KEY,
    country         TEXT NOT NULL,
    phase           TEXT NOT NULL,     -- discover | probe | outreach | maintain
    started_at      TIMESTAMPTZ,
    finished_at     TIMESTAMPTZ,
    urls_found      INT DEFAULT 0,
    apis_found      INT DEFAULT 0,
    icals_found     INT DEFAULT 0,
    configs_created INT DEFAULT 0,
    emails_drafted  INT DEFAULT 0,
    llm_cost_usd    FLOAT DEFAULT 0,
    notes           TEXT
);
```

---

## Module Structure

```
src/events/
├── expansion/                        # ✅ EXISTS — country expansion engine
│   ├── __init__.py
│   └── municipality_scanner.py       # ✅ Generate + scan municipality URLs
│   # NOT BUILT: country.py, api_prober.py (merged into discovery/prober.py),
│   #            platform_detector.py, orchestrator.py
│
├── outreach/                         # ✅ EXISTS — simplified outreach (drafts to user)
│   ├── models.py                     # ✅ OutreachStatus, OutreachTarget, EmailDraft, RawReply
│   ├── researcher.py                 # ✅ Claude Code headless org research
│   ├── drafter.py                    # ✅ Claude Code headless email drafting
│   ├── mailer.py                     # ✅ SMTP send + IMAP poll
│   └── reply_processor.py            # ✅ Parse replies, extract URLs, auto-onboard
│
├── healing/                          # ✅ EXISTS — self-healing pipeline
│   ├── detector.py                   # ✅ Find sources with chronic healable failures
│   ├── diagnoser.py                  # ✅ Claude Code headless diagnosis
│   ├── validator.py                  # ✅ Dry-run proposed fixes through pipeline
│   ├── healer.py                     # ✅ Orchestrator: detect → diagnose → validate → apply
│   └── models.py                     # ✅ HealCandidate, HealResult, HealingReport
│
├── discovery/                        # ✅ EXISTS — fully implemented, country-aware
│   ├── seeds.py                      # ✅ COUNTRY_SEEDS registry, LipasSeed, FederationSeed, SearchSeed
│   ├── classifier.py                 # ✅ EventPageClassifier with LLM classification
│   ├── onboarder.py                  # ✅ SourceOnboarder auto-generates YAML configs
│   ├── orchestrator.py               # ✅ DiscoveryOrchestrator, accepts --country parameter
│   ├── prober.py                     # ✅ SiteProber waterfall (API → iCal → structured → LLM)
│   ├── opendata_seed.py              # ✅ OpenDataSeed for Estonian business register CSV
│   ├── business_seed.py              # ✅ BusinessRegisterSeed
│   └── models.py                     # ✅ Discovery data models
│
├── pipeline/                         # ✅ EXISTS — country-aware
│   ├── normalize.py                  # ✅ Country-aware date/city normalization
│   ├── geocode.py                    # ✅ Country-aware geocoding bounds
│   └── dedup.py                      # ✅ No changes needed
│
└── cli.py                            # ✅ EXISTS — discover + health + heal commands implemented
                                      # 📋 NOT BUILT: outreach command group
```

---

## CLI — Full Command Set

```bash
# === DISCOVERY (✅ implemented) ===
events discover run --country estonia          # Full pipeline: seeds → classify → onboard
events discover seeds --country estonia        # Phase 1 only: collect seed URLs
events discover classify --country estonia     # Classify candidates with LLM
events discover onboard --country estonia      # Auto-generate YAML configs
events discover status --country estonia       # Show discovery progress
events discover add-urls <file>                # Add URLs from a text file

# === HEALTH (✅ implemented) ===
events health                                  # Check all source health (failing, stale, silent)
events health --auto-fix                       # Auto-disable sources with 3+ failures

# === EXPANSION (📋 planned — not yet built) ===
events expand --country estonia                # Full pipeline: all phases
events expand --country estonia research       # Phase 3 only: research orgs

# === OUTREACH (✅ implemented — simplified) ===
events outreach targets [--country FI]         # List LLM sources not yet contacted
events outreach research [--source X] [--limit 5]  # Research orgs + draft emails
events outreach drafts                         # Show pending email drafts
events outreach send [--source X] [--limit 10] # Send drafts to your inbox
events outreach check-replies                  # Poll IMAP inbox for replies
events outreach status                         # Dashboard: counts by status

# === HEALING (✅ implemented) ===
events heal                                    # Auto-heal all failing sources
events heal --source X --source Y              # Heal specific sources
events heal --dry-run                          # Diagnose without applying changes
events heal --max 5                            # Limit number of sources to heal
events heal --timeout 180                      # Claude Code timeout (seconds)
events heal --report                           # Output JSON report

# === MAINTENANCE (📋 planned — not yet built) ===
events maintain optimize                       # Disable expensive low-yield sources
events maintain report [--country X]           # Generate status report

# === EXISTING (✅ implemented) ===
events run [--source X] [--scheduled] [--dry-run]
events status
events sources
events serve
```

---

## The "One Command" Country Launch

**What works today (Phases 1-2):**

```bash
# Human does this once (~5 min):
vim config/countries/estonia.yaml

# Then runs:
events discover run --country estonia

# What happens automatically (✅ all implemented):
#
# Minutes 0-2:     Probe known platforms for APIs          → 3-5 API sources
# Minutes 2-7:     Scan municipalities for events          → 40-60 candidates
# Minutes 7-12:    Collect seeds (federations, web search) → 200-500 candidates
# Minutes 12-15:   Probe all candidates (waterfall)        → 20-40 free configs
# Minutes 15-20:   LLM classify ambiguous sites            → 50-100 more configs
#
# Real result: Estonia end-to-end run produced ~114 sources from ~100 domains.
```

**Future vision (Phases 3-5, not yet built):**

```bash
# After discovery, the planned outreach phase would:
#
# Minutes 20-25:   Cluster by platform, research contacts  → 10-15 vendor groups
# Minutes 25-30:   Draft outreach emails                   → 15-30 drafts ready
#
# Human reviews emails over coffee (5 min), approves batch.
#
# Week 1:          First API access replies arrive, auto-onboarded
# Week 2:          Follow-ups sent, more APIs granted
# Month 1:         60-70% of sources on free extraction
# Ongoing:         Self-healing, continuous discovery, cost optimization
```

---

## Configuration: Review Modes

**Status: Planned** — this outreach config section is not yet read by any code.

```yaml
# In config/countries/estonia.yaml (planned addition)
outreach:
  review_mode: strict          # strict | relaxed | auto
  max_emails_per_day: 10       # rate limit outreach
  follow_up_after_days: 10     # when to send follow-up
  max_follow_ups: 1            # don't spam
  sender_name: "Your Name"
  sender_context: |
    Free hobby event aggregator helping people discover
    activities in Estonia. Non-commercial project.
  languages:
    preferred: et              # draft in Estonian first
    fallback: en               # use English if org seems international
```

---

## Cost Model

| Activity | Per Country | Frequency | Cost | Status |
|----------|-------------|-----------|------|--------|
| Source discovery | Once + weekly refresh | Initial + ongoing | Free | ✅ Implemented |
| API/iCal probing | Once + monthly re-probe | Initial + ongoing | Free | ✅ Implemented |
| LLM classification | ~200 ambiguous sites | Initial | ~$0.30 | ✅ Implemented |
| LLM onboarding dry-runs | ~100 sites | Initial | ~$1-5 (actual: $0.01-0.05/site) | ✅ Implemented |
| Contact research | ~50 orgs (Claude Code headless) | Initial | ~$0.50 | ✅ Implemented |
| Email drafting | ~30 emails (Claude Code headless) | Initial + weekly | ~$0.20 | ✅ Implemented |
| Email sending | Via Gmail MCP | Ongoing | Free | 📋 Planned |
| Reply processing | Claude Code headless | Ongoing | ~$0.10/week | 📋 Planned |
| Source maintenance | Self-repair cycle | Weekly | ~$0.50/week | ✅ Implemented |
| **Implemented launch cost** | | | **~$2-6** | ✅ |
| **Full vision launch** | | | **~$3-8** | 📋 |
| **Ongoing per week** | | | **~$1-3** | 📋 |

The outreach investment pays for itself: every source converted from LLM to API saves ~$0.01/run indefinitely.

---

## Risk Mitigation

| Risk | Mitigation |
|------|------------|
| Orgs annoyed by automated email | Professional tone, clear opt-out, rate-limited, human review mode |
| GDPR concerns with contact scraping | Only use publicly listed contact emails, no personal email |
| API access revoked | Health checker detects, falls back to previous extraction method |
| Platform vendor refuses | Individual org outreach as fallback |
| Email deliverability | Send from real human address, low volume, no bulk characteristics |
| Claude Code costs spiral | Budget caps in country config, prefer free sources always |
| Source breaks after CMS update | Self-repair loop: re-probe → re-analyze → regenerate |
| Outreach language wrong | Country config sets preferred language, LLM detects org language |

# Autonomous Self-Healing Infrastructure — High-Level Design

> **Implementation Status Key:**
> - **Status: Implemented** — Working in the codebase today
> - **Status: Partial** — Some components exist, others are planned
> - **Status: Planned** — Design only, not yet built

## What This Document Covers

The operational infrastructure that keeps the Hobby Events platform running autonomously on a Linux desktop using Claude Code (Max Plan) as the reasoning engine. This is not about the application code — it's about the system that runs, monitors, heals, and evolves the application without human intervention.

**Current reality (April 2026):** The core pipeline, health monitoring, and basic systemd services are implemented. The orchestrator, Claude Code headless integration, self-healing Levels 2-3, outreach system, and daily digest are still planned. This document serves as both documentation of what exists and a blueprint for what comes next.

---

## Design Philosophy

```
Traditional system:   Human notices problem → Human diagnoses → Human fixes
This system:          System detects problem → Claude Code reasons about it → System fixes itself
                      Human gets a digest → Human intervenes only on edge cases
```

The system is designed around three principles:

1. **Everything is observable.** Every process writes structured logs, emits health signals, and records its outcomes. If something happens, the system knows about it.

2. **Everything is recoverable.** No single failure should cascade. Every component can restart independently, and Claude Code can reason about failures and apply fixes.

3. **The human is a supervisor, not an operator.** The system runs itself 24/7. The human reads a daily digest, approves outreach emails, and handles the rare edge case that Claude Code flags as "needs human judgment."

---

## System Architecture

**Status: Partial** — Systemd layer, state layer, and external connections exist. Orchestrator and Claude Code headless integration are planned.

```
┌─────────────────────────────────────────────────────────────────────┐
│                        LINUX DESKTOP (always-on)                    │
│                                                                     │
│  ┌───────────────────────────────────────────────────────────────┐  │
│  │                    SYSTEMD LAYER                              │  │
│  │                                                               │  │
│  │  [IMPLEMENTED] Service/timer files exist in deploy/:          │  │
│  │  events-scheduled.timer       ← event pipeline (every 6h)    │  │
│  │  events-health.timer          ← health checks (every 4h)     │  │
│  │  events-discovery.timer       ← new source discovery (weekly) │  │
│  │  events-watchdog.timer        ← basic watchdog (every 30 min)│  │
│  │  events-api.service           ← FastAPI always-on (port 8000)│  │
│  │                                                               │  │
│  │  [PLANNED] Not yet created:                                   │  │
│  │  hobby-events-outreach.timer  ← outreach cycle (daily)       │  │
│  │  hobby-events-digest.timer    ← daily digest (every morning) │  │
│  │  hobby-events-db.service      ← PostgreSQL (via Docker)      │  │
│  │    (DB runs via docker-compose.yaml, not a systemd service)   │  │
│  └──────────────────────────┬────────────────────────────────────┘  │
│                             │                                       │
│  ┌──────────────────────────▼────────────────────────────────────┐  │
│  │                    ORCHESTRATOR  [PLANNED]                     │  │
│  │                    (src/events/infra/orchestrator.py — not     │  │
│  │                     yet created)                               │  │
│  │                                                               │  │
│  │  Receives trigger from systemd timer                          │  │
│  │      │                                                        │  │
│  │      ├─ Simple task? → Run directly (Python)                  │  │
│  │      │   (pipeline run, health check, metric collection)      │  │
│  │      │                                                        │  │
│  │      └─ Complex/ambiguous task? → Invoke Claude Code          │  │
│  │          (diagnosis, config repair, outreach drafting,        │  │
│  │           novel failure investigation, decision-making)       │  │
│  └──────────────────────────┬────────────────────────────────────┘  │
│                             │                                       │
│  ┌──────────────────────────▼────────────────────────────────────┐  │
│  │                    CLAUDE CODE (headless)  [PLANNED]           │  │
│  │                    Max Plan — Opus 4.6 default                │  │
│  │                                                               │  │
│  │  Called via: claude -p "<prompt>" --allowedTools "..."         │  │
│  │                                                               │  │
│  │  Roles:                                                       │  │
│  │  ├─ Diagnostician: "Source X failing. Here are logs. Fix it." │  │
│  │  ├─ Healer: "Regenerate config for this broken source."      │  │
│  │  ├─ Researcher: "Investigate this org, find contacts."        │  │
│  │  ├─ Drafter: "Write an outreach email for this target."      │  │
│  │  ├─ Analyst: "What's the best next country to expand to?"    │  │
│  │  └─ Investigator: "This error is new. Understand it."        │  │
│  └──────────────────────────┬────────────────────────────────────┘  │
│                             │                                       │
│  ┌──────────────────────────▼────────────────────────────────────┐  │
│  │                    STATE LAYER                                 │  │
│  │                                                               │  │
│  │  PostgreSQL + PostGIS  [IMPLEMENTED via Docker]               │  │
│  │  ├─ events, source_inventory, source_runs [IMPLEMENTED]       │  │
│  │  ├─ api_outreach (outreach tracking) [IMPLEMENTED]            │  │
│  │  ├─ source_health (health monitoring) [IMPLEMENTED]           │  │
│  │  ├─ system_log (orchestrator actions) [PLANNED]               │  │
│  │  ├─ claude_invocations (Claude Code tracking) [PLANNED]       │  │
│  │  └─ expansion_runs (country expansion state) [IMPLEMENTED]    │  │
│  │                                                               │  │
│  │  Filesystem                                                   │  │
│  │  ├─ config/sources/*.yaml (source configs — git tracked)      │  │
│  │  │   [IMPLEMENTED: ~1,340 sources across FI + EE]             │  │
│  │  ├─ config/countries/*.yaml (country configs) [IMPLEMENTED]   │  │
│  │  ├─ config/outreach/templates/*.md (email templates) [PLANNED]│  │
│  │  ├─ logs/ (structured JSON logs, rotated) [IMPLEMENTED]       │  │
│  │  └─ README.md (project guide) [IMPLEMENTED]                   │  │
│  └───────────────────────────────────────────────────────────────┘  │
│                                                                     │
│  ┌───────────────────────────────────────────────────────────────┐  │
│  │                    EXTERNAL CONNECTIONS                        │  │
│  │                                                               │  │
│  │  Gmail MCP ──────── Send/receive outreach emails  [PLANNED]   │  │
│  │  GitHub ─────────── Config changes via git (audit trail)      │  │
│  │                     [IMPLEMENTED: git-tracked configs]         │  │
│  │  Nominatim ──────── Geocoding  [IMPLEMENTED: cached]          │  │
│  │  Anthropic API ──── LLM extraction (Haiku/Sonnet)             │  │
│  │                     [IMPLEMENTED]                              │  │
│  │  Event sources ──── ~1,340 URLs being monitored               │  │
│  │                     (1,228 FI + 112 EE)                       │  │
│  └───────────────────────────────────────────────────────────────┘  │
└─────────────────────────────────────────────────────────────────────┘
```

---

## The Orchestrator: Brain of the System

**Status: Planned** — `src/events/infra/orchestrator.py` does not exist yet. Currently, systemd timers invoke CLI commands directly (e.g., `events run`, `events health`). The orchestrator layer that decides whether to invoke Claude Code is not built.

The orchestrator is the central coordinator. It is a lightweight Python process that systemd triggers on schedule. It decides what needs to happen and whether Claude Code is needed.

### Decision Logic

```
Trigger arrives (from systemd timer)
    │
    ▼
Load current system state from DB
    │
    ├─ What type of task?
    │
    ├─ DETERMINISTIC (no Claude Code needed)
    │   │
    │   ├─ Run scheduled sources → call adapter.run() directly
    │   ├─ Collect metrics → query DB, compute, store
    │   ├─ Rotate logs → logrotate
    │   ├─ Send approved emails → Gmail MCP
    │   ├─ Send scheduled follow-ups → Gmail MCP (if date reached)
    │   └─ Basic health checks → ping endpoints, check timestamps
    │
    └─ REQUIRES REASONING (invoke Claude Code)
        │
        ├─ Source broken in novel way → "Here are the logs, diagnose and fix"
        ├─ Outreach email drafting → "Research this org, write email"
        ├─ Config regeneration → "Site structure changed, generate new config"
        ├─ Coverage analysis → "What gaps exist, what should we prioritize"
        ├─ Reply handling → "Parse this email reply, extract API endpoint"
        └─ Expansion decisions → "Evaluate these candidates, rank them"
```

### Why This Split Matters

Claude Code (Max Plan) is powerful but not infinite. Running it for every cron tick would burn through the usage allocation unnecessarily. The orchestrator handles the 90% of tasks that are deterministic (run pipeline, send email, check health) and only invokes Claude Code for the 10% that require reasoning (diagnosis, creative work, ambiguous decisions).

```
Task frequency vs. Claude Code usage:

  Every 30 min:  Watchdog check              → Python only (no Claude)
  Every 4 hours: Health checks               → Python only (flag anomalies)
  Every 6 hours: Pipeline run                → Python only (run adapters)
  Daily:         Outreach research + draft    → Claude Code (5-10 calls)
  Daily:         Digest generation            → Python + Claude Code (1 call for summary)
  Daily:         Self-healing (if needed)     → Claude Code (0-3 calls)
  Weekly:        Discovery for new sources    → Claude Code (5-10 calls)
  Weekly:        Re-probe LLM sources         → Python only (HTTP probes)
  On failure:    Novel error investigation    → Claude Code (1-2 calls)

  Estimated daily Claude Code invocations: 5-15
  Estimated weekly: 50-100
  Well within Max Plan limits.
```

---

## Systemd Services & Timers

**Status: Partial** — Basic service/timer files exist in `deploy/` for the core components (API, scheduled pipeline runs, health checks, discovery, watchdog). Outreach and digest timers are not created. The files in `deploy/` use simplified names (e.g., `events-scheduled.timer` rather than `hobby-events-runner.timer`). The service definitions below show the full planned design; the actual deployed files are simpler.

### Why systemd over cron

Cron is fine for simple scheduling, but systemd gives you dependency management (don't run pipeline if DB is down), automatic restart on failure, resource limits, structured logging to journald, and the ability to monitor timer status programmatically. The watchdog can query `systemctl list-timers` to know if anything is stuck.

### Service Definitions

```ini
# ── hobby-events-db.service ──
# PostgreSQL via Docker (always running)
[Unit]
Description=Hobby Events PostgreSQL
After=docker.service
Requires=docker.service

[Service]
Type=simple
ExecStart=/usr/bin/docker compose -f /home/user/hobby-events/docker-compose.yaml up
ExecStop=/usr/bin/docker compose -f /home/user/hobby-events/docker-compose.yaml down
Restart=always
RestartSec=30

[Install]
WantedBy=multi-user.target
```

```ini
# ── hobby-events-api.service ──
# FastAPI server (always running)
[Unit]
Description=Hobby Events API
After=hobby-events-db.service
Requires=hobby-events-db.service

[Service]
Type=simple
WorkingDirectory=/home/user/hobby-events
ExecStart=/home/user/hobby-events/.venv/bin/python -m events serve
Restart=always
RestartSec=10
Environment=DATABASE_URL=...
Environment=ANTHROPIC_API_KEY=...

[Install]
WantedBy=multi-user.target
```

```ini
# ── hobby-events-runner.timer ──
# Main pipeline: run all scheduled sources
[Unit]
Description=Run event pipeline every 6 hours

[Timer]
OnCalendar=*-*-* 00/6:00:00
Persistent=true                    # catch up if machine was off
RandomizedDelaySec=300             # jitter to avoid thundering herd

[Install]
WantedBy=timers.target
```

```ini
# ── hobby-events-runner.service ──
[Unit]
Description=Event pipeline run
After=hobby-events-db.service
Requires=hobby-events-db.service

[Service]
Type=oneshot
WorkingDirectory=/home/user/hobby-events
ExecStart=/home/user/hobby-events/.venv/bin/python -m events infra run-pipeline
TimeoutStartSec=3600               # max 1 hour per run
```

```ini
# ── hobby-events-health.timer ──
# Health checks every 4 hours
[Timer]
OnCalendar=*-*-* 02/4:00:00
Persistent=true

# ── hobby-events-outreach.timer ──
# Daily outreach cycle at 7 AM
[Timer]
OnCalendar=*-*-* 07:00:00
Persistent=true

# ── hobby-events-digest.timer ──
# Daily digest at 8 AM
[Timer]
OnCalendar=*-*-* 08:00:00
Persistent=true

# ── hobby-events-discovery.timer ──
# Weekly discovery on Mondays at 3 AM
[Timer]
OnCalendar=Mon *-*-* 03:00:00
Persistent=true

# ── hobby-events-watchdog.timer ──
# Meta-monitor every 30 minutes
[Timer]
OnCalendar=*-*-* *:00/30:00
Persistent=true
```

---

## The Watchdog: Who Watches the Watchers

**Status: Partial** — A basic `deploy/watchdog.sh` script exists, but it only performs simple checks. The sophisticated logic below (pattern detection across 24h windows, digest triggering, alert escalation, automatic timer re-enablement) is not implemented.

The watchdog is the only component that must never fail. It's deliberately simple — no Claude Code, no network calls, no complex logic. It just checks that everything else is alive.

```
Watchdog (every 30 min)
    │
    ├─ Is PostgreSQL responding?
    │   └─ No → restart hobby-events-db.service, log alert
    │
    ├─ Is FastAPI responding? (curl localhost:8000/api/v1/health)
    │   └─ No → restart hobby-events-api.service, log alert
    │
    ├─ Are all timers active? (systemctl list-timers)
    │   └─ Any dead → re-enable, log alert
    │
    ├─ Has the pipeline run in the last 7 hours?
    │   (check source_runs table for latest timestamp)
    │   └─ No → trigger immediate run, log alert
    │
    ├─ Is disk space OK? (> 10% free)
    │   └─ No → prune old logs, vacuum DB, log alert
    │
    ├─ Is the system load sane? (< 80% CPU sustained)
    │   └─ No → log warning (don't act, just flag)
    │
    ├─ Has the daily digest been sent today?
    │   (check system_log for today's digest entry)
    │   └─ No + it's past 10 AM → trigger digest, log alert
    │
    └─ Write heartbeat timestamp to /tmp/hobby-events-watchdog-alive
        (external monitoring can check this file's age)
```

### Watchdog Implementation Principles

- **No external dependencies.** It uses `systemctl`, `psql` (local socket), `curl` (localhost), and `df`. If any of these fail, the machine itself is broken.
- **No Claude Code.** The watchdog must work even if Anthropic's API is down.
- **Idempotent restarts.** Restarting an already-running service is harmless. The watchdog doesn't need to track "did I already restart this" — it just checks state and acts.
- **Alert escalation.** First occurrence: log and auto-fix. Third occurrence in 24h: add to daily digest as "needs human attention." Fifth occurrence: send immediate email alert. *(Planned — not yet implemented. The current watchdog.sh has no escalation logic.)*

---

## Self-Healing: How the System Fixes Itself

Self-healing happens at three levels, each progressively involving more reasoning.

### Level 1: Automatic Recovery (no Claude Code)

**Status: Partial** — systemd `Restart=always`, `Persistent=true`, and change detection (page hash skip) are implemented. The `events health` CLI has auto-fix capabilities (URL redirect following, basic repairs). Exponential backoff and LLM fallback skipping are handled by the pipeline. However, the orchestrator-driven coordination described here is not built.

These are deterministic fixes triggered by the orchestrator or watchdog.

```
Problem                          → Fix
───────                          ─────
Service crashed                  → systemd Restart=always handles it
Timer missed (machine was off)   → Persistent=true catches up on boot
DB connection pool exhausted     → Restart API service (clears pool)
Disk space low                   → Prune logs older than 30 days, VACUUM DB
Source returns HTTP 429           → Back off (exponential), retry next cycle
Source returns HTTP 503           → Skip this run, retry next cycle
Geocoding rate-limited           → Queue continues next run (already handled)
LLM API temporarily down         → Skip LLM sources this run, free sources still run
```

### Level 2: Pattern-Based Healing (light Claude Code)

**Status: Planned** — No automated Claude Code invocation exists. The health monitor (`events health`) can detect failing sources and stale data, but it does not invoke Claude Code for diagnosis or config repair. All healing at this level currently requires manual intervention.

The health monitor detects patterns and invokes Claude Code with a focused prompt.

```
Problem                          → Detection              → Claude Code Action
───────                          ─────────                ──────────────────
Source failing 3+ runs           → source_runs error       → "Fetch this URL, compare to
  in a row                         count tracking            config, suggest fix"

Page structure changed           → page_hashes shows       → "Old HTML vs new HTML for
  (CSS selectors broken)           content changed but       this source. Generate
                                   extraction returns 0      updated CSS selectors."

New API endpoint format          → json_map extraction     → "API response structure
                                   returns empty              changed. Here's a sample
                                                              response. Update field_map."

Source events went stale         → No new events in 14     → "Check if source still has
  (dates all in the past)          days despite successful    events. If so, extraction
                                   fetches                    may be misconfigured."
```

#### Claude Code Invocation Pattern for Healing

```bash
claude -p "
CONTEXT: You are maintaining the Hobby Events platform.
Read README.md for project rules.

PROBLEM: Source '$SOURCE_ID' has failed 3 consecutive runs.

EVIDENCE:
- Last 3 error logs: $ERROR_LOGS
- Current config: $CONFIG_YAML
- Last successful fetch was $DAYS_AGO days ago
- Page hash changed: $HASH_CHANGED

TASK:
1. Diagnose the root cause
2. If fixable: generate an updated config YAML
3. If site is down: disable the source
4. If ambiguous: write a one-line summary for the human digest

OUTPUT: Write your action to /tmp/healing-result.json with fields:
  action: 'update_config' | 'disable' | 'flag_human' | 'no_action'
  config_yaml: (if update_config)
  reason: (always)
" --allowedTools "Read,Bash(curl *),Bash(cat *)" --output-format json
```

The orchestrator reads `/tmp/healing-result.json` and applies the action. If `action` is `update_config`, it validates the new config with a dry-run before swapping it in. If it's `flag_human`, it adds it to the daily digest.

### Level 3: Novel Problem Investigation (full Claude Code session)

**Status: Planned** — No automated Claude Code sessions exist. Novel problems are currently investigated manually in interactive Claude Code sessions.

For problems that don't match known patterns, the orchestrator opens a more open-ended Claude Code session.

```
Triggers:
- 5+ sources in the same country failing simultaneously
  (platform outage? API change? network issue?)
- Cost anomaly: daily LLM spend 3x above normal
  (source returning huge pages? extraction loop?)
- Discovery pipeline returning 0 candidates for a country
  (seed URLs dead? classification broken?)
- Multiple health checks failing at once
  (systemic issue, not source-specific)

Claude Code gets broader permissions and the full project context:
claude -p "
CONTEXT: Multiple anomalies detected in the Hobby Events system.
Read README.md, then review the current state.

ANOMALIES:
$ANOMALY_LIST

TASK:
1. Investigate the root cause — these may be related
2. Propose a fix
3. If fix is safe and reversible: apply it
4. If risky: write a detailed report for human review

Always commit config changes to git with a descriptive message.
" --allowedTools "Read,Edit,Bash(curl *),Bash(git *),Bash(python *)"
```

---

## State Machine: Source Lifecycle

**Status: Partial** — The discovery-to-onboarding path (DISCOVERED -> ONBOARDED -> ACTIVE) is implemented via the discovery pipeline. Health-based transitions (ACTIVE -> DEGRADED -> DISABLED) and automated re-probing of disabled sources are planned. The outreach-based CONVERTED path is not built.

Every source moves through a lifecycle. The system manages transitions automatically.

```
                    ┌──────────────────────────────────────────────┐
                    │                                              │
                    ▼                                              │
              ┌──────────┐                                        │
              │DISCOVERED│  Discovery Engine found this URL        │
              └────┬─────┘                                        │
                   │                                              │
            classify + probe                                      │
                   │                                              │
          ┌────────┴────────┐                                     │
          ▼                 ▼                                     │
    ┌──────────┐     ┌───────────┐                               │
    │ONBOARDED │     │ REJECTED  │  Not an event source           │
    │(free)    │     └───────────┘                               │
    └────┬─────┘                                                  │
         │           ┌───────────┐                               │
         │           │ONBOARDED  │                               │
         │           │(LLM)      │──→ outreach queue             │
         │           └─────┬─────┘         │                     │
         │                 │          outreach succeeds           │
         │                 │               │                     │
         │                 │               ▼                     │
         │                 │         ┌───────────┐               │
         │                 │         │ CONVERTED │  Now free!     │
         │                 │         └─────┬─────┘               │
         │                 │               │                     │
         ├─────────────────┴───────────────┤                     │
         │                                 │                     │
         ▼                                 │                     │
   ┌──────────┐                            │                     │
   │  ACTIVE  │  Running on schedule       │                     │
   └────┬─────┘                            │                     │
        │                                  │                     │
   health check fails                     │                     │
        │                                  │                     │
        ▼                                  │                     │
   ┌──────────┐                            │                     │
   │ DEGRADED │  Errors detected           │                     │
   └────┬─────┘                            │                     │
        │                                  │                     │
   ┌────┴──────────────┐                   │                     │
   ▼                   ▼                   │                     │
self-healer       self-healer              │                     │
succeeds          fails                    │                     │
   │                   │                   │                     │
   ▼                   ▼                   │                     │
 ACTIVE           ┌──────────┐             │                     │
 (restored)       │ DISABLED │             │                     │
                  └────┬─────┘             │                     │
                       │                   │                     │
                  weekly re-probe          │                     │
                  finds new API            │                     │
                       │                   │                     │
                       └───────────────────┘──────────────────→──┘
```

---

## Logging & Audit Trail

**Status: Partial** — structlog-based logging and git-tracked configs are implemented. The `source_runs` table tracks pipeline outcomes. The `system_log` and `claude_invocations` DB tables are not created. Structured JSON log format shown below is the target; current logging uses structlog to console/journald.

Every action the system takes is recorded. This is critical for debugging and for building trust that the autonomous system is behaving correctly.

### Structured Logging

```json
{
  "timestamp": "2026-04-01T02:15:33Z",
  "component": "self-healer",
  "action": "update_config",
  "source_id": "tartu-events",
  "trigger": "3_consecutive_failures",
  "diagnosis": "CSS selector .event-list changed to .events-grid",
  "fix_applied": "Updated css_selector in config",
  "validated": true,
  "dry_run_events": 12,
  "claude_code_used": true,
  "claude_code_tokens": 4200,
  "git_commit": "a3f7b2c"
}
```

### Database Tables

**Status: Planned** — These tables are not yet created. Currently, operational data is tracked via the `source_runs` table (implemented) and structlog output.

```sql
-- Every orchestrator action
system_log (
    id SERIAL PRIMARY KEY,
    timestamp TIMESTAMPTZ DEFAULT now(),
    component TEXT NOT NULL,       -- orchestrator | watchdog | healer | outreach | discovery
    action TEXT NOT NULL,          -- run_pipeline | health_check | restart_service | ...
    trigger TEXT,                  -- timer | watchdog | manual | on_failure
    details JSONB,                 -- action-specific data
    outcome TEXT,                  -- success | partial | failed | skipped
    error_message TEXT,
    duration_ms INTEGER
);

-- Every Claude Code invocation (cost and quality tracking)
claude_invocations (
    id SERIAL PRIMARY KEY,
    timestamp TIMESTAMPTZ DEFAULT now(),
    component TEXT NOT NULL,       -- which part of the system called Claude
    prompt_summary TEXT,           -- one-line description of what was asked
    prompt_tokens INTEGER,
    response_tokens INTEGER,
    model TEXT,                    -- opus-4.6 | sonnet-4.6 | haiku-4.5
    outcome TEXT,                  -- success | partial | failed | no_action
    action_taken TEXT,             -- what the system did with Claude's response
    duration_ms INTEGER
);
```

### Git as Audit Trail

**Status: Implemented** — All source configs are git-tracked. Discovery pipeline commits are made with descriptive messages. Automated self-healer commits are planned.

All config changes — whether made by a human, by Claude Code, or by the self-healer — go through git. The orchestrator commits with a structured message:

```
[auto-healer] Update tartu-events.yaml: CSS selector drift fixed
[outreach] Add tartu-api.yaml: API access granted by org
[discovery] Add 14 new Estonian sources from federation crawl
[human] Manual fix for kide-app pagination
```

This gives you full history of who (or what) changed every config and why.

---

## Failure Scenarios & Recovery

**Status: Partial** — Scenarios 1-3 rely on systemd restart and health monitoring, which partially exist. Scenario 4 (API auth change) requires Claude Code integration (planned). Scenario 5 backup automation (nightly pg_dump) is not implemented. Scenario 6 is a future migration path.

### Scenario 1: Machine reboots unexpectedly

```
Boot sequence:
1. systemd starts hobby-events-db.service (PostgreSQL)
2. systemd starts hobby-events-api.service (waits for DB)
3. All timers re-activate with Persistent=true
4. Missed runs execute immediately (with jitter)
5. Watchdog confirms everything is up within 30 min
→ No human action needed. System self-recovers.
```

### Scenario 2: Anthropic API is down for 6 hours

```
Impact:
- LLM extraction sources return 0 events for 1-2 cycles
- Claude Code invocations fail (healing, outreach, diagnosis)
- Free sources (API, iCal) continue running normally

Handling:
- Orchestrator catches API errors, logs them, skips LLM tasks
- Watchdog sees "LLM sources failing" but recognizes API-down pattern
  (all LLM sources failing simultaneously = upstream issue, not config bug)
- No self-healing triggered (would be futile)
- Next cycle: LLM sources catch up via change detection
→ No human action needed. Temporary degradation, automatic recovery.
```

### Scenario 3: Source's website is redesigned

```
Detection:
- page_hash changes dramatically
- Extraction returns 0 events (or garbage)
- Health monitor flags after 2 failed runs

Recovery (Level 2 healing):
1. Claude Code fetches the new page
2. Compares to old page structure
3. Detects new CSS selectors / page layout
4. Generates updated config
5. Dry-run validates (extracts events successfully)
6. Swaps config, commits to git
→ No human action needed. Source back online within 4-8 hours.
```

### Scenario 4: API source changes authentication

```
Detection:
- API returns 401/403 instead of data
- Health monitor flags after 2 failed runs

Recovery:
1. Claude Code investigates: fetches API, reads error response
2. Determines: "API now requires an API key"
3. Cannot fix autonomously (doesn't have credentials)
4. Action: flag_human with message:
   "Source X now requires API key. Check their docs at [URL]."
5. Optionally: auto-draft an outreach email asking about the change
→ Human action needed. System flags it clearly in daily digest.
```

### Scenario 5: Database corruption or disk failure

*(Note: Nightly pg_dump backups are not yet automated. This is a planned preventive measure.)*

```
Prevention:
- Nightly pg_dump to a separate drive or cloud storage
- WAL archiving for point-in-time recovery
- Docker volume on a monitored filesystem

Detection:
- Watchdog: PostgreSQL not responding
- Watchdog: restart fails

Recovery:
1. Watchdog attempts restart (3 times with backoff)
2. If restart fails: send immediate email alert
3. Human restores from backup
→ Human action needed for catastrophic failure. This is acceptable.
```

### Scenario 6: The project outgrows the desktop

```
Signals:
- Pipeline runs taking > 1 hour
- 500+ sources, 50K+ events
- Multiple countries active

Migration path:
- The systemd timers map 1:1 to cloud scheduler (Cloud Scheduler, cron on a VM)
- PostgreSQL moves to managed service (Cloud SQL, RDS)
- Claude Code headless runs move to CI/CD or a lightweight VM
- The architecture is already service-oriented; no rewrites needed
→ Planned migration, not an emergency.
```

---

## Daily Rhythm: What Happens in 24 Hours

**Status: Planned** — The full automated daily schedule described below is not yet running end-to-end. Individual components can be triggered manually: `events run` (pipeline), `events health` (health checks), and discovery via CLI. The outreach cycle, daily digest, self-healing invocations, and nightly backup are not implemented. The systemd timer files in `deploy/` provide the scheduling skeleton but the full orchestrated rhythm requires the planned orchestrator.

```
00:00  ────────────────────────────────────────────────────────
       Runner timer: pipeline runs all scheduled sources
       - Free sources (API, iCal): fetch → extract → store
       - LLM sources: check page hash → skip if unchanged
       Duration: ~20-40 min

02:00  ────────────────────────────────────────────────────────
       Health timer: full health check
       - Check all sources for freshness, error rate, drift
       - Flag any that need healing

02:30  ────────────────────────────────────────────────────────
       Self-healer (if health check flagged anything):
       - Level 1: automatic fixes (retries, restarts)
       - Level 2: Claude Code diagnosis + config fix
       - Level 3: novel problem investigation (rare)

03:00  ────────────────────────────────────────────────────────
       (Monday only) Discovery timer:
       - Re-probe LLM sources for newly available APIs
       - Scan for new sources in active countries
       - Classify and onboard new candidates

06:00  ────────────────────────────────────────────────────────
       Runner timer: second pipeline run

07:00  ────────────────────────────────────────────────────────
       Outreach timer:
       - Research next batch of targets (Claude Code)
       - Draft personalized emails (Claude Code)
       - Send any previously approved emails (Gmail MCP)
       - Send scheduled follow-ups (Gmail MCP)
       - Check inbox for replies (Gmail MCP)
       - Process replies: extract endpoints, auto-onboard

08:00  ────────────────────────────────────────────────────────
       Digest timer: generate and send daily digest email
       - System health summary
       - Outreach actions needed (drafts to approve)
       - Self-healer activity
       - Discovery results
       - Cost report

08:05  ────────────────────────────────────────────────────────
       ☕ Human reads digest (5 min)
       - Approves/edits outreach drafts
       - Notes anything flagged for human judgment
       - Goes about their day

10:00  ────────────────────────────────────────────────────────
       Health timer: second health check

12:00  ────────────────────────────────────────────────────────
       Runner timer: third pipeline run

14:00  ────────────────────────────────────────────────────────
       Health timer: third health check

18:00  ────────────────────────────────────────────────────────
       Runner timer: fourth pipeline run

22:00  ────────────────────────────────────────────────────────
       Health timer: fourth health check
       Nightly backup: pg_dump to backup location

       Every 30 min throughout:
       Watchdog: quick system vitals check (< 5 sec per run)
```

---

## Bootstrap: From Zero to Autonomous

**Status: Partial** — A `deploy/setup.sh` script exists that handles basic installation. The full bootstrap sequence below is the target; currently only the core services (API, scheduled runs, health, discovery, watchdog) have service files.

### Step 1: Install Infrastructure (one-time, ~30 min)

```bash
# Install systemd service and timer files
sudo cp systemd/*.service systemd/*.timer /etc/systemd/system/
sudo systemctl daemon-reload

# Enable and start persistent services
sudo systemctl enable --now hobby-events-db.service
sudo systemctl enable --now hobby-events-api.service

# Enable all timers
sudo systemctl enable --now hobby-events-runner.timer
sudo systemctl enable --now hobby-events-health.timer
sudo systemctl enable --now hobby-events-outreach.timer
sudo systemctl enable --now hobby-events-digest.timer
sudo systemctl enable --now hobby-events-discovery.timer
sudo systemctl enable --now hobby-events-watchdog.timer
```

### Step 2: Configure Secrets

```bash
# .env file (already exists, just verify)
ANTHROPIC_API_KEY=sk-...
DATABASE_URL=postgresql://...
GMAIL_ADDRESS=your@email.com
DIGEST_RECIPIENT=your@email.com
```

### Step 3: Verify

```bash
# Check all timers are scheduled
systemctl list-timers hobby-events-*

# Trigger a test run
systemctl start hobby-events-runner.service

# Trigger a health check
systemctl start hobby-events-health.service

# Check watchdog is alive
cat /tmp/hobby-events-watchdog-alive
```

### Step 4: Walk Away

The system is now autonomous. Check your email tomorrow morning for the first digest.

---

## Cost Model

**Status: Implemented** (estimates validated for FI and EE pipeline runs)

```
Monthly cost estimate (single country, steady state):

  LLM extraction (Haiku):     ~$4-8/month  (with change detection)
  Claude Code (Max Plan):      $100 or $200/month (shared with other work)
  PostgreSQL:                  $0 (self-hosted Docker)
  Geocoding:                   $0 (Nominatim, self-hosted or public)
  Email sending:               $0 (personal Gmail)
  Compute:                     $0 (existing Linux desktop)
  ──────────────────────────────────────
  Marginal cost per country:   ~$4-8/month (LLM only)
  Fixed cost:                  Max Plan subscription

  As outreach converts LLM → free: cost decreases over time
  Target at 6 months: ~$2-3/month/country
```

---

## What This System Does NOT Do

**Status: Implemented** (these constraints are actively enforced)

Explicit boundaries to keep the scope sane:

1. **Does not auto-deploy code changes.** Claude Code can fix configs and commit them, but code changes (new features, refactors) are done in interactive Claude Code sessions by the human.

2. **Does not send outreach emails without human approval** (unless explicitly configured for low-priority targets). The default is always queue-for-review.

3. **Does not handle payment or billing.** If a source requires paid API access, it flags it for human decision.

4. **Does not run on multiple machines.** Single-machine architecture. Scaling to cloud is a future migration, not a current concern.

5. **Does not replace monitoring with hope.** Every component is monitored. The watchdog monitors the monitors. If the watchdog dies, the absence of its heartbeat file is detectable by external tools (uptime checks, cron-based file age checks).

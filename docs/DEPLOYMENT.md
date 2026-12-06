# Deployment

## Quick Start (Automated)

```bash
# One command sets up everything:
bash deploy/setup.sh
```

This installs the venv, starts PostgreSQL, initializes the schema, and enables all systemd timers.

## Manual Setup

```bash
# 1. Start PostgreSQL + PostGIS
docker compose up -d

# 2. Set environment
cp .env.example .env
# Edit: ANTHROPIC_API_KEY, DATABASE_URL, BRAVE_API_KEY (optional)

# 3. Create venv and install
python3.12 -m venv .venv
.venv/bin/pip install -e .

# 4. Initialize database
events init-db

# 5. Install Playwright (for JS-rendered sources)
playwright install chromium

# 6. Run pipeline
events run --dry-run    # Test without DB writes
events run              # Full run
```

## Updating an Existing Installation

`events init-db` also brings an existing database up to date, and it is safe to run again. Run it whenever a change touches `SCHEMA_SQL` in `src/events/db.py`, in this order:

1. Stop the writers: `systemctl --user stop events-scheduled.timer events-health.timer events-discovery.timer events-heal.timer events-outreach-poll.timer`, and wait until no `events-*.service` run is active (`systemctl --user list-units 'events-*'`).
2. Update the code (in a git checkout: `git pull`; `.venv/bin/pip install -e .` when dependencies changed).
3. `events init-db` (it reads the source configs from the project's `config/sources/`, wherever it is started).
4. `systemctl --user restart events-api.service`.
5. Start the timers again.

The 2026-11-30 change (full-text search per country) needs this order: the new code stores `fts_config`, which an old database lacks, and after `init-db` the column is NOT NULL, which the old code does not fill. The old API keeps working on the migrated database until it is restarted. On a large `events` table, building `idx_events_fts_lang` holds a write lock on the table for the time it takes.

The robots.txt change of 2026-11-30 adds the dependency `protego`, so step 2's `.venv/bin/pip install -e .` is required with that code: without it the request gate cannot be imported, so `events run`, `discover`, `health` and `heal` fail with `ModuleNotFoundError: protego`; the API does not import the gate. It needs no `init-db`, and neither do the silent-source report, the discovery attempt count (stored in the discovery state file, whose older form loads as it is) or the `fts_config` check.

The dedup key change of 2026-12-02 (the start time is in the key of a timed event, see `docs/pipeline/DEDUPLICATION.md`) needs no `init-db`. Every row stored before it keeps the key without the time until `events recompute-dedup-keys` has run once:

```bash
.venv/bin/events recompute-dedup-keys --timezone Europe/Helsinki --dry-run   # counts and sample rows, writes nothing
.venv/bin/events recompute-dedup-keys --timezone Europe/Helsinki
```

**Order.**

1. Deploy the new code to every host that runs the pipeline (the timers, and wherever `events run` is started by hand).
2. Stop the pipeline or wait out a running one: `systemctl --user stop events-scheduled.timer`, then wait until `systemctl --user is-active events-scheduled.service` says `inactive` (a run in progress shows `activating`).
3. `events recompute-dedup-keys --timezone <zone> --dry-run`, read the counts and the sample rows; then the same without `--dry-run` (with `--confirm-timezone` when it asks for it).
4. `systemctl --user start events-scheduled.timer`.

What each wrong order leads to:

- Recompute before every pipeline host has the new code (or while an old-code run is going): the old code does not know the new keys, so for every timed event it sees again whose row the recompute gave the new key, it stores a second row under the old key, and the API shows the event twice. The next recompute stops on these pairs: it lists each pair (ids, form of the key, stored instant, wall clock, title) and prints the `DELETE FROM events WHERE id IN (...)` for the old-form rows. Run it only after step 1 and 2 hold; the new-form row of each pair stays and the next run updates it. The command does not delete them itself. A collision that is not such a pair (a key of neither form, written outside the pipeline) is listed without a `DELETE` and has to be fixed by hand.
- Recompute while a new-code run is going: no harm. Its writes and the recompute wait for each other (the table lock), and until it ends the run holds back, through the old-form keys it loaded at its start, the events whose rows it knew, as before the change; nothing is stored twice.
- New code running for a while before the recompute, or no recompute at all: nothing is stored twice, but every stored timed row holds back the other sessions of its title on its day in its city, and an all-day listing of the same title and day (its key is the old form of the stored row's), until the recompute has run.

**Which `--timezone`.** The pipeline writes a start as a naive wall clock (18:00 for an event at 18:00 local time). asyncpg stores a naive datetime in the `TIMESTAMPTZ` column as a time of the writing process's zone, so the stored instant is that wall clock read in that zone, and only reading it back in the same zone gives 18:00 again. Pass the IANA name of the zone the pipeline process runs in: its `TZ` environment variable when it has one, else the host's zone. For the systemd timers (`EnvironmentFile=INSTALL_DIR/.env`):

1. `grep -E '^TZ=' INSTALL_DIR/.env` and `systemctl --user show-environment | grep -E '^TZ='`: a `TZ` there is the zone (`.env` wins).
2. Otherwise `timedatectl show -p Timezone --value` (or `readlink /etc/localtime`) on the pipeline's host.

A `TZ` line in `.env` counts for the timers, which get it at start, but not for an `events run` started by hand from a shell: the project reads `.env` after Python has set its zone, so such a run writes in the shell's `TZ` or the host's zone. If a pipeline host runs in UTC, the stored instants are the local wall clocks read as UTC (18:00 Finnish time is stored as 18:00 UTC, which is 20:00 or 21:00 in Finland); the keys and Stage 3 still work, because every write and read of the pipeline goes through the same zone, and the zone to pass is `UTC`. A host whose zone changed while it wrote rows has rows of two zones: the command then finds keys of neither form and refuses.

The command reads every stored instant in the zone given, whatever the zone of the process that runs it. Before it writes, it checks the zone against the data: every row's key must be the old or the new form computed in that zone, and some row must show a zone three hours off (a row whose key would not come out read three hours east, such as one at 21:00 or later, and one for three hours west, such as an all-day row or one before 03:00; a row already under the new key shows both). When no row can show it (a table of midday events only), it refuses unless `--confirm-timezone` is given. The dry run prints five sample rows (the stored instant in UTC, the wall clock it reads in the zone, the title): check that the wall clocks are the times the events have at their sources before confirming. A zone less than three hours off can pass the check when no row is close enough to midnight, so read the samples in any case.

The dry run reports how many rows would get the key with the start time, how many keep their key (all-day events, rows already recomputed), how many would collide and how many have a key of neither form. The real run changes every key in one transaction (pipeline writes wait for it, the API keeps reading); it changes nothing and exits 1 when a row would collide, has a key of neither form (what another zone than the pipeline's gives), or the zone is unchecked and unconfirmed. A second run changes nothing. Until the command has run, nothing is stored twice, but a stored event still holds back every other session of its title on its day in its city, as before the change. After it, an event whose start time changed at the source since it was stored is stored again at its new time beside the old row on the next run. That includes the iCal events stored before 2026-12-01 with UTC written as Finnish time: deleting the stored events of the iCal sources and running them again before the recompute avoids those pairs. The same holds for JSON-LD and JSON API (LinkedEvents) events stored before 2026-12-02 with a start in UTC or another offset, written as if it were Finnish time.

### Recomputing stored embeddings

Embeddings stored before 2026-12-01 (commit `ba9e7cc`) were built with Python's `hash()`, which gives other buckets in every process, so dedup Stage 3 compares new vectors with noise and misses those rows (`docs/pipeline/DEDUPLICATION.md`, Stage 3). The pipeline embeds only the events it inserts, so those rows keep their vectors until `events recompute-embeddings` has run:

```bash
.venv/bin/events recompute-embeddings --dry-run   # counts, writes nothing
.venv/bin/events recompute-embeddings
```

**When to run it.** Once on every database that has rows stored before 2026-12-01, after every host that runs the pipeline has the code of `ba9e7cc` or later: an older pipeline still writes `hash()` vectors for the events it inserts. Run it again after any change to `Embedder` in `src/events/pipeline/dedup.py` (its algorithm, its dimensions, or the text it is given) and after rows were written outside the pipeline without an embedding. It needs no `init-db` and no stopped timer: it can run beside a pipeline run.

It reads the stored events in id order, `--batch-size` rows at a time (default `EVENTS_EMBED_BATCH_SIZE`, 1000), computes each row's vector from its stored title and description with the current `Embedder`, and writes it only when the stored vector differs or is missing. Each batch is one transaction that locks its rows, so a pipeline run that updates one of them waits for the batch, and a failed batch changes nothing of its own; batches written before it stay written, and running the command again carries on. It prints the rows read, how many changed (of which how many had no embedding) and how many already had the current vector; the dry run prints how many would change. A second run changes nothing. A database without pgvector has no `embedding` column: the command says so and exits 1.

## Systemd Timers

The platform runs unattended via user-level systemd timers. All unit files are in `deploy/`.

| Timer | Schedule | Service | What it does |
|-------|----------|---------|-------------|
| `events-scheduled.timer` | Every 4 hours | `events run --scheduled` | Run sources whose cron schedule is due |
| `events-health.timer` | Every 4 hours (offset) | `events health --auto-fix` | Check health, disable chronic failures, list silent sources (no event in 30 days; report only) |
| `events-discovery.timer` | Monday 3:00 AM | `events discover run --search` | Discover new sources via web search |
| `events-heal.timer` | Sunday 4:00 AM | `events heal --report` | Self-healing: diagnose and fix failing sources |
| `events-outreach-poll.timer` | Every 10 minutes | `events outreach check-replies` | Poll IMAP inbox for forwarded org replies |
| `events-watchdog.timer` | Every 30 minutes | `deploy/watchdog.sh` | Check PostgreSQL, API, disk, timer status |

Always-on services:

| Service | What it does |
|---------|-------------|
| `events-api.service` | FastAPI server on port 8000 |

### Managing Timers

```bash
# List active timers
systemctl --user list-timers 'events-*'

# Check timer status
systemctl --user status events-scheduled.timer

# View logs
journalctl --user -u events-scheduled.service --since today

# Manually trigger a timer's service
systemctl --user start events-scheduled.service

# Stop a timer
systemctl --user stop events-health.timer
```

## Architecture

```
systemd timers (scheduling)
    ├── events-scheduled.timer  → events run --scheduled    (every 4h)
    ├── events-health.timer     → events health --auto-fix  (every 4h)
    ├── events-discovery.timer  → events discover run       (weekly Mon)
    ├── events-heal.timer       → events heal --report      (weekly Sun)
    ├── events-outreach-poll    → outreach check-replies    (every 10m)
    └── events-watchdog.timer   → watchdog.sh               (every 30m)

Always-on:
    └── events-api.service      → events serve              (FastAPI)

Database:
    └── docker compose          → PostgreSQL 16 + PostGIS + pgvector
```

## Environment Variables

See `.env.example` for the full list. Required:

| Variable | Description |
|----------|-------------|
| `DATABASE_URL` | PostgreSQL connection string |
| `ANTHROPIC_API_KEY` | For LLM extraction and classification |
| `BRAVE_API_KEY` | (Optional) For web search discovery seeds |
| `OUTREACH_SMTP_HOST` | (Optional) SMTP server for outreach emails |
| `OUTREACH_SMTP_USER` | (Optional) SMTP username |
| `OUTREACH_SMTP_PASS` | (Optional) SMTP password / app password |
| `OUTREACH_IMAP_HOST` | (Optional) IMAP server for reply polling |
| `OUTREACH_IMAP_USER` | (Optional) IMAP username |
| `OUTREACH_IMAP_PASS` | (Optional) IMAP password / app password |
| `OUTREACH_USER_EMAIL` | (Optional) Your email to receive drafts |

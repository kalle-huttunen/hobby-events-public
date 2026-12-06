# Self-Healing Pipeline

Automatically detects broken event sources, diagnoses the root cause via Claude Code headless, validates proposed fixes, and applies them — no human intervention required.

## How It Works

```
Detect → Diagnose → Validate → Apply

1. Detector     Find sources with 3+ consecutive failures in healable categories
2. Diagnoser    Claude Code headless fetches the page, compares to config
3. Validator    Dry-run proposed config through the real extraction pipeline
4. Healer       Apply validated fix, keep backup, log outcome to DB
```

### Stage 1: Detect (`detector.py`)

Queries the `source_runs` table for sources with consecutive failures. Filters to **healable** error categories:

| Healable (config may fix) | Not healable (site-down) |
|---------------------------|--------------------------|
| `parse` — extraction/CSS errors | `timeout` |
| `http_404` — page moved | `dns` |
| `http_403` — access changed | `connection` |
| `ssl` — certificate issues | `http_5xx` |

Prioritizes sources where the page hash has changed recently (within 14 days) — these are most likely to benefit from a config update.

### Stage 2: Diagnose (`diagnoser.py`)

Pre-fetches the source URL (or API endpoint) safely through `FetchGate` (enforcing `robots.txt`, SSRF checks, and response byte caps) and pipes a structured prompt over `stdin` to `claude -p --tools "" --output-format json`:

1. Compares the pre-fetched page snippet to the current YAML config
2. Diagnoses the failure without shell or file-write tools
3. Proposes one of four actions:

| Action | When | What happens |
|--------|------|--------------|
| `update_config` | Page structure changed, fix is clear | New YAML config generated |
| `disable` | Site permanently gone (domain dead, page removed) | Source set to `enabled: false` |
| `flag_human` | Uncertain diagnosis | Logged for manual review |
| `no_action` | Transient issue, should retry | No changes made |

Tools granted to Claude Code: none (`--tools ""`).

### Stage 3: Validate (`validator.py`)

For `update_config` actions, the proposed YAML is validated:

1. Parses as valid YAML
2. Passes `SourceConfig` Pydantic validation
3. Source ID matches the original (no accidental ID changes)
4. Dry-run through the real pipeline extracts > 0 events

Only configs that pass all checks are applied.

### Stage 4: Apply (`healer.py`)

- Backs up the original config as `<source-id>.yaml.bak`
- Writes the new config
- Logs the action, reason, event count, and Claude output to the `heal_log` DB table

## CLI

```bash
events heal                        # Auto-heal all detected failing sources
events heal --source <id>          # Heal specific source(s)
events heal --dry-run              # Diagnose and validate, but don't apply
events heal --max 5                # Limit to N sources per run
events heal --timeout 180          # Claude Code timeout in seconds (default: 120)
events heal --report               # Output JSON report to stdout
```

## Deployment

Runs daily via systemd timer:

- **Timer:** `deploy/events-heal.timer` runs daily at 03:30 (with up to 10 min random delay)
- **Service:** `deploy/events-heal.service` runs `events heal --report`
- **Timeout:** 30 minutes (`TimeoutStartSec=1800`)

```bash
# Check timer status
systemctl --user status events-heal.timer

# View last run logs
journalctl --user -u events-heal.service --since today

# Manually trigger
systemctl --user start events-heal.service
```

## Database

All healing attempts are logged to the `heal_log` table:

| Column | Description |
|--------|-------------|
| `source_id` | The healed source |
| `action` | `update_config`, `disable`, `flag_human`, or `no_action` |
| `reason` | One-line explanation from Claude Code |
| `events_after` | Event count from validation dry-run |
| `claude_output` | Full Claude Code diagnosis output |
| `created_at` | Timestamp |

## Module Structure

```
src/events/healing/
├── detector.py     # find_heal_candidates() — query DB, filter, prioritize
├── diagnoser.py    # diagnose() — invoke Claude Code headless
├── validator.py    # validate_config() — YAML parse, Pydantic, dry-run
├── healer.py       # SourceHealer — orchestrator class
└── models.py       # HealAction, HealCandidate, HealResult, HealingReport
```

## Configuration

`SourceHealer` accepts these parameters (also exposed as CLI flags):

| Parameter | Default | Description |
|-----------|---------|-------------|
| `min_failures` | 3 | Minimum consecutive failures to qualify |
| `max_heal` | 10 | Max sources to heal per run |
| `claude_timeout` | 120 | Seconds before Claude Code diagnosis times out |

## Safety

- Original configs are always backed up (`.yaml.bak`) before overwriting
- Proposed fixes must pass a real dry-run before being applied
- Source IDs cannot change (prevents accidental config swaps)
- `--dry-run` mode lets you preview what would happen without risk
- All actions are logged to `heal_log` for audit
- `flag_human` action ensures uncertain cases get human review

#!/bin/bash
# Hobby Events system watchdog — checks core services are healthy.
# Intended to run via systemd timer every 30 minutes.
# Logs to stderr (journald captures it). Exits non-zero if anything is wrong.

set -euo pipefail

INSTALL_DIR="${INSTALL_DIR:-$(cd "$(dirname "$0")/.." && pwd)}"
API_URL="${API_URL:-http://localhost:8000/api/v1/health}"
PG_HOST="${PG_HOST:-localhost}"
PG_PORT="${PG_PORT:-5432}"
PG_USER="${PG_USER:-events}"
PG_DB="${PG_DB:-hobby_events}"
ERRORS=0

log() { echo "$(date -Iseconds) watchdog: $*" >&2; }

# 1. PostgreSQL reachable (TCP against Docker container or local Postgres)
if pg_isready -h "$PG_HOST" -p "$PG_PORT" -U "$PG_USER" -d "$PG_DB" -q 2>/dev/null; then
    log "OK postgres"
else
    log "FAIL postgres — not responding"
    ERRORS=$((ERRORS + 1))
fi

# 2. API server responding
if curl -sf --max-time 5 "$API_URL" >/dev/null 2>&1; then
    log "OK api"
else
    log "FAIL api — $API_URL not responding"
    ERRORS=$((ERRORS + 1))
fi

# 3. Systemd timers not failed
FAILED_UNITS=$(systemctl --user list-units --state=failed --no-legend 'events-*' 2>/dev/null || true)
if [ -z "$FAILED_UNITS" ]; then
    log "OK timers"
else
    log "FAIL timers — failed units:"
    echo "$FAILED_UNITS" | while read -r line; do log "  $line"; done
    ERRORS=$((ERRORS + 1))
fi

# 4. Disk space > 10%
DISK_PCT=$(df "$INSTALL_DIR" --output=pcent | tail -1 | tr -d ' %')
if [ "$DISK_PCT" -lt 90 ]; then
    log "OK disk (${DISK_PCT}% used)"
else
    log "FAIL disk — ${DISK_PCT}% used (>90%)"
    ERRORS=$((ERRORS + 1))
fi

if [ "$ERRORS" -gt 0 ]; then
    log "RESULT: $ERRORS check(s) failed"
    exit 1
else
    log "RESULT: all checks passed"
    exit 0
fi

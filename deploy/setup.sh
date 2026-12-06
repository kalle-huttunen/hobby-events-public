#!/bin/bash
# Hobby Events deployment setup — idempotent, safe to re-run.
# Installs venv, starts DB, creates schema, installs systemd user timers.

set -euo pipefail

INSTALL_DIR="$(cd "$(dirname "$0")/.." && pwd)"
SYSTEMD_DIR="$HOME/.config/systemd/user"
VENV_DIR="$INSTALL_DIR/.venv"

echo "=== Hobby Events Setup ==="
echo "Install directory: $INSTALL_DIR"
echo

# 1. Check prerequisites
for cmd in python3.12 docker pg_isready; do
    if ! command -v "$cmd" &>/dev/null; then
        echo "ERROR: $cmd not found. Please install it first."
        exit 1
    fi
done

# 2. Create .env if missing
if [ ! -f "$INSTALL_DIR/.env" ]; then
    cp "$INSTALL_DIR/.env.example" "$INSTALL_DIR/.env"
    echo "Created .env from template — edit it with your API keys."
    echo "  $INSTALL_DIR/.env"
    echo
fi

# 3. Create venv and install
if [ ! -d "$VENV_DIR" ]; then
    echo "Creating Python venv..."
    python3.12 -m venv "$VENV_DIR"
fi
echo "Installing package..."
"$VENV_DIR/bin/pip" install -q -e "$INSTALL_DIR"

# 4. Start PostgreSQL via Docker Compose
echo "Starting PostgreSQL..."
docker compose -f "$INSTALL_DIR/docker-compose.yaml" up -d
echo "Waiting for PostgreSQL..."
PG_HOST="${PG_HOST:-localhost}"
PG_PORT="${PG_PORT:-5432}"
PG_USER="${PG_USER:-events}"
PG_DB="${PG_DB:-hobby_events}"
for i in $(seq 1 30); do
    if pg_isready -h "$PG_HOST" -p "$PG_PORT" -U "$PG_USER" -d "$PG_DB" -q 2>/dev/null; then break; fi
    sleep 1
done
if ! pg_isready -h "$PG_HOST" -p "$PG_PORT" -U "$PG_USER" -d "$PG_DB" -q 2>/dev/null; then
    echo "ERROR: PostgreSQL did not start within 30 seconds."
    exit 1
fi

# 5. Initialize database schema
echo "Initializing database..."
"$VENV_DIR/bin/events" init-db

# 6. Install Playwright (optional, for JS-rendered sources)
if "$VENV_DIR/bin/python" -c "import playwright" 2>/dev/null; then
    echo "Installing Playwright chromium..."
    "$VENV_DIR/bin/playwright" install chromium 2>/dev/null || echo "  (skipped — install manually if needed)"
fi

# 7. Install systemd user units
echo "Installing systemd user units..."
mkdir -p "$SYSTEMD_DIR"

SERVICES=(
    events-api.service
    events-scheduled.service
    events-scheduled.timer
    events-health.service
    events-health.timer
    events-heal.service
    events-heal.timer
    events-discovery.service
    events-discovery.timer
    events-outreach-poll.service
    events-outreach-poll.timer
    events-watchdog.service
    events-watchdog.timer
)

for unit in "${SERVICES[@]}"; do
    sed "s|INSTALL_DIR|$INSTALL_DIR|g" "$INSTALL_DIR/deploy/$unit" > "$SYSTEMD_DIR/$unit"
done

systemctl --user daemon-reload

# 8. Enable and start core timers (enable events-outreach-poll.timer manually if IMAP is configured)
TIMERS=(events-scheduled.timer events-health.timer events-heal.timer events-discovery.timer events-watchdog.timer)
for timer in "${TIMERS[@]}"; do
    systemctl --user enable --now "$timer"
    echo "  Enabled: $timer"
done

# 9. Start API service
systemctl --user enable --now events-api.service
echo "  Tip: run 'loginctl enable-linger $USER' so user timers keep running after logout."
echo "  Enabled: events-api.service"

echo
echo "=== Setup Complete ==="
echo
echo "Active timers:"
systemctl --user list-timers 'events-*' --no-pager 2>/dev/null || true
echo
echo "Next steps:"
echo "  1. Edit $INSTALL_DIR/.env with your API keys"
echo "  2. Run: events run --dry-run    (test pipeline)"
echo "  3. Run: events health            (check source health)"

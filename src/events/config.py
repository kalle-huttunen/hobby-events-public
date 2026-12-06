"""Shared configuration — .env loading, DB connection, constants."""

from __future__ import annotations

import os
from datetime import datetime, timezone
from pathlib import Path

# ---------------------------------------------------------------------------
# .env loading (once, at import time)
# ---------------------------------------------------------------------------

_PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
_env_path = _PROJECT_ROOT / ".env"

if _env_path.exists():
    for line in _env_path.read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, _, value = line.partition("=")
            os.environ.setdefault(key.strip(), value.strip())


# ---------------------------------------------------------------------------
# Database DSN
# ---------------------------------------------------------------------------

DEFAULT_DSN = "postgresql://events:events@localhost:5432/hobby_events"


def get_dsn(override: str | None = None) -> str:
    """Resolve database DSN: explicit override > DATABASE_URL env > default."""
    return override or os.environ.get("DATABASE_URL", DEFAULT_DSN)


# ---------------------------------------------------------------------------
# Fetch tunables (read from the environment on every call, never frozen)
# ---------------------------------------------------------------------------

def env_float(name: str, default: float) -> float:
    """Float from env var `name`; unset or empty gives `default`."""
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError as e:
        raise ValueError(f"{name} must be a number, got {raw!r}") from e


def env_int(name: str, default: int) -> int:
    """Integer from env var `name`; unset or empty gives `default`."""
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError as e:
        raise ValueError(f"{name} must be an integer, got {raw!r}") from e


def user_agent() -> str:
    """User-Agent for every request; names EVENTS_CONTACT when it is set."""
    contact = os.environ.get("EVENTS_CONTACT", "").strip()
    if contact:
        return f"HobbyEventsFI/0.1 (hobby event aggregator; +{contact})"
    return "HobbyEventsFI/0.1 (hobby event aggregator)"


def min_delay() -> float:
    """Seconds between two requests to one host."""
    return env_float("EVENTS_MIN_DELAY", 1.0)


def playwright_min_delay() -> float:
    """Seconds between two Playwright page loads on one host."""
    return env_float("EVENTS_PLAYWRIGHT_MIN_DELAY", 2.0)


def fetch_retries() -> int:
    """Retries after a transient failure (timeout, connection error, 5xx, 429)."""
    return env_int("EVENTS_FETCH_RETRIES", 2)


def concurrency() -> int:
    """Sources fetched and extracted at the same time."""
    return env_int("EVENTS_CONCURRENCY", 5)


def playwright_concurrency() -> int:
    """Browsers open at the same time."""
    return env_int("EVENTS_PLAYWRIGHT_CONCURRENCY", 1)


def embed_batch_size() -> int:
    """Stored events `events recompute-embeddings` reads, embeds and writes in one transaction."""
    value = env_int("EVENTS_EMBED_BATCH_SIZE", 1000)
    if value < 1:
        raise ValueError(f"EVENTS_EMBED_BATCH_SIZE must be 1 or more, got {value}")
    return value


# ---------------------------------------------------------------------------
# LLM models (read on every call; unset or empty gives the default)
# ---------------------------------------------------------------------------

def _env_str(name: str, default: str) -> str:
    return os.environ.get(name, "").strip() or default


def llm_model() -> str:
    """Model of the event extractor."""
    return _env_str("EVENTS_LLM_MODEL", "claude-haiku-5-5")


def classifier_model() -> str:
    """Model of the discovery classifier (and the onboarder's validation run)."""
    return _env_str("EVENTS_CLASSIFIER_MODEL", "claude-haiku-5-5")


def classifier_min_delay() -> float:
    """Seconds between the starts of two discovery classification calls to Claude."""
    return env_float("EVENTS_CLASSIFIER_MIN_DELAY", 1.0)


def classify_max_attempts() -> int:
    """Failed classification attempts after which a site is set `classify_failed`."""
    return max(1, env_int("EVENTS_CLASSIFY_MAX_ATTEMPTS", 3))


def classifier_stop_after() -> int:
    """Consecutive failed Claude calls after which a classification run stops."""
    return max(1, env_int("EVENTS_CLASSIFIER_STOP_AFTER", 3))


# Models that reject the effort argument (output_config.effort).
NO_EFFORT_MODEL_PREFIXES = ("claude-haiku-4-5",)


def llm_effort() -> str:
    """Effort of extractor and classifier calls; set to empty to send none."""
    return os.environ.get("EVENTS_LLM_EFFORT", "low").strip()


# Output limit (largest max_tokens) per model, by model id prefix. Every current
# model takes 128,000; the ones listed take less.
_OUTPUT_LIMITS = (("claude-haiku-4-5", 64_000),)
_DEFAULT_OUTPUT_LIMIT = 128_000


def model_output_limit(model: str) -> int:
    """Largest max_tokens the model accepts."""
    for prefix, limit in _OUTPUT_LIMITS:
        if model.startswith(prefix):
            return limit
    return _DEFAULT_OUTPUT_LIMIT


def llm_max_tokens(model: str | None = None) -> int:
    """Answer limit of an extraction call; thinking counts against it.

    The call streams, so the limit can go up to the output limit of the model
    (None: EVENTS_LLM_MODEL). A value outside 1..limit raises ValueError.
    """
    model = model or llm_model()
    value = env_int("EVENTS_LLM_MAX_TOKENS", 64_000)
    limit = model_output_limit(model)
    if not 1 <= value <= limit:
        raise ValueError(
            f"EVENTS_LLM_MAX_TOKENS must be between 1 and {limit} for {model}, got {value}"
        )
    return value


# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------

CONFIG_DIR = _PROJECT_ROOT / "config" / "sources"
COUNTRY_DIR = _PROJECT_ROOT / "config" / "countries"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def time_ago(dt: datetime | None) -> str:
    """Format a datetime as a human-readable 'time ago' string."""
    if dt is None:
        return "-"
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    delta = datetime.now(timezone.utc) - dt
    secs = int(delta.total_seconds())
    if secs < 60:
        return f"{secs}s ago"
    if secs < 3600:
        return f"{secs // 60}m ago"
    if secs < 86400:
        return f"{secs // 3600}h ago"
    return f"{secs // 86400}d ago"

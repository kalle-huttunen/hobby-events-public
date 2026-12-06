"""Shared configuration — .env loading, DB connection, constants."""

from __future__ import annotations

import os
from datetime import UTC, datetime
from pathlib import Path

# ---------------------------------------------------------------------------
# .env loading (once, at import time)
# ---------------------------------------------------------------------------

def _parse_env_value(raw: str) -> str:
    """Strip surrounding quotes and unquoted trailing `# comments` from a .env value."""
    val = raw.strip()
    if val and val[0] in ("'", '"'):
        quote = val[0]
        end = val.find(quote, 1)
        if end != -1:
            return val[1:end]
    if " #" in val:
        val = val.split(" #", 1)[0].rstrip()
    return val


_PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
_env_path = _PROJECT_ROOT / ".env"
if not _env_path.exists() and (Path.cwd() / ".env").exists():
    _env_path = Path.cwd() / ".env"

if _env_path.exists():
    for line in _env_path.read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, _, value = line.partition("=")
            key = key.removeprefix("export ")
            os.environ.setdefault(key.strip(), _parse_env_value(value))


# ---------------------------------------------------------------------------
# Database DSN
# ---------------------------------------------------------------------------

DEFAULT_DSN = "postgresql://events:events@localhost:5432/hobby_events"


def get_dsn(override: str | None = None) -> str:
    """Resolve database DSN: explicit override > DATABASE_URL env > default."""
    return override or os.environ.get("DATABASE_URL", "").strip() or DEFAULT_DSN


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

def _resolve_config_subdir(env_var: str, *parts: str) -> Path:
    override = os.environ.get(env_var, "").strip()
    if override:
        return Path(override)
    project_path = _PROJECT_ROOT.joinpath(*parts)
    if project_path.exists():
        return project_path
    cwd_path = Path.cwd().joinpath(*parts)
    return cwd_path if cwd_path.exists() else project_path


CONFIG_DIR = _resolve_config_subdir("EVENTS_CONFIG_DIR", "config", "sources")
COUNTRY_DIR = _resolve_config_subdir("EVENTS_COUNTRY_DIR", "config", "countries")


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def time_ago(dt: datetime | None) -> str:
    """Format a datetime as a human-readable 'time ago' string."""
    if dt is None:
        return "-"
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    delta = datetime.now(UTC) - dt
    secs = int(delta.total_seconds())
    if secs < 60:
        return f"{secs}s ago"
    if secs < 3600:
        return f"{secs // 60}m ago"
    if secs < 86400:
        return f"{secs // 3600}h ago"
    return f"{secs // 86400}d ago"

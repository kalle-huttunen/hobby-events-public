"""Source health checker and self-repair — detect and fix failing sources."""

from __future__ import annotations

import re
from datetime import UTC, datetime
from pathlib import Path

import httpx
import structlog
import yaml

from events.config import user_agent
from events.db import EventDatabase
from events.fetchers.gate import gate
from events.fetchers.ical import _is_google_public_ical, http_url

logger = structlog.get_logger()

# Error category patterns — order matters (first match wins)
_ERROR_PATTERNS: list[tuple[str, re.Pattern]] = [
    ("robots", re.compile(r"robots_disallowed")),
    ("rate_limited", re.compile(r"\b429\b|too many requests", re.IGNORECASE)),
    # robots.txt was down: an outage whatever the status (a 429 matched above).
    ("http_5xx", re.compile(r"robots_unreachable")),
    # The model answered, but not with a JSON array of events: about this page
    # (or the model on it), so it is not kept enabled like an API fault.
    ("llm_answer", re.compile(r"llm_error: unreadable answer")),
    # The LLM call failed (LlmError): the API or the key, not the source.
    ("llm", re.compile(r"llm_error")),
    ("timeout", re.compile(r"timeout|timed?.?out|read.?timeout|connect.?timeout", re.IGNORECASE)),
    ("dns", re.compile(r"\bdns\b|getaddrinfo|name.+not.+known|nodename.+not.+provided|name.?resolution|failed to resolve|could not resolve", re.IGNORECASE)),
    ("ssl", re.compile(r"ssl|certificate|cert.+verify|tls", re.IGNORECASE)),
    ("http_404", re.compile(r"\b404\b|not\s*found", re.IGNORECASE)),
    ("http_403", re.compile(r"\b403\b|forbidden", re.IGNORECASE)),
    ("http_5xx", re.compile(r"\b50[0-4]\b|server\s*error|bad\s*gateway|service\s*unavail", re.IGNORECASE)),
    ("connection", re.compile(
        r"connect.*(refused|reset|abort)|connection.?error|broken.?pipe|connect.?error"
        r"|connection attempts failed|server disconnected|remote.?protocol.?error|read.?error",
        re.IGNORECASE,
    )),
    ("parse", re.compile(r"json.?decode|xml.?syntax|lxml|extract|parse|beautifulsoup", re.IGNORECASE)),
]

_URL = re.compile(r"https?://\S+", re.IGNORECASE)

# Extract methods whose page hash is checked before extraction (adapter._HASHED_METHODS):
# their run on an unchanged page records raw_count 0 without asking the page anything.
_HASHED_EXTRACT_METHODS = {"llm", "smart"}

# Days without an event after which an enabled source is reported as silent.
DEFAULT_SILENT_DAYS = 30

# Faults of the infrastructure or passing ones, not of the source: a source whose
# latest error falls here is never switched off automatically.
_KEEP_ENABLED_CATEGORIES = {"llm", "timeout", "connection", "http_5xx", "rate_limited"}


def categorize_error(error_text: str) -> str:
    """Categorize a raw error string into an actionable bucket."""
    if not error_text:
        return "unknown"
    # The category comes from the message, never from a URL quoted in it
    # (a path /events/429, a host dnsclub.example).
    text = _URL.sub(" ", error_text)
    for category, pattern in _ERROR_PATTERNS:
        if pattern.search(text):
            return category
    return "unknown"


class HealthChecker:
    """Check source health and attempt self-repair for failing sources."""

    def __init__(
        self,
        db: EventDatabase,
        config_dir: str = "config/sources",
        max_failures: int = 3,
        silent_days: int = DEFAULT_SILENT_DAYS,
    ):
        self.db = db
        self.config_dir = Path(config_dir)
        self.max_failures = max_failures
        self.silent_days = silent_days

    async def check_all(self) -> dict:
        """Check health of all sources. Returns detailed summary."""
        summary = await self.db.get_health_summary()
        status = await self.db.get_source_status()

        healthy = sum(1 for r in status if r.get("success"))
        failing = sum(1 for r in status if not r.get("success"))

        # Check for stale sources (enabled but never run)
        dashboard = await self.db.get_source_dashboard()
        stale = sum(1 for r in dashboard if r.get("enabled") and not r.get("last_run"))

        # Sources with consecutive failures
        chronic = [r for r in summary if r.get("consecutive_failures", 0) >= self.max_failures]

        silent = await self.get_silent_sources()

        stats = {
            "healthy": healthy,
            "failing": failing,
            "stale": stale,
            "chronic_failures": len(chronic),
            "silent_count": len(silent),
            "silent_days": self.silent_days,
            "total_sources": len(dashboard),
            "summary": summary,
            "chronic": chronic,
            "silent": silent,
        }

        logger.info(
            "health_check", healthy=healthy, failing=failing, stale=stale,
            chronic=len(chronic), silent=len(silent),
        )
        return stats

    async def get_silent_sources(self) -> list[dict]:
        """Enabled sources whose successful runs have brought no event for `silent_days`.

        A failing source is reported as failing, so this covers the runs that
        succeed with nothing in them: an iCal feed that answers an empty body, an
        API or page that lists nothing. The source must have been run for at
        least `silent_days`. A hashed (llm, smart) source whose page has not
        changed since an extraction that found events is not silent: its later
        runs skipped the page. Report only; nothing is switched off.
        """
        rows = await self.db.get_silent_sources(self.silent_days)
        methods = self._enabled_extract_methods()
        silent = []
        for row in rows:
            method = methods.get(row["source_id"])
            if method is None:
                continue  # switched off or no longer configured
            changed = row.get("page_last_changed")
            last_events = row.get("last_events_at")
            if (
                method in _HASHED_EXTRACT_METHODS
                and changed is not None
                and last_events is not None
                and last_events >= changed
            ):
                continue
            silent.append({**row, "extract_method": method})
        if silent:
            logger.warning(
                "silent_sources", days=self.silent_days,
                sources=[r["source_id"] for r in silent],
            )
        return silent

    def _config_index(self) -> dict[str, Path]:
        """Map YAML `id` (falling back to filename stem) to its file path."""
        index: dict[str, Path] = {}
        if not self.config_dir.exists():
            return index
        for path in sorted(self.config_dir.glob("*.yaml")):
            try:
                data = yaml.safe_load(path.read_text())
            except (OSError, TypeError, ValueError, yaml.YAMLError) as e:
                logger.warning("health_config_unreadable", path=str(path), error=str(e))
                continue
            if not isinstance(data, dict):
                continue
            sid = str(data.get("id") or path.stem)
            index[sid] = path
        return index

    def _enabled_extract_methods(self) -> dict[str, str]:
        """{source id: extract method} of every enabled source config."""
        methods: dict[str, str] = {}
        for path in sorted(self.config_dir.glob("*.yaml")):
            try:
                data = yaml.safe_load(path.read_text())
            except (OSError, TypeError, ValueError, yaml.YAMLError) as e:
                logger.warning("health_config_unreadable", path=str(path), error=str(e))
                continue
            if not isinstance(data, dict) or not data.get("enabled", True):
                continue
            sid = str(data.get("id") or path.stem)
            methods[sid] = str((data.get("extract") or {}).get("method", ""))
        return methods

    async def get_failing_sources(self) -> list[dict]:
        """Get sources that have failed on their last run."""
        rows = await self.db.get_source_status()
        return [r for r in rows if not r.get("success")]

    async def get_source_history(self, source_id: str, limit: int = 10) -> list[dict]:
        """Get run history for a specific source."""
        return await self.db.get_run_history(source_id, limit=limit)

    async def disable_chronic_failures(self) -> list[str]:
        """Disable sources that have failed repeatedly.

        Reads the YAML config, sets enabled: false, writes back. A source whose
        latest error is an outage, a timeout, a rate limit or a failed LLM call
        stays enabled. Returns list of disabled source IDs.
        """
        summary = await self.db.get_health_summary()
        chronic = [r for r in summary if r.get("consecutive_failures", 0) >= self.max_failures]

        config_index = self._config_index()
        disabled = []
        for row in chronic:
            sid = row["source_id"]
            errors = row.get("last_errors") or []
            category = categorize_error(errors[0]) if errors else "unknown"
            if category in _KEEP_ENABLED_CATEGORIES:
                logger.info("chronic_failure_kept", source=sid, category=category)
                continue
            config_path = config_index.get(sid) or (self.config_dir / f"{sid}.yaml")
            if config_path.exists():
                try:
                    data = yaml.safe_load(config_path.read_text())
                except (OSError, TypeError, ValueError, yaml.YAMLError) as e:
                    logger.warning("health_config_unreadable", path=str(config_path), error=str(e))
                    continue
                if isinstance(data, dict) and data.get("enabled", True):
                    data["enabled"] = False
                    config_path.write_text(yaml.safe_dump(data, allow_unicode=True, sort_keys=False))
                    logger.warning(
                        "chronic_failure_disabled",
                        source=sid,
                        failures=row["consecutive_failures"],
                    )
                    disabled.append(sid)

        return disabled

    async def check_urls(
        self,
        source_ids: list[str] | None = None,
        limit: int | None = None,
    ) -> list[dict]:
        """Check URL reachability for source configs via HTTP HEAD (with GET fallback on 405).

        Returns list of {source_id, url, reachable, status_code, error}.
        """
        configs = sorted(self.config_dir.glob("*.yaml"))
        results: list[dict] = []

        async with httpx.AsyncClient(timeout=10.0, follow_redirects=True) as client:
            for path in configs:
                try:
                    data = yaml.safe_load(path.read_text())
                except (OSError, TypeError, ValueError, yaml.YAMLError) as e:
                    logger.warning("health_config_unreadable", path=str(path), error=str(e))
                    continue
                if not isinstance(data, dict) or not data.get("enabled", True):
                    continue
                sid = str(data.get("id") or path.stem)
                if source_ids and sid not in source_ids:
                    continue

                url = data.get("url", "")
                if not url:
                    continue

                entry = {"source_id": sid, "url": url, "reachable": False, "status_code": None, "error": None}
                try:
                    # A webcal(s):// feed is fetched over https; check the same URL.
                    target_url = http_url(url)
                    fetch_method = (data.get("fetch") or {}).get("method", "")
                    check_robots = fetch_method != "api" and not _is_google_public_ical(target_url)
                    headers = {"User-Agent": user_agent()}
                    resp = await gate.head(client, target_url, check_robots=check_robots, headers=headers)
                    if resp.status_code == 405:
                        resp = await gate.get(client, target_url, check_robots=check_robots, headers=headers)
                    entry["status_code"] = resp.status_code
                    entry["reachable"] = resp.status_code < 400
                except Exception as e:
                    entry["error"] = str(e)

                results.append(entry)
                if limit and len(results) >= limit:
                    break

        logger.info("url_check_complete", total=len(results), reachable=sum(1 for r in results if r["reachable"]))
        return results

    def generate_report(self, stats: dict) -> dict:
        """Generate a structured health report with error categorization and actions."""
        summary = stats.get("summary", [])

        # Group failing sources by error category
        by_category: dict[str, list[dict]] = {}
        for row in summary:
            if row.get("consecutive_failures", 0) == 0:
                continue
            errors = row.get("last_errors") or []
            category = categorize_error(errors[0]) if errors else "unknown"
            by_category.setdefault(category, []).append({
                "source_id": row["source_id"],
                "consecutive_failures": row.get("consecutive_failures", 0),
                "success_pct": row.get("success_pct", 0),
                "last_error": errors[0] if errors else "",
            })

        # Generate recommended actions
        actions = []
        if by_category.get("dns"):
            sources = [r["source_id"] for r in by_category["dns"]]
            actions.append({"action": "disable", "sources": sources, "reason": "DNS resolution failures — domain likely gone"})
        if by_category.get("http_404"):
            sources = [r["source_id"] for r in by_category["http_404"]]
            actions.append({"action": "disable", "sources": sources, "reason": "404 Not Found — page removed"})
        if by_category.get("ssl"):
            sources = [r["source_id"] for r in by_category["ssl"]]
            actions.append({"action": "investigate", "sources": sources, "reason": "SSL errors — certificate may be expired"})
        if by_category.get("timeout"):
            sources = [r["source_id"] for r in by_category["timeout"]]
            actions.append({"action": "investigate", "sources": sources, "reason": "Timeouts — may need longer timeout or site is slow"})

        return {
            "generated_at": datetime.now(UTC).isoformat(),
            "total_sources": stats.get("total_sources", 0),
            "healthy": stats.get("healthy", 0),
            "failing": stats.get("failing", 0),
            "stale": stats.get("stale", 0),
            "chronic_failures": stats.get("chronic_failures", 0),
            "silent_days": stats.get("silent_days", DEFAULT_SILENT_DAYS),
            "silent_sources": [
                {
                    "source_id": r["source_id"],
                    "last_events_at": r["last_events_at"].isoformat() if r.get("last_events_at") else None,
                    "recent_runs": r.get("recent_runs", 0),
                }
                for r in stats.get("silent", [])
            ],
            "by_error_category": by_category,
            "recommended_actions": actions,
        }

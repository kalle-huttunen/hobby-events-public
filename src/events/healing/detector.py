"""Detect sources that need healing — chronic failures where content has changed."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import structlog
import yaml

from events.db import EventDatabase
from events.maintenance import categorize_error

from .models import HealCandidate

logger = structlog.get_logger()

# Error categories that indicate a fixable config problem (not just site-down)
HEALABLE_CATEGORIES = {"parse", "http_404", "http_403", "ssl", "unknown"}

# Error categories that mean the site is unreachable (not fixable by config changes)
SITE_DOWN_CATEGORIES = {"timeout", "dns", "connection", "http_5xx"}


def _build_config_index(config_dir: Path) -> dict[str, Path]:
    index: dict[str, Path] = {}
    if not config_dir.exists():
        return index
    for path in sorted(config_dir.glob("*.yaml")):
        try:
            data = yaml.safe_load(path.read_text())
        except (OSError, TypeError, ValueError, yaml.YAMLError):
            continue
        if isinstance(data, dict):
            sid = str(data.get("id") or path.stem)
            index[sid] = path
    return index


async def find_heal_candidates(
    db: EventDatabase,
    config_dir: str | Path = "config/sources",
    min_failures: int = 3,
    max_candidates: int = 10,
) -> list[HealCandidate]:
    """Find sources that are good candidates for self-healing.

    Filters to sources with:
    - 3+ consecutive failures
    - Healable error category (not just site-down)
    - Prioritizes sources where page content has changed
    """
    config_dir = Path(config_dir)

    # Get health summary from DB
    summary = await db.get_health_summary()
    chronic = [r for r in summary if r.get("consecutive_failures", 0) >= min_failures]

    if not chronic:
        logger.info("heal_no_candidates")
        return []

    # Categorize errors and filter to healable
    healable = []
    for row in chronic:
        errors = row.get("last_errors") or []
        category = categorize_error(errors[0]) if errors else "unknown"
        if category in HEALABLE_CATEGORIES:
            row["_error_category"] = category
            healable.append(row)

    if not healable:
        logger.info("heal_no_healable", chronic=len(chronic))
        return []

    # Check page hash status for these sources
    source_ids = [r["source_id"] for r in healable]
    hash_status = await db.get_page_hash_status(source_ids)
    config_index = _build_config_index(config_dir)

    # Build candidates with priority scoring
    now = datetime.now(UTC)
    candidates = []
    for row in healable:
        sid = row["source_id"]
        config_path = config_index.get(sid) or (config_dir / f"{sid}.yaml")

        # Skip if config file doesn't exist or source is disabled
        if not config_path.exists():
            continue
        try:
            config_yaml = config_path.read_text()
            data = yaml.safe_load(config_yaml)
        except (OSError, TypeError, ValueError, yaml.YAMLError):
            continue
        if not isinstance(data, dict) or not data.get("enabled", True):
            continue

        # Determine if page hash changed recently
        hash_info = hash_status.get(sid)
        page_hash_changed = False
        if hash_info and hash_info["last_changed"]:
            changed_ago = now - hash_info["last_changed"]
            page_hash_changed = changed_ago < timedelta(days=14)

        errors = row.get("last_errors") or []
        candidates.append(HealCandidate(
            source_id=sid,
            consecutive_failures=row.get("consecutive_failures", 0),
            last_errors=errors[:3],
            error_category=row["_error_category"],
            page_hash_changed=page_hash_changed,
            last_successful_run=row.get("last_success"),
            config_path=config_path,
            config_yaml=config_yaml,
            source_url=data.get("url", ""),
        ))

    # Sort: page_hash_changed first, then by failure count descending
    candidates.sort(key=lambda c: (not c.page_hash_changed, -c.consecutive_failures))

    result = candidates[:max_candidates]
    logger.info(
        "heal_candidates_found",
        total=len(candidates),
        selected=len(result),
        hash_changed=sum(1 for c in result if c.page_hash_changed),
    )
    return result

"""Process forwarded org replies — extract URLs, probe, auto-onboard."""

from __future__ import annotations

import re
import shutil
from datetime import datetime, timezone
from pathlib import Path

import structlog
import yaml

from events.db import EventDatabase
from .models import RawReply, ReplyResult

logger = structlog.get_logger()

# Patterns that suggest an API or iCal feed
_ICAL_HINTS = re.compile(r"\.ics|webcal://|icalendar|calendar\s*feed", re.IGNORECASE)
_API_HINTS = re.compile(r"/api/|/wp-json/|/v[12]/events|linkedevents|rest\s*api", re.IGNORECASE)


async def process_reply(reply: RawReply, db: EventDatabase) -> ReplyResult:
    """Process a single forwarded reply.

    1. Match to outreach record by source_id
    2. Extract and classify URLs
    3. Probe promising URLs
    4. Auto-onboard if API/iCal found
    5. Update outreach_log
    """
    source_id = reply.source_id
    result = ReplyResult(
        source_id=source_id or "unknown",
        reply_summary="",
    )

    # Match to outreach record
    outreach_row = None
    if source_id:
        rows = await db.get_outreach(source_id=source_id, limit=1)
        outreach_row = rows[0] if rows else None

    if not outreach_row and not source_id:
        # Try matching by sender email domain
        source_id = await _match_by_sender(reply.from_address, db)
        if source_id:
            result.source_id = source_id
            rows = await db.get_outreach(source_id=source_id, limit=1)
            outreach_row = rows[0] if rows else None

    if not source_id:
        logger.warning("outreach_reply_no_match", from_addr=reply.from_address, subject=reply.subject)
        result.reply_summary = "Could not match reply to any outreach record"
        return result

    # Classify URLs found in reply
    api_url = None
    ical_url = None

    for url in reply.urls:
        if _ICAL_HINTS.search(url):
            ical_url = url
        elif _API_HINTS.search(url):
            api_url = url

    # If no obvious matches, probe URLs to detect API/iCal
    if not api_url and not ical_url and reply.urls:
        api_url, ical_url = await _probe_urls(reply.urls)

    result.api_url = api_url
    result.ical_url = ical_url

    # Summarize
    if api_url or ical_url:
        result.reply_summary = f"Found {'API' if api_url else 'iCal'} URL"
    else:
        result.reply_summary = _summarize_reply(reply.body)

    # Auto-onboard if we found a feed URL
    feed_url = api_url or ical_url
    if feed_url:
        onboarded = await _try_onboard(source_id, feed_url, is_ical=bool(ical_url), db=db)
        result.onboarded = onboarded
        if onboarded:
            result.reply_summary += " — auto-onboarded"

    # Update outreach record
    if outreach_row:
        update_fields: dict = {
            "status": "onboarded" if result.onboarded else "replied",
            "replied_at": datetime.now(timezone.utc),
            "reply_summary": result.reply_summary,
        }
        if api_url:
            update_fields["api_url"] = api_url
        if ical_url:
            update_fields["ical_url"] = ical_url
        await db.update_outreach(outreach_row["id"], **update_fields)

    logger.info(
        "outreach_reply_processed",
        source=source_id,
        api_url=api_url,
        ical_url=ical_url,
        onboarded=result.onboarded,
    )
    return result


async def _match_by_sender(from_address: str, db: EventDatabase) -> str | None:
    """Try to match a reply to an outreach record by sender email domain."""
    # Extract domain from "Name <email@domain>" format
    match = re.search(r"@([\w.-]+)", from_address)
    if not match:
        return None
    domain = match.group(1).lower()

    # Search outreach records whose org_url contains this domain
    rows = await db.get_outreach(status="sent_to_user", limit=100)
    for row in rows:
        org_url = (row.get("org_url") or "").lower()
        if domain in org_url:
            return row["source_id"]
    return None


async def _probe_urls(urls: list[str]) -> tuple[str | None, str | None]:
    """Probe a list of URLs to detect API/iCal feeds."""
    api_url = None
    ical_url = None

    try:
        from events.discovery.prober import SiteProber
        prober = SiteProber()

        for url in urls[:5]:  # Limit probing
            try:
                result = await prober.probe(url)
                if result and result.probe_type == "ical":
                    ical_url = url
                    break
                elif result and result.probe_type in ("api", "wp_rest", "linkedevents"):
                    api_url = url
                    break
            except Exception:
                continue
    except ImportError:
        logger.warning("outreach_prober_unavailable")

    return api_url, ical_url


async def _try_onboard(
    source_id: str,
    feed_url: str,
    is_ical: bool,
    db: EventDatabase,
) -> bool:
    """Try to update an existing source config to use the new feed URL."""
    config_dir = Path("config/sources")
    config_path = config_dir / f"{source_id}.yaml"

    if not config_path.exists():
        logger.warning("outreach_onboard_no_config", source=source_id)
        return False

    try:
        # Read current config
        current_yaml = config_path.read_text()
        data = yaml.safe_load(current_yaml)
        if not data:
            return False

        # Backup
        backup_path = config_path.with_suffix(".yaml.bak")
        shutil.copy2(config_path, backup_path)

        # Update config to use the new feed
        if is_ical:
            data["url"] = feed_url
            data["fetch"] = {"method": "ical"}
            data["extract"] = {"method": "ical"}
        else:
            data["url"] = feed_url
            data["fetch"] = {"method": "api"}
            data["extract"] = {"method": "json_map"}

        # Write updated config
        config_path.write_text(yaml.dump(data, allow_unicode=True, sort_keys=False))

        # Validate with dry-run
        from events.healing.validator import validate_config
        new_yaml = config_path.read_text()
        passed, event_count, errors = await validate_config(new_yaml, source_id)

        if passed:
            logger.info(
                "outreach_onboard_success",
                source=source_id,
                feed_url=feed_url,
                events=event_count,
            )
            return True
        else:
            # Restore backup
            shutil.copy2(backup_path, config_path)
            logger.warning(
                "outreach_onboard_validation_failed",
                source=source_id,
                errors=errors,
            )
            return False

    except Exception as e:
        # Restore backup if it exists
        backup_path = config_path.with_suffix(".yaml.bak")
        if backup_path.exists():
            shutil.copy2(backup_path, config_path)
        logger.error("outreach_onboard_error", source=source_id, error=str(e))
        return False


def _summarize_reply(body: str) -> str:
    """Generate a brief summary of the reply content."""
    # Take first meaningful line (skip forwarding headers)
    lines = body.strip().splitlines()
    for line in lines:
        line = line.strip()
        if line and not line.startswith(">") and not line.startswith("---") and len(line) > 10:
            return line[:120]
    return "Reply received (no summary)"

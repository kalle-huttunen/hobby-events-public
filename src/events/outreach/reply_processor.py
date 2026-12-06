"""Process forwarded org replies — extract URLs, probe, auto-onboard."""

from __future__ import annotations

import json
import re
import shutil
from datetime import UTC, datetime
from email.utils import parseaddr
from pathlib import Path
from urllib.parse import parse_qsl, urlparse, urlsplit

import httpx
import structlog
import yaml

from events.config import CONFIG_DIR, user_agent
from events.db import EventDatabase
from events.fetchers.gate import UnsafeUrlError, gate, validate_public_url
from events.fetchers.ical import http_url
from events.healing.detector import _build_config_index
from events.models import _SAFE_ID_RE as _SAFE_SOURCE_ID_RE

from .models import RawReply, ReplyResult

logger = structlog.get_logger()

# Patterns that suggest an API or iCal feed
_ICAL_HINTS = re.compile(r"\.ics(?:\?|$)|webcals?://|icalendar|calendar\s*feed", re.IGNORECASE)
_API_HINTS = re.compile(r"/api/|/wp-json/|/v[12]/events|linkedevents|rest\s*api", re.IGNORECASE)


def _safe_urls(urls: list[str]) -> list[str]:
    safe: list[str] = []
    for url in urls:
        try:
            validate_public_url(http_url(url), resolve_dns=False)
            safe.append(url)
        except UnsafeUrlError:
            continue
    return safe


async def process_reply(reply: RawReply, db: EventDatabase) -> ReplyResult:
    """Process a single forwarded reply.

    1. Match to an existing outreach record by validated source_id or sender domain
    2. Validate and classify URLs (blocking private/internal URLs)
    3. Probe promising URLs
    4. Auto-onboard if API/iCal found and dry-run validates
    5. Update outreach_log
    """
    source_id = reply.source_id
    if source_id and (not _SAFE_SOURCE_ID_RE.fullmatch(source_id) or ".." in source_id):
        source_id = None

    result = ReplyResult(
        source_id=source_id or "unknown",
        reply_summary="",
    )

    # Match to an existing outreach record (never act on unmatched emails)
    outreach_row = None
    if source_id:
        rows = await db.get_outreach(source_id=source_id, limit=1)
        outreach_row = rows[0] if rows else None

    if not outreach_row and not source_id:
        source_id = await _match_by_sender(reply.from_address, db)
        if source_id:
            result.source_id = source_id
            rows = await db.get_outreach(source_id=source_id, limit=1)
            outreach_row = rows[0] if rows else None

    if not source_id or not outreach_row:
        logger.warning("outreach_reply_no_match", from_addr=reply.from_address, subject=reply.subject)
        result.reply_summary = "Could not match reply to any outreach record"
        return result

    result.matched = True
    candidate_urls = _safe_urls(reply.urls)

    # Classify URLs found in reply
    api_url = None
    ical_url = None

    for url in candidate_urls:
        if _ICAL_HINTS.search(url):
            ical_url = url
        elif _API_HINTS.search(url):
            api_url = url

    # If no obvious matches, probe URLs to detect API/iCal
    if not api_url and not ical_url and candidate_urls:
        api_url, ical_url = await _probe_urls(candidate_urls)

    result.api_url = api_url
    result.ical_url = ical_url

    # Prefer iCal when both are present (deterministic, no field_map guessing)
    feed_url = ical_url or api_url
    is_ical = feed_url is not None and feed_url == ical_url

    # Summarize
    if feed_url:
        result.reply_summary = f"Found {'iCal' if is_ical else 'API'} URL"
    else:
        result.reply_summary = _summarize_reply(reply.body)

    # Auto-onboard if we found a feed URL
    if feed_url:
        onboarded = await _try_onboard(source_id, feed_url, is_ical=is_ical, db=db)
        result.onboarded = onboarded
        if onboarded:
            result.reply_summary += " — auto-onboarded"

    # Update outreach record (do not downgrade already-onboarded records on follow-up replies)
    already_onboarded = outreach_row.get("status") == "onboarded"
    update_fields: dict = {
        "status": "onboarded" if (result.onboarded or already_onboarded) else "replied",
        "replied_at": datetime.now(UTC),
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
    """Try to match a reply to an outreach record by parsed sender email domain."""
    _, addr = parseaddr(from_address or "")
    if "@" not in addr:
        return None
    domain = addr.rsplit("@", 1)[1].strip().lower().removeprefix("www.")
    if not domain:
        return None

    rows = await db.get_outreach(status="sent_to_user", limit=1000)
    for row in rows:
        org_url = row.get("org_url") or ""
        org_host = (urlsplit(org_url).hostname or "").lower().removeprefix("www.")
        if org_host and (
            domain == org_host
            or domain.endswith("." + org_host)
            or org_host.endswith("." + domain)
        ):
            return row["source_id"]
    return None


def _looks_like_event_json(data: object) -> bool:
    if isinstance(data, list):
        return bool(data) and isinstance(data[0], dict)
    if isinstance(data, dict):
        for key in ("data", "events", "items", "results"):
            val = data.get(key)
            if isinstance(val, list) and val and isinstance(val[0], dict):
                return True
    return False


async def _probe_urls(urls: list[str]) -> tuple[str | None, str | None]:
    """Probe a list of URLs to detect direct iCal/JSON feeds or HTML-linked feeds."""
    api_url = None
    ical_url = None

    # First check direct feed responses (raw .ics or event-bearing JSON)
    async with httpx.AsyncClient(timeout=15.0, follow_redirects=True) as client:
        for url in urls[:5]:
            try:
                resp = await gate.get(client, http_url(url), headers={"User-Agent": user_agent()})
                if resp.status_code != 200:
                    continue
                ctype = resp.headers.get("content-type", "").lower()
                text = resp.text.lstrip("\ufeff \t\r\n")
                if "text/calendar" in ctype or text.upper().startswith("BEGIN:VCALENDAR"):
                    return api_url, url
                if ("application/json" in ctype or text.startswith(("{", "["))) and api_url is None:
                    try:
                        parsed_json = json.loads(text)
                        if _looks_like_event_json(parsed_json):
                            api_url = url
                    except json.JSONDecodeError:
                        pass
            except Exception:
                continue

    if ical_url:
        return api_url, ical_url

    try:
        from events.discovery.prober import SiteProber
        prober = SiteProber()

        for url in urls[:5]:  # Limit probing
            try:
                result = await prober.probe(http_url(url))
                if not result or not result.reachable:
                    continue
                if result.ical_url:
                    ical_url = result.ical_url
                    break
                if result.wp_api_endpoint and api_url is None:
                    api_url = result.wp_api_endpoint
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
    """Validate and update an existing source config to use the new feed URL."""
    if not _SAFE_SOURCE_ID_RE.fullmatch(source_id) or ".." in source_id:
        return False

    config_dir = CONFIG_DIR if CONFIG_DIR.exists() else Path("config/sources")
    config_index = _build_config_index(config_dir)
    config_path = config_index.get(source_id) or (config_dir / f"{source_id}.yaml")

    if not config_path.exists():
        logger.warning("outreach_onboard_no_config", source=source_id)
        return False

    try:
        current_yaml = config_path.read_text()
        data = yaml.safe_load(current_yaml)
        if not isinstance(data, dict):
            return False

        updated = dict(data)
        updated["url"] = feed_url
        updated["enabled"] = True
        if is_ical:
            updated["fetch"] = {"method": "ical"}
            updated["extract"] = {"method": "ical"}
            updated.pop("api", None)
        else:
            parsed = urlparse(feed_url)
            query_params = dict(parse_qsl(parsed.query, keep_blank_values=True))
            path_str = parsed.path or "/"
            is_tribe_v1 = "/tribe/events/v1/" in path_str
            is_wp_v2 = "/wp-json/wp/v2/" in path_str
            if is_tribe_v1:
                query_params.setdefault("per_page", "50")
                response_path = "events"
                field_map = {
                    "title": "title",
                    "description": "description",
                    "start_date": "start_date",
                    "end_date": "end_date",
                    "location_name": "venue.venue",
                    "address": "venue.address",
                    "city": "venue.city",
                    "source_url": "url",
                }
            elif is_wp_v2:
                query_params.setdefault("per_page", "50")
                response_path = "."
                field_map = {
                    "title": "title.rendered",
                    "description": "excerpt.rendered|content.rendered",
                    "start_date": "date",
                    "source_url": "link",
                }
            else:
                response_path = "data"
                field_map = {}

            updated["fetch"] = {"method": "api"}
            updated["extract"] = {"method": "json_map"}
            updated["api"] = {
                "base_url": f"{parsed.scheme}://{parsed.netloc}",
                "endpoint": path_str,
                "params": query_params,
                "response_path": response_path,
                "field_map": field_map,
            }

        new_yaml = yaml.safe_dump(updated, allow_unicode=True, sort_keys=False)

        # Validate BEFORE overwriting the config file on disk
        from events.healing.validator import validate_config
        passed, event_count, errors = await validate_config(new_yaml, source_id)

        if passed:
            backup_path = config_path.with_suffix(".yaml.bak")
            shutil.copy2(config_path, backup_path)
            config_path.write_text(new_yaml)
            logger.info(
                "outreach_onboard_success",
                source=source_id,
                feed_url=feed_url,
                events=event_count,
            )
            return True

        logger.warning(
            "outreach_onboard_validation_failed",
            source=source_id,
            errors=errors,
        )
        return False

    except Exception as e:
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

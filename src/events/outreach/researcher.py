"""Research organizations — find contacts and detect platform via Claude Code headless."""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path

import structlog

from .models import OutreachTarget

logger = structlog.get_logger()

RESEARCH_PROMPT = """\
CONTEXT: You are researching an organization for the Hobby Events platform.
We aggregate hobby event data into a free, searchable database.
We want to contact this organization to request API or iCal access.

ORGANIZATION:
- Name: {org_name}
- Website: {source_url}
- Country: {country_id}
- Current extraction: {extract_method} (expensive HTML scraping)

TASK:
1. Fetch the website with curl: {source_url}
2. Also try common contact pages (append to base domain):
   /about, /contact, /yhteystiedot, /kontakt, /kontakta-oss, /meistä
3. Find contact email addresses. Prefer technical/IT/webmaster contacts.
   Fallback to info@ or general contact.
4. Detect the CMS/platform: WordPress, Drupal, Joomla, Wix, Squarespace,
   or known event platforms (Timmi, Venuu, Entryway, etc.)
5. Note if you find any existing API endpoints or iCal/calendar feed links.

OUTPUT: Write ONLY a JSON file to {output_path} with exactly:
{{
  "contact_email": "email@example.com or null",
  "platform": "wordpress|drupal|custom|null",
  "research_notes": "Brief notes: what you found, any API/iCal hints"
}}

Write ONLY the JSON file. Do not modify any other files.
"""


async def research_org(
    source_id: str,
    source_url: str,
    org_name: str,
    country_id: str = "FI",
    extract_method: str = "smart",
    timeout: int = 120,
) -> OutreachTarget:
    """Invoke Claude Code headless to research an organization.

    Returns an OutreachTarget with contact info and platform detection.
    """
    output_path = Path(f"/tmp/outreach-research-{source_id}.json")
    output_path.unlink(missing_ok=True)
    start = time.monotonic()

    prompt = RESEARCH_PROMPT.format(
        org_name=org_name,
        source_url=source_url,
        country_id=country_id,
        extract_method=extract_method,
        output_path=output_path,
    )

    try:
        proc = await asyncio.create_subprocess_exec(
            "claude", "-p", prompt,
            "--allowedTools", "Read,Bash(curl *),Bash(cat *),Write",
            "--output-format", "json",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        await asyncio.wait_for(proc.communicate(), timeout=timeout)
        elapsed = time.monotonic() - start

        if output_path.exists():
            raw = output_path.read_text()
            output_path.unlink(missing_ok=True)
            data = json.loads(raw)

            logger.info(
                "outreach_research_done",
                source=source_id,
                contact=data.get("contact_email"),
                platform=data.get("platform"),
                duration=f"{elapsed:.1f}s",
            )

            return OutreachTarget(
                source_id=source_id,
                org_name=org_name,
                org_url=source_url,
                contact_email=data.get("contact_email"),
                platform=data.get("platform"),
                country_id=country_id,
                extract_method=extract_method,
                research_notes=data.get("research_notes", ""),
            )

        logger.warning("outreach_research_no_output", source=source_id)
        return OutreachTarget(
            source_id=source_id,
            org_name=org_name,
            org_url=source_url,
            country_id=country_id,
            extract_method=extract_method,
            research_notes="Claude Code produced no output file",
        )

    except asyncio.TimeoutError:
        logger.warning("outreach_research_timeout", source=source_id, timeout=timeout)
        return OutreachTarget(
            source_id=source_id,
            org_name=org_name,
            org_url=source_url,
            country_id=country_id,
            extract_method=extract_method,
            research_notes=f"Research timed out after {timeout}s",
        )

    except Exception as e:
        logger.error("outreach_research_error", source=source_id, error=str(e))
        return OutreachTarget(
            source_id=source_id,
            org_name=org_name,
            org_url=source_url,
            country_id=country_id,
            extract_method=extract_method,
            research_notes=f"Research error: {e}",
        )
    finally:
        output_path.unlink(missing_ok=True)

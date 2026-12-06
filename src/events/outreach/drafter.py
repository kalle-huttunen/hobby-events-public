"""Draft personalized outreach emails via Claude Code headless."""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path

import structlog

from .models import OutreachTarget

logger = structlog.get_logger()

# Language name mapping for the prompt
LANGUAGE_NAMES = {
    "fi": "Finnish",
    "et": "Estonian",
    "sv": "Swedish",
    "en": "English",
    "no": "Norwegian",
    "da": "Danish",
}

DRAFT_PROMPT = """\
CONTEXT: Draft an outreach email for the Hobby Events platform.
We aggregate hobby events from multiple countries into a free, searchable database.
This is a non-commercial project that gives organizations more visibility for their events.

RECIPIENT:
- Organization: {org_name}
- Website: {org_url}
- Contact email: {contact_email}
- Detected platform: {platform}
- Country: {country_id}

We already collect their events but use expensive HTML scraping.
We want to ask if they can provide a structured event feed.

INSTRUCTIONS:
- Write the email in {language_name} ({language_code})
- Professional, friendly, brief (under 200 words)
- Explain the benefit: their events get more visibility to hobbyists
- Ask specifically for ANY of: iCal/calendar feed, REST API, JSON data feed
- Mention this is a non-commercial hobby project
- If platform is WordPress, mention WP REST API (/wp-json/wp/v2/) specifically
- If they have iCal already visible on the site, mention you found it but need the URL
- Do NOT mention scraping or HTML extraction — just say you'd like structured data

OUTPUT: Write ONLY a JSON file to {output_path}:
{{
  "subject": "Email subject line",
  "body": "Full email body text"
}}

Write ONLY the JSON file. Do not modify any other files.
"""


async def draft_email(
    target: OutreachTarget,
    language: str | None = None,
    timeout: int = 90,
) -> tuple[str, str]:
    """Draft a personalized outreach email.

    Returns (subject, body).
    """
    output_path = Path(f"/tmp/outreach-draft-{target.source_id}.json")
    output_path.unlink(missing_ok=True)
    start = time.monotonic()

    # Determine language
    if not language:
        language = _language_for_country(target.country_id)
    lang_name = LANGUAGE_NAMES.get(language, "English")

    prompt = DRAFT_PROMPT.format(
        org_name=target.org_name,
        org_url=target.org_url,
        contact_email=target.contact_email or "unknown",
        platform=target.platform or "unknown",
        country_id=target.country_id,
        language_name=lang_name,
        language_code=language,
        output_path=output_path,
    )

    try:
        proc = await asyncio.create_subprocess_exec(
            "claude", "-p", prompt,
            "--allowedTools", "Write",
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

            subject = data.get("subject", f"Event data request — {target.org_name}")
            body = data.get("body", "")

            logger.info(
                "outreach_draft_done",
                source=target.source_id,
                language=language,
                duration=f"{elapsed:.1f}s",
            )
            return subject, body

        logger.warning("outreach_draft_no_output", source=target.source_id)
        return _fallback_draft(target, language)

    except asyncio.TimeoutError:
        logger.warning("outreach_draft_timeout", source=target.source_id, timeout=timeout)
        return _fallback_draft(target, language)

    except Exception as e:
        logger.error("outreach_draft_error", source=target.source_id, error=str(e))
        return _fallback_draft(target, language)

    finally:
        output_path.unlink(missing_ok=True)


def _language_for_country(country_id: str) -> str:
    """Get primary language for a country ID."""
    try:
        from events.country import load_country
        country = load_country(country_id.lower() if len(country_id) <= 3 else country_id)
        return country.languages[0] if country.languages else "en"
    except Exception:
        mapping = {"FI": "fi", "EE": "et", "SE": "sv", "NO": "no"}
        return mapping.get(country_id.upper(), "en")


def _fallback_draft(target: OutreachTarget, language: str) -> tuple[str, str]:
    """Simple template fallback if Claude Code fails."""
    if language == "fi":
        subject = f"Tapahtumatietojen rajapintapyyntö — {target.org_name}"
        body = (
            f"Hei,\n\n"
            f"Ylläpidämme harrastustapahtumien hakupalvelua, joka kokoaa tapahtumia "
            f"eri lähteistä yhteen paikkaan. Sivustonne {target.org_url} sisältää "
            f"mielenkiintoisia tapahtumia.\n\n"
            f"Olisiko mahdollista saada tapahtumatieto rakenteisessa muodossa, "
            f"esimerkiksi iCal-syötteenä, API-rajapintana tai JSON-datana? "
            f"Tämä tekisi tapahtumienne näkyvyyden paremmaksi.\n\n"
            f"Kyseessä on ei-kaupallinen harrasteprojekti.\n\n"
            f"Ystävällisin terveisin"
        )
    elif language == "et":
        subject = f"Sündmuste andmete päring — {target.org_name}"
        body = (
            f"Tere,\n\n"
            f"Haldame harrastustegevuste sündmuste otsinguteenust, mis koondab "
            f"sündmusi erinevatest allikatest. Teie veebileht {target.org_url} "
            f"sisaldab huvitavaid sündmusi.\n\n"
            f"Kas oleks võimalik saada sündmuste andmeid struktureeritud kujul, "
            f"näiteks iCal-voog, API või JSON-andmetena?\n\n"
            f"Tegemist on mitteärilise hobiprojektiga.\n\n"
            f"Lugupidamisega"
        )
    else:
        subject = f"Event data feed request — {target.org_name}"
        body = (
            f"Hello,\n\n"
            f"We maintain a hobby event search service that aggregates events "
            f"from various sources. Your website {target.org_url} has interesting "
            f"event listings.\n\n"
            f"Would it be possible to get event data in a structured format, "
            f"such as an iCal feed, API endpoint, or JSON data?\n\n"
            f"This is a non-commercial hobby project.\n\n"
            f"Best regards"
        )
    return subject, body

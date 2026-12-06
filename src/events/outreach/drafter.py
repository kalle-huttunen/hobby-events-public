"""Draft personalized outreach emails via Claude Code headless."""

from __future__ import annotations

import asyncio
import time

import structlog

from .models import OutreachTarget
from .researcher import _parse_json_object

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

OUTPUT: Return ONLY a raw JSON object (no markdown, no explanation):
{{
  "subject": "Email subject line",
  "body": "Full email body text"
}}
"""


async def draft_email(
    target: OutreachTarget,
    language: str | None = None,
    timeout: int = 90,
) -> tuple[str, str]:
    """Draft a personalized outreach email (tool-less Claude Code headless).

    Returns (subject, body).
    """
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
    )

    proc: asyncio.subprocess.Process | None = None
    try:
        proc = await asyncio.create_subprocess_exec(
            "claude", "-p",
            "--tools", "",
            "--output-format", "json",
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await asyncio.wait_for(
            proc.communicate(input=prompt.encode("utf-8")),
            timeout=timeout,
        )
        elapsed = time.monotonic() - start
        raw_stderr = stderr.decode("utf-8", errors="replace").strip() if stderr else ""
        if proc.returncode not in (0, None):
            raise RuntimeError(f"claude exited with {proc.returncode}: {raw_stderr[:200]}")

        raw_stdout = stdout.decode("utf-8", errors="replace").strip() if stdout else ""
        if raw_stdout:
            data = _parse_json_object(raw_stdout)

            subject = str(data.get("subject") or f"Event data request — {target.org_name}")
            body = str(data.get("body") or "")

            logger.info(
                "outreach_draft_done",
                source=target.source_id,
                language=language,
                duration=f"{elapsed:.1f}s",
            )
            return subject, body

        logger.warning("outreach_draft_no_output", source=target.source_id)
        return _fallback_draft(target, language)

    except TimeoutError:
        logger.warning("outreach_draft_timeout", source=target.source_id, timeout=timeout)
        return _fallback_draft(target, language)

    except Exception as e:
        logger.error("outreach_draft_error", source=target.source_id, error=str(e))
        return _fallback_draft(target, language)
    finally:
        if proc is not None and proc.returncode is None:
            proc.kill()
            await proc.wait()


def _language_for_country(country_id: str) -> str:
    """Get primary language for a country name or ISO code."""
    try:
        from events.country import load_country, resolve_country_id

        resolved = resolve_country_id(country_id)
        if resolved:
            country = load_country(resolved)
            return country.languages[0] if country.languages else "en"
    except Exception:
        pass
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

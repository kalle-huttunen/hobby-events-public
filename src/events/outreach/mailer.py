"""Email sending (SMTP) and receiving (IMAP) for outreach."""

from __future__ import annotations

import asyncio
import os
import re
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser

import structlog

from .models import RawReply

logger = structlog.get_logger()

# ---------------------------------------------------------------------------
# Configuration helpers
# ---------------------------------------------------------------------------


def get_smtp_config() -> dict:
    return {
        "host": os.environ.get("OUTREACH_SMTP_HOST", "smtp.gmail.com"),
        "port": int(os.environ.get("OUTREACH_SMTP_PORT", "587")),
        "user": os.environ.get("OUTREACH_SMTP_USER", ""),
        "pass": os.environ.get("OUTREACH_SMTP_PASS", ""),
    }


def get_imap_config() -> dict:
    return {
        "host": os.environ.get("OUTREACH_IMAP_HOST", "imap.gmail.com"),
        "user": os.environ.get("OUTREACH_IMAP_USER", ""),
        "pass": os.environ.get("OUTREACH_IMAP_PASS", ""),
    }


# ---------------------------------------------------------------------------
# Sending drafts to user
# ---------------------------------------------------------------------------


async def send_draft_to_user(draft: dict, user_email: str, smtp_config: dict):
    """Send an outreach draft to the user's inbox via SMTP.

    The email includes the org's contact address so the user can forward it.
    The subject includes [Outreach:source_id] for reply matching.
    """
    import aiosmtplib

    if not smtp_config.get("user"):
        raise ValueError("OUTREACH_SMTP_USER is not configured")

    source_id = re.sub(r"[\r\n]+", "", str(draft["source_id"]))
    contact = re.sub(r"[\r\n]+", " ", str(draft.get("contact_email") or "[no contact found]"))
    raw_subject = re.sub(r"[\r\n]+", " ", str(draft.get("subject") or "Event data request")).strip()

    msg = EmailMessage()
    msg["Subject"] = f"[Outreach:{source_id}] {raw_subject}"
    msg["From"] = smtp_config["user"]
    msg["To"] = user_email
    msg["X-Outreach-Source"] = source_id

    body = (
        f"{'━' * 50}\n"
        f"FORWARD TO: {contact}\n"
        f"Source: {source_id}\n"
        f"{'━' * 50}\n\n"
        f"{draft.get('body', '')}\n\n"
        f"{'━' * 50}\n"
        f"[Outreach:{source_id}]\n"
    )
    msg.set_content(body)

    await aiosmtplib.send(
        msg,
        hostname=smtp_config["host"],
        port=smtp_config["port"],
        username=smtp_config["user"],
        password=smtp_config["pass"],
        start_tls=True,
    )

    logger.info("outreach_draft_sent", source=source_id, to=user_email)


# ---------------------------------------------------------------------------
# Polling IMAP inbox for replies
# ---------------------------------------------------------------------------


async def poll_inbox(imap_config: dict) -> list[RawReply]:
    """Poll the IMAP inbox for new (unread) emails and parse them.

    imapclient is synchronous, so we wrap it in run_in_executor.
    """
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(None, _poll_sync, imap_config)


async def mark_seen(imap_config: dict, uids: list[int]) -> None:
    """Mark processed IMAP message UIDs as \\Seen without clobbering existing flags."""
    if not uids:
        return
    loop = asyncio.get_running_loop()
    await loop.run_in_executor(None, _mark_seen_sync, imap_config, uids)


def _mark_seen_sync(imap_config: dict, uids: list[int]) -> None:
    from imapclient import IMAPClient

    with IMAPClient(imap_config["host"], ssl=True) as client:
        client.login(imap_config["user"], imap_config["pass"])
        client.select_folder("INBOX")
        client.add_flags(uids, [b"\\Seen"])


def _poll_sync(imap_config: dict) -> list[RawReply]:
    """Synchronous IMAP polling using BODY.PEEK[] so non-outreach mail stays unread."""
    from imapclient import IMAPClient

    replies: list[RawReply] = []

    with IMAPClient(imap_config["host"], ssl=True) as client:
        client.login(imap_config["user"], imap_config["pass"])
        client.select_folder("INBOX")
        message_ids = client.search(["UNSEEN"])

        if not message_ids:
            return []

        logger.info("outreach_imap_found", count=len(message_ids))

        # BODY.PEEK[] reads without automatically marking unrelated messages \Seen;
        # callers call `mark_seen()` after `process_reply` matches and handles a reply.
        raw_messages = client.fetch(message_ids, ["BODY.PEEK[]"])

        for uid, data in raw_messages.items():
            try:
                raw_bytes = data.get(b"BODY[]") or data.get(b"RFC822")
                if not raw_bytes:
                    continue
                msg = BytesParser(policy=policy.default).parsebytes(raw_bytes)
                reply = _parse_email(msg)
                if reply:
                    reply.imap_uid = int(uid)
                    replies.append(reply)
            except Exception as e:
                logger.warning("outreach_imap_parse_error", uid=uid, error=str(e))

    return replies


def _decode_part(part) -> str:
    payload = part.get_payload(decode=True)
    if not payload:
        return ""
    charset = part.get_content_charset() or "utf-8"
    try:
        return payload.decode(charset, errors="replace")
    except LookupError:
        return payload.decode("utf-8", errors="replace")


def _parse_email(msg: EmailMessage) -> RawReply | None:
    """Parse an email message into a RawReply (plain text with HTML fallback)."""
    subject = msg.get("subject", "")
    from_addr = msg.get("from", "")

    # Extract source_id from subject: [Outreach:source-id]
    source_id = _extract_source_id(subject)

    # Get plain text body (skip attachments; fall back to HTML-only emails)
    body = ""
    html_body = ""
    if msg.is_multipart():
        for part in msg.walk():
            if part.get_content_disposition() == "attachment":
                continue
            ctype = part.get_content_type()
            if ctype == "text/plain" and not body:
                body = _decode_part(part)
            elif ctype == "text/html" and not html_body:
                html_body = _decode_part(part)
    else:
        ctype = msg.get_content_type()
        if ctype == "text/html":
            html_body = _decode_part(msg)
        else:
            body = _decode_part(msg)

    html_hrefs: list[str] = []
    if html_body:
        from bs4 import BeautifulSoup

        soup = BeautifulSoup(html_body, "lxml")
        html_hrefs = [str(a["href"]).strip() for a in soup.find_all("a", href=True) if a.get("href")]
        if not body:
            body = soup.get_text("\n", strip=True)

    if not body:
        return None

    # Extract URLs from plain text and explicit <a href> targets (ignoring HTML head/xmlns noise)
    urls = _extract_urls(body + ("\n" + "\n".join(html_hrefs) if html_hrefs else ""))

    return RawReply(
        source_id=source_id,
        from_address=from_addr,
        subject=subject,
        body=body,
        urls=urls,
    )


# ---------------------------------------------------------------------------
# Parsing helpers
# ---------------------------------------------------------------------------

# Match [Outreach:some-source-id] with path-safe source IDs only
_SOURCE_ID_RE = re.compile(r"\[Outreach:([^\W_][\w.@-]*)\]")

# Match URLs (http, https, webcal, webcals)
_URL_RE = re.compile(
    r"(?:https?|webcals?)://[^\s<>\"'\)\]\}]+",
    re.IGNORECASE,
)

# Skip URLs that are clearly not event feeds
_SKIP_URL_PATTERNS = {
    "facebook.com", "twitter.com", "instagram.com", "linkedin.com",
    "youtube.com", "tiktok.com", ".png", ".jpg", ".jpeg", ".gif",
    ".svg", "google.com/maps",
}


def _extract_source_id(subject: str) -> str | None:
    """Extract source_id from [Outreach:source-id] in subject."""
    match = _SOURCE_ID_RE.search(subject)
    if not match:
        return None
    source_id = match.group(1)
    if ".." in source_id:
        return None
    return source_id


def _extract_urls(text: str) -> list[str]:
    """Extract interesting URLs from email body."""
    raw_urls = _URL_RE.findall(text)
    urls = []
    for url in raw_urls:
        # Strip trailing punctuation
        url = url.rstrip(".,;:!?")
        # Skip social media, images, etc.
        if any(skip in url.lower() for skip in _SKIP_URL_PATTERNS):
            continue
        if url not in urls:
            urls.append(url)
    return urls

"""Data models for the outreach pipeline."""

from __future__ import annotations

from datetime import datetime
from enum import Enum

from pydantic import BaseModel


class OutreachStatus(str, Enum):
    RESEARCHED = "researched"
    DRAFTED = "drafted"
    SENT_TO_USER = "sent_to_user"
    REPLIED = "replied"
    ONBOARDED = "onboarded"
    DECLINED = "declined"
    STALE = "stale"


class OutreachTarget(BaseModel):
    """An organization to contact for API/iCal access."""
    source_id: str
    org_name: str
    org_url: str
    contact_email: str | None = None
    platform: str | None = None
    country_id: str = "FI"
    extract_method: str = "smart"
    research_notes: str = ""


class EmailDraft(BaseModel):
    """A draft outreach email ready for review."""
    id: int | None = None
    source_id: str
    org_name: str
    contact_email: str | None = None
    subject: str
    body: str
    language: str = "fi"
    status: OutreachStatus = OutreachStatus.DRAFTED


class RawReply(BaseModel):
    """A raw email reply parsed from the IMAP inbox."""
    source_id: str | None = None
    from_address: str
    subject: str
    body: str
    urls: list[str] = []
    received_at: datetime | None = None
    imap_uid: int | None = None


class ReplyResult(BaseModel):
    """Outcome of processing a reply."""
    source_id: str
    matched: bool = False
    api_url: str | None = None
    ical_url: str | None = None
    reply_summary: str = ""
    onboarded: bool = False
    new_config_id: str | None = None

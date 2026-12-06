"""Data models for the outreach pipeline."""

from __future__ import annotations

from datetime import datetime
from enum import Enum
from typing import Optional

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
    contact_email: Optional[str] = None
    platform: Optional[str] = None
    country_id: str = "FI"
    extract_method: str = "smart"
    research_notes: str = ""


class EmailDraft(BaseModel):
    """A draft outreach email ready for review."""
    id: Optional[int] = None
    source_id: str
    org_name: str
    contact_email: Optional[str] = None
    subject: str
    body: str
    language: str = "fi"
    status: OutreachStatus = OutreachStatus.DRAFTED


class RawReply(BaseModel):
    """A raw email reply parsed from the IMAP inbox."""
    source_id: Optional[str] = None
    from_address: str
    subject: str
    body: str
    urls: list[str] = []
    received_at: Optional[datetime] = None


class ReplyResult(BaseModel):
    """Outcome of processing a reply."""
    source_id: str
    api_url: Optional[str] = None
    ical_url: Optional[str] = None
    reply_summary: str = ""
    onboarded: bool = False
    new_config_id: Optional[str] = None

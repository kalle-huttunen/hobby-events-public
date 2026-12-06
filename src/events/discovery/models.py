"""Data models for the source discovery pipeline."""

from __future__ import annotations

from datetime import datetime
from enum import Enum
from typing import Optional

from pydantic import BaseModel, Field


class SeedSource(str, Enum):
    LIPAS = "lipas"
    PRH = "prh"
    BUSINESS_REGISTER = "business_register"
    FEDERATION = "federation"
    SEARCH = "search"
    MANUAL = "manual"


class CandidateStatus(str, Enum):
    NEW = "new"
    HAS_EVENTS = "has_events"
    NO_EVENTS = "no_events"
    # Classification failed EVENTS_CLASSIFY_MAX_ATTEMPTS times (the page could not
    # be fetched, the call failed, the answer could not be read). Says nothing
    # about the site; `events discover reset-failed` puts it back to `new`.
    CLASSIFY_FAILED = "classify_failed"
    CONFIGURED = "configured"
    AUTO_ENABLED = "auto_enabled"
    NEEDS_TUNING = "needs_tuning"
    SKIPPED = "skipped"


class URLCandidate(BaseModel):
    """A website URL discovered from a seed source."""
    url: str
    name: str = ""
    city: str = ""
    category_hint: str = ""  # e.g., "martial_arts", "dance", "sports"
    seed_source: SeedSource
    seed_detail: str = ""  # e.g., federation name, Lipas type code
    status: CandidateStatus = CandidateStatus.NEW
    discovered_at: datetime = Field(default_factory=datetime.now)
    # Classification attempts that ended without a result, and why the last one did.
    classify_attempts: int = 0
    classify_error: str = ""


class ClassificationResult(BaseModel):
    """Result of LLM classifying whether a site has events."""
    has_events: bool = False
    event_url: Optional[str] = None  # The specific URL with events (may differ from homepage)
    page_type: Optional[str] = None  # "calendar", "blog", "list", "ical", "api"
    has_ical: bool = False
    ical_url: Optional[str] = None
    has_api: bool = False
    api_url: Optional[str] = None
    fetch_method: Optional[str] = "http"  # Recommended: "http", "playwright", "ical", "api"
    extract_method: Optional[str] = "llm"  # Recommended: "llm", "ical", "json_map"
    confidence: float = 0.0  # 0-1, how sure the classifier is

    def model_post_init(self, __context):
        if not self.fetch_method:
            self.fetch_method = "http"
        if not self.extract_method:
            self.extract_method = "llm"
    notes: str = ""


class OnboardingResult(BaseModel):
    """Result of attempting to auto-onboard a source."""
    candidate_url: str
    status: CandidateStatus
    config_path: Optional[str] = None  # Path to generated YAML
    events_found: int = 0
    errors: list[str] = []
    duration_seconds: float = 0.0


class DiscoveryStats(BaseModel):
    """Summary stats for a discovery run."""
    seeds_collected: int = 0
    candidates_classified: int = 0
    has_events: int = 0
    no_events: int = 0
    auto_enabled: int = 0
    needs_tuning: int = 0
    skipped: int = 0
    total_cost_usd: float = 0.0
    duration_seconds: float = 0.0

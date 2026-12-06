"""Core data models for the event aggregation pipeline."""

from __future__ import annotations

import hashlib
from datetime import datetime, date
from enum import Enum
from typing import Optional

from pydantic import BaseModel, Field, computed_field, field_validator


class FetchMethod(str, Enum):
    HTTP = "http"
    PLAYWRIGHT = "playwright"
    API = "api"
    ICAL = "ical"


class ExtractMethod(str, Enum):
    LLM = "llm"
    ICAL = "ical"
    JSON_MAP = "json_map"
    JSONLD = "jsonld"
    CSS_TEMPLATE = "css_template"
    SMART = "smart"


class PaginationType(str, Enum):
    NEXT_LINK = "next_link"
    PAGE_PARAM = "page_param"
    SCROLL = "scroll"
    CURSOR = "cursor"


# ---------------------------------------------------------------------------
# Source adapter config (mirrors YAML)
# ---------------------------------------------------------------------------

class FetchConfig(BaseModel):
    method: FetchMethod
    headers: dict[str, str] = {}
    pagination: Optional[PaginationType] = None
    max_pages: int = 10
    wait_selector: Optional[str] = None  # For Playwright: wait for this CSS selector


class ApiConfig(BaseModel):
    """Extra config for API-type sources."""
    base_url: str
    endpoint: str
    params: dict[str, str] = {}
    response_path: str = "data"  # JSONPath-ish dot notation to the events array
    field_map: dict[str, str] = {}  # Maps source field names → our schema fields


class LocationDefaults(BaseModel):
    default_city: Optional[str] = None
    default_lat: Optional[float] = None
    default_lng: Optional[float] = None
    geocode: bool = True
    country: Optional[str] = None  # e.g. "finland", "estonia" — overrides geocoder default


class TemplateConfig(BaseModel):
    """CSS template extraction config — selectors for event containers and fields."""
    container: str  # CSS selector for each event element
    fields: dict[str, str] = {}  # field_name -> CSS selector within container
    date_regex: Optional[str] = None  # Regex to extract dates from text


class ExtractConfig(BaseModel):
    method: ExtractMethod
    hint: str = ""  # Extra instructions for LLM extraction
    schema_version: str = "event_v1"
    css_selector: Optional[str] = None  # Pre-filter HTML to this selector before LLM
    template: Optional[TemplateConfig] = None  # For css_template and smart methods


class SourceConfig(BaseModel):
    """Complete configuration for a single event source."""
    id: str
    name: str
    url: str
    fetch: FetchConfig
    extract: ExtractConfig
    api: Optional[ApiConfig] = None
    location: LocationDefaults = LocationDefaults()
    schedule: str = "0 8 * * *"  # Cron expression
    enabled: bool = True
    tags: list[str] = []  # e.g. ["martial_arts", "fitness"]


# ---------------------------------------------------------------------------
# Normalized event (the canonical output of the pipeline)
# ---------------------------------------------------------------------------

class EventCategory(str, Enum):
    SPORTS = "sports"
    MARTIAL_ARTS = "martial_arts"
    DANCE = "dance"
    MUSIC = "music"
    ART = "art"
    CRAFTS = "crafts"
    OUTDOOR = "outdoor"
    GAMING = "gaming"
    TECH = "tech"
    LANGUAGE = "language"
    COOKING = "cooking"
    WELLNESS = "wellness"
    KIDS = "kids"
    OTHER = "other"


class RawEvent(BaseModel):
    """Event as extracted from a source, before normalization."""
    title: str
    description: Optional[str] = None
    start_date: Optional[str] = None  # Unparsed date string
    end_date: Optional[str] = None
    start_time: Optional[str] = None
    end_time: Optional[str] = None
    location_name: Optional[str] = None
    address: Optional[str] = None
    city: Optional[str] = None
    price: Optional[str] = None
    registration_url: Optional[str] = None
    categories: list[str] = []
    age_group: Optional[str] = None
    organizer: Optional[str] = None
    image_url: Optional[str] = None
    source_url: Optional[str] = None
    raw_data: Optional[dict] = None  # Preserve original data for debugging

    @field_validator("categories", mode="before")
    @classmethod
    def _null_categories_are_empty(cls, value: object) -> object:
        # Extractors (the LLM in particular) send "categories": null for "none".
        return [] if value is None else value


class NormalizedEvent(BaseModel):
    """Fully normalized event ready for database insertion."""
    title: str
    description: Optional[str] = None
    starts_at: datetime
    ends_at: Optional[datetime] = None
    is_all_day: bool = False
    location_name: Optional[str] = None
    address: Optional[str] = None
    city: str
    latitude: Optional[float] = None
    longitude: Optional[float] = None
    price_text: Optional[str] = None
    price_cents: Optional[int] = None  # Lowest price in cents, for filtering
    is_free: bool = False
    registration_url: Optional[str] = None
    categories: list[EventCategory] = []
    age_group: Optional[str] = None
    organizer: Optional[str] = None
    image_url: Optional[str] = None
    source_id: str  # Adapter ID
    source_url: str  # Direct link to event on source site
    source_event_id: Optional[str] = None  # ID from the source if available
    # PostgreSQL text search configuration of the source's country (`fts_config`
    # in config/countries/<country>.yaml); "simple" matches words as written.
    fts_config: str = "simple"

    @computed_field
    @property
    def dedup_key(self) -> str:
        """Composite key for exact-match deduplication (see `dedup_key_for`)."""
        return dedup_key_for(self.title, self.starts_at, self.is_all_day, self.city)


def _hash_key(*parts: str) -> str:
    return hashlib.sha256("|".join(parts).encode()).hexdigest()[:32]


def dedup_key_for(title: str, starts_at: datetime, is_all_day: bool, city: str) -> str:
    """The exact-match dedup key: title, date, start time and city.

    The start time (hours and minutes of `starts_at`, the local wall clock the
    pipeline writes) is in the key because a timetable gives one class several
    times a day: without it the second session of a day was dropped as a copy of
    the first. What still merges is the same title at the same minute on the same
    day in the same city, from any source. An all-day event has no time, so its
    key is title, date and city, the form every key had before 2026-12-02.

    `events recompute-dedup-keys` computes stored keys with this function too.
    """
    if is_all_day:
        return legacy_dedup_key(title, starts_at, city)
    return _hash_key(
        title.lower().strip(), starts_at.date().isoformat(),
        starts_at.strftime("%H:%M"), city.lower().strip(),
    )


def legacy_dedup_key(title: str, starts_at: datetime, city: str) -> str:
    """The dedup key before 2026-12-02: title, date and city, without the time.

    Still the key of an all-day event. For a timed event it is asked only by the
    bridge in `Deduplicator`, for rows stored before the time was in the key.
    Remove that use (and this name, keeping the all-day form in `dedup_key_for`)
    once every deployment has run `events recompute-dedup-keys`.
    """
    return _hash_key(title.lower().strip(), starts_at.date().isoformat(), city.lower().strip())


class PipelineResult(BaseModel):
    """Result of running one adapter through the pipeline."""
    source_id: str
    fetched_at: datetime
    raw_count: int = 0
    normalized_count: int = 0
    new_count: int = 0
    duplicate_count: int = 0
    error_count: int = 0
    errors: list[str] = []
    duration_seconds: float = 0.0

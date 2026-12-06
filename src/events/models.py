"""Core data models for the event aggregation pipeline."""

from __future__ import annotations

import hashlib
import re
from datetime import datetime
from enum import Enum
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

from pydantic import BaseModel, Field, computed_field, field_validator, model_validator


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
    headers: dict[str, str] = Field(default_factory=dict)
    pagination: PaginationType | None = None
    max_pages: int = 10
    wait_selector: str | None = None  # For Playwright: wait for this CSS selector


class ApiConfig(BaseModel):
    """Extra config for API-type sources."""
    base_url: str
    endpoint: str
    params: dict[str, str] = Field(default_factory=dict)
    response_path: str = "data"  # JSONPath-ish dot notation to the events array
    field_map: dict[str, str] = Field(default_factory=dict)  # Maps source field names → our schema fields
    price_in_cents: bool = False  # Set True when numeric API prices are in cents rather than euros


class LocationDefaults(BaseModel):
    default_city: str | None = None
    default_lat: float | None = None
    default_lng: float | None = None
    geocode: bool = True
    country: str | None = None  # e.g. "finland", "estonia" — overrides geocoder default


class TemplateConfig(BaseModel):
    """CSS template extraction config — selectors for event containers and fields."""
    container: str  # CSS selector for each event element
    fields: dict[str, str] = Field(default_factory=dict)  # field_name -> CSS selector within container
    date_regex: str | None = None  # Regex to extract dates from text


class ExtractConfig(BaseModel):
    method: ExtractMethod
    hint: str = ""  # Extra instructions for LLM extraction
    schema_version: str = "event_v1"
    css_selector: str | None = None  # Pre-filter HTML to this selector before LLM
    template: TemplateConfig | None = None  # For css_template and smart methods


_SAFE_ID_RE = re.compile(r"^[^\W_][\w.@-]*$")
_ALLOWED_SOURCE_SCHEMES = frozenset({"http", "https", "webcal", "webcals"})


class SourceConfig(BaseModel):
    """Complete configuration for a single event source."""
    id: str
    name: str
    url: str
    fetch: FetchConfig
    extract: ExtractConfig
    api: ApiConfig | None = None
    location: LocationDefaults = Field(default_factory=LocationDefaults)
    schedule: str = "0 8 * * *"  # Cron expression
    enabled: bool = True
    tags: list[str] = Field(default_factory=list)  # e.g. ["martial_arts", "fitness"]

    @field_validator("id")
    @classmethod
    def _validate_id(cls, value: str) -> str:
        if not _SAFE_ID_RE.fullmatch(value) or ".." in value:
            raise ValueError(
                f"Invalid source id {value!r}: must start with an alphanumeric character "
                "and contain only word characters, '.', '@', or '-' without '..'"
            )
        return value

    @field_validator("url")
    @classmethod
    def _validate_url(cls, value: str) -> str:
        parsed = urlparse(value)
        if parsed.scheme.lower() not in _ALLOWED_SOURCE_SCHEMES or not parsed.netloc:
            raise ValueError(f"Invalid source URL {value!r}: must use http(s) or webcal(s) with a host")
        return value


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
    description: str | None = None
    start_date: str | None = None  # Unparsed date string
    end_date: str | None = None
    start_time: str | None = None
    end_time: str | None = None
    location_name: str | None = None
    address: str | None = None
    city: str | None = None
    price: str | None = None
    registration_url: str | None = None
    categories: list[str] = Field(default_factory=list)
    age_group: str | None = None
    organizer: str | None = None
    image_url: str | None = None
    source_url: str | None = None
    raw_data: dict | None = None  # Preserve original data for debugging

    @field_validator("price", mode="before")
    @classmethod
    def _coerce_price_to_str(cls, value: object) -> object:
        if value is None or isinstance(value, str):
            return value
        if isinstance(value, bool):
            return None
        if isinstance(value, (int, float)):
            return str(value)
        return str(value)

    @field_validator("categories", mode="before")
    @classmethod
    def _null_categories_are_empty(cls, value: object) -> object:
        # Extractors (the LLM in particular) send "categories": null or a single string.
        if value is None:
            return []
        if isinstance(value, str):
            return [value] if value.strip() else []
        return value


class NormalizedEvent(BaseModel):
    """Fully normalized event ready for database insertion."""
    title: str
    description: str | None = None
    starts_at: datetime
    ends_at: datetime | None = None
    is_all_day: bool = False
    location_name: str | None = None
    address: str | None = None
    city: str
    latitude: float | None = None
    longitude: float | None = None
    price_text: str | None = None
    price_cents: int | None = None  # Lowest price in cents, for filtering
    is_free: bool = False
    registration_url: str | None = None
    categories: list[EventCategory] = Field(default_factory=list)
    age_group: str | None = None
    organizer: str | None = None
    image_url: str | None = None
    source_id: str  # Adapter ID
    source_url: str  # Direct link to event on source site
    source_event_id: str | None = None  # ID from the source if available
    # PostgreSQL text search configuration of the source's country (`fts_config`
    # in config/countries/<country>.yaml); "simple" matches words as written.
    fts_config: str = "simple"
    # IANA time zone of the source's country; used by EventDatabase when converting
    # naive local wall-clock starts_at/ends_at into TIMESTAMPTZ instants.
    timezone: str | None = None

    @model_validator(mode="after")
    def _normalize_wall_clock(self) -> NormalizedEvent:
        """Keep `starts_at` and `ends_at` as naive local wall-clock when `timezone` is known."""
        if self.timezone:
            tz = ZoneInfo(self.timezone)
            if self.starts_at.tzinfo is not None:
                self.starts_at = self.starts_at.astimezone(tz).replace(tzinfo=None)
            if self.ends_at is not None and self.ends_at.tzinfo is not None:
                self.ends_at = self.ends_at.astimezone(tz).replace(tzinfo=None)
        return self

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
    skipped_count: int = 0
    error_count: int = 0
    errors: list[str] = Field(default_factory=list)
    duration_seconds: float = 0.0

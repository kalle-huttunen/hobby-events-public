"""Country configuration — loads locale-specific settings from YAML."""

from __future__ import annotations

import re
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import structlog
import yaml
from pydantic import BaseModel, field_validator

from events.config import COUNTRY_DIR

logger = structlog.get_logger()

_SAFE_COUNTRY_ID_RE = re.compile(r"^[a-zA-Z0-9_-]+$")

# The text search configurations every PostgreSQL 16 database has
# (`select cfgname from pg_ts_config` on a fresh postgis/postgis:16-3.4).
# fts_config must be one of them: the value is cast to regconfig in every
# search and every insert, and an unknown name fails both. A custom
# configuration created in the database would have to be added here.
PG16_TEXT_SEARCH_CONFIGS = frozenset({
    "arabic", "armenian", "basque", "catalan", "danish", "dutch", "english",
    "finnish", "french", "german", "greek", "hindi", "hungarian", "indonesian",
    "irish", "italian", "lithuanian", "nepali", "norwegian", "portuguese",
    "romanian", "russian", "serbian", "simple", "spanish", "swedish", "tamil",
    "turkish", "yiddish",
})


class CountryConfig(BaseModel):
    """Country-specific configuration for the pipeline."""
    id: str
    name: str
    languages: list[str] = ["en"]
    timezone: str = "UTC"
    currency: str = "EUR"
    country_codes: list[str] = []

    # Discovery
    discovery: DiscoveryConfig = None

    # Date parsing
    months: dict[str, int] = {}

    # City normalization
    city_variants: dict[str, list[str]] = {}

    # Category keywords
    category_keywords: dict[str, list[str]] = {}

    # LLM context
    llm: LlmConfig = None

    # PostgreSQL text search configuration for the country's events (`select
    # cfgname from pg_ts_config`). "simple" (no stemming, no stop words) when
    # Postgres has none for the language.
    fts_config: str = "simple"

    @field_validator("timezone")
    @classmethod
    def _valid_timezone(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError, KeyError) as e:
            raise ValueError(f"timezone {value!r} is not a valid IANA time zone name") from e
        return value

    @field_validator("fts_config")
    @classmethod
    def _known_fts_config(cls, value: str) -> str:
        if value not in PG16_TEXT_SEARCH_CONFIGS:
            raise ValueError(
                f"fts_config {value!r} is not a PostgreSQL 16 text search configuration "
                f"(one of: {', '.join(sorted(PG16_TEXT_SEARCH_CONFIGS))})"
            )
        return value

    def model_post_init(self, __context):
        if self.discovery is None:
            self.discovery = DiscoveryConfig()
        if self.llm is None:
            self.llm = LlmConfig()


class DiscoveryConfig(BaseModel):
    date_patterns: list[str] = [
        r'\d{1,2}\.\d{1,2}\.(?:202[5-9])?',
        r'202[5-9]-\d{2}-\d{2}',
    ]
    event_paths: list[str] = ["/events", "/tapahtumat", "/calendar"]
    municipality_domains: list[str] = ["{name}.fi"]
    municipalities: list[str] = []  # Municipality names for scanning
    business_register_api: str | None = None  # Country-specific register API URL
    search_api_url: str | None = None  # Web search API for seed discovery
    search_api_key_env: str | None = None  # Env var name for search API key
    hobby_search_terms: dict[str, list[str]] = {}  # Country-specific search terms
    curated_urls: list[str] = []  # Known event/hobby platform URLs to always include


class LlmConfig(BaseModel):
    site_description: str = ""
    geocode_suffix: str = ""


# ---------------------------------------------------------------------------
# Loader
# ---------------------------------------------------------------------------

_cache: dict[str, CountryConfig] = {}
# Country files all_fts_configs found broken, so each is logged once per process.
_reported_broken: set[str] = set()
_fts_configs_cache: tuple[tuple, list[str]] | None = None


def load_country(country_id: str = "finland") -> CountryConfig:
    """Load a country config from YAML. Cached after first load."""
    if not _SAFE_COUNTRY_ID_RE.fullmatch(country_id):
        raise ValueError(f"Invalid country_id {country_id!r}")
    if country_id in _cache:
        return _cache[country_id]

    path = COUNTRY_DIR / f"{country_id}.yaml"
    if not path.exists():
        raise FileNotFoundError(f"Country config not found: {path}")

    data = yaml.safe_load(path.read_text())
    if not isinstance(data, dict):
        raise ValueError(f"Country config {path} must be a YAML mapping")
    config = CountryConfig(**data)
    _cache[country_id] = config
    return config


def resolve_country_id(country_or_code: str | None) -> str | None:
    """Resolve a country name or ISO code (e.g. 'FI' -> 'finland') from COUNTRY_DIR."""
    if not country_or_code:
        return None
    needle = country_or_code.strip().lower()
    if _SAFE_COUNTRY_ID_RE.fullmatch(needle) and (COUNTRY_DIR / f"{needle}.yaml").exists():
        return needle
    if COUNTRY_DIR.exists():
        for path in sorted(COUNTRY_DIR.glob("*.yaml")):
            try:
                cfg = load_country(path.stem)
            except (OSError, TypeError, ValueError, yaml.YAMLError):
                continue
            if needle == cfg.id.lower() or needle in [c.lower() for c in cfg.country_codes]:
                return path.stem
    return None


def fts_config(country_id: str | None) -> str:
    """Text search configuration for a source's `location.country`.

    A source without a country is normalized as the default country, so it is
    searched as one too. A country without a config file gets "simple".
    """
    try:
        country = load_country(country_id) if country_id else get_default_country()
    except FileNotFoundError:
        return "simple"
    return country.fts_config


def country_timezone(country_id: str | None) -> ZoneInfo:
    """The time zone of a source's `location.country` (`timezone` in its country
    config). A source without a country is the default country's. A country
    without a config file raises FileNotFoundError."""
    country = load_country(country_id) if country_id else get_default_country()
    return ZoneInfo(country.timezone)


def all_fts_configs() -> list[str]:
    """Every configuration an event can be stored with: each country's, and "simple".

    A country file that cannot be loaded (bad YAML, a value the model refuses)
    is left out and logged once, so search keeps working for the other
    countries. Its own sources fail at normalization, and `events validate`
    refuses the file.
    """
    global _fts_configs_cache
    files = sorted(COUNTRY_DIR.glob("*.yaml")) if COUNTRY_DIR.exists() else []
    cache_key = (
        str(COUNTRY_DIR),
        tuple((p.stem, p.stat().st_mtime_ns) for p in files),
    )
    if _fts_configs_cache is not None and _fts_configs_cache[0] == cache_key:
        return list(_fts_configs_cache[1])

    configs = {"simple"}
    for p in files:
        stem = p.stem
        try:
            configs.add(load_country(stem).fts_config)
        except (OSError, TypeError, ValueError, yaml.YAMLError) as e:  # ValidationError is a ValueError
            if stem not in _reported_broken:
                _reported_broken.add(stem)
                logger.error("country_config_error", path=str(p), error=str(e)[:300])
    result = sorted(configs)
    _fts_configs_cache = (cache_key, result)
    return list(result)


def get_default_country() -> CountryConfig:
    """Load the default country (finland). Returns a minimal fallback if file missing."""
    try:
        return load_country("finland")
    except FileNotFoundError:
        return CountryConfig(
            id="finland",
            name="Finland",
            country_codes=["fi"],
            timezone="Europe/Helsinki",
            fts_config="finnish",
        )

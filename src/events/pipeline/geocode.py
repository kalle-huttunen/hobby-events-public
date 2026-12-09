"""Geocoder: resolve addresses to coordinates with caching."""

from __future__ import annotations

import structlog
from geopy.adapters import AioHTTPAdapter
from geopy.geocoders import Nominatim

from events.config import user_agent
from events.country import load_country
from events.models import NormalizedEvent, SourceConfig

logger = structlog.get_logger()


class Geocoder:
    """
    Geocode addresses using Nominatim (OpenStreetMap).

    Uses an in-memory cache (optionally pre-loaded from DB) to avoid
    re-geocoding the same address. New results are saved back to DB.
    Rate-limited to 1 request/second to respect Nominatim policy.

    Country-aware: each source config can specify ``location.country``
    to read ``country_codes`` and ``name`` / ``llm.geocode_suffix`` from
    ``config/countries/<country>.yaml``.
    """

    def __init__(self, db=None, country_codes: list[str] | None = None, geocode_suffix: str = "Finland"):
        self._cache: dict[str, tuple[float, float] | None] = {}
        self._db = db
        self._new_entries: list[tuple[str, float | None, float | None]] = []
        self._last_request: float = 0
        self._default_country_codes = country_codes or ["fi"]
        self._default_geocode_suffix = geocode_suffix
        self._geolocator: Nominatim | None = None
        self._geolocator_ua: str | None = None

    def _resolve_country(self, country_id: str | None) -> tuple[list[str], str]:
        """Resolve Nominatim country_codes and address suffix from country YAML config."""
        if not country_id:
            return self._default_country_codes, self._default_geocode_suffix
        try:
            country = load_country(country_id)
        except FileNotFoundError:
            return self._default_country_codes, self._default_geocode_suffix
        codes = country.country_codes or self._default_country_codes
        suffix = country.llm.geocode_suffix or country.name or self._default_geocode_suffix
        return codes, suffix

    async def load_cache(self):
        """Pre-load cache from database."""
        if self._db:
            self._cache = await self._db.get_geocode_cache()
            logger.info("geocode_cache_loaded", entries=len(self._cache))

    async def flush_cache(self):
        """Save new geocode entries to database."""
        if self._db and self._new_entries:
            for key, lat, lng in self._new_entries:
                await self._db.save_geocode(key, lat, lng)
            logger.info("geocode_cache_flushed", new_entries=len(self._new_entries))
            self._new_entries.clear()

    async def geocode_event(
        self,
        event: NormalizedEvent,
        config: SourceConfig,
    ) -> NormalizedEvent:
        """Add lat/lng to an event if missing."""
        if event.latitude and event.longitude:
            return event

        # Use source defaults if available
        if config.location.default_lat and config.location.default_lng:
            if not event.address:
                event.latitude = config.location.default_lat
                event.longitude = config.location.default_lng
                return event

        if not config.location.geocode:
            return event

        # Resolve country-specific geocoding parameters from config/countries/<country>.yaml
        country_codes, geocode_suffix = self._resolve_country(config.location.country)

        # Build search string
        search_parts = []
        if event.address:
            search_parts.append(event.address)
        elif event.location_name:
            search_parts.append(event.location_name)
        search_parts.append(event.city)
        search_parts.append(geocode_suffix)
        search_str = ", ".join(search_parts)

        # Check cache
        if search_str in self._cache:
            coords = self._cache[search_str]
            if coords:
                event.latitude, event.longitude = coords
            return event

        # Rate limit: 1 request per second (Nominatim policy)
        import asyncio
        import time
        elapsed = time.monotonic() - self._last_request
        if elapsed < 1.1:
            await asyncio.sleep(1.1 - elapsed)
        self._last_request = time.monotonic()

        # Reuse geolocator across calls, rebuilding if EVENTS_CONTACT changed user_agent()
        current_ua = user_agent()
        if self._geolocator is None or self._geolocator_ua != current_ua:
            self._geolocator = Nominatim(
                user_agent=current_ua,
                adapter_factory=AioHTTPAdapter,
                timeout=10,
            )
            self._geolocator_ua = current_ua

        # Geocode with retry
        for attempt in range(3):
            try:
                location = await self._geolocator.geocode(
                    search_str,
                    exactly_one=True,
                    country_codes=country_codes,
                    language=country_codes[0] if country_codes else "en",
                )
                if location:
                    self._cache[search_str] = (location.latitude, location.longitude)
                    self._new_entries.append((search_str, location.latitude, location.longitude))
                    event.latitude = location.latitude
                    event.longitude = location.longitude
                    logger.debug("geocoded", address=search_str, lat=location.latitude)
                else:
                    self._cache[search_str] = None
                    self._new_entries.append((search_str, None, None))
                    logger.debug("geocode_miss", address=search_str)
                break  # Success — exit retry loop

            except Exception as e:
                if attempt < 2 and "timeout" in str(e).lower():
                    await asyncio.sleep(2 ** attempt)
                    continue
                logger.warning("geocode_error", address=search_str, error=str(e))
                self._cache[search_str] = None
                break

        return event

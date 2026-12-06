"""Geocoder — resolve addresses to coordinates with caching."""

from __future__ import annotations

import asyncio
import time
from typing import ClassVar

import structlog
import yaml
from geopy.adapters import AioHTTPAdapter
from geopy.exc import GeocoderTimedOut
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
    to resolve Nominatim parameters from ``config/countries/<country>.yaml``.
    """

    # Fallback map used only if a country YAML cannot be loaded
    COUNTRY_MAP: ClassVar[dict[str, tuple[list[str], str]]] = {
        "finland": (["fi"], "Finland"),
        "estonia": (["ee"], "Estonia"),
    }

    def __init__(self, db=None, country_codes: list[str] | None = None, geocode_suffix: str = "Finland"):
        self._cache: dict[str, tuple[float, float] | None] = {}
        self._db = db
        self._new_entries: list[tuple[str, float | None, float | None]] = []
        self._last_request: float = 0.0
        self._default_country_codes = country_codes or ["fi"]
        self._default_geocode_suffix = geocode_suffix
        self._geolocator: Nominatim | None = None
        self._geolocator_loop: asyncio.AbstractEventLoop | None = None
        self._lock: asyncio.Lock | None = None
        self._lock_loop: asyncio.AbstractEventLoop | None = None

    def _get_lock(self) -> asyncio.Lock:
        loop = asyncio.get_running_loop()
        if self._lock is None or self._lock_loop is not loop:
            self._lock = asyncio.Lock()
            self._lock_loop = loop
        return self._lock

    async def close(self) -> None:
        """Close the underlying Nominatim async HTTP adapter."""
        if self._geolocator is not None:
            adapter = getattr(self._geolocator, "adapter", None)
            if adapter is not None and hasattr(adapter, "__aexit__"):
                try:
                    await adapter.__aexit__(None, None, None)
                except Exception as e:
                    logger.debug("geocode_close_error", error=str(e))
            self._geolocator = None
            self._geolocator_loop = None

    def _country_params(self, country_id: str | None) -> tuple[list[str], str]:
        if not country_id:
            return self._default_country_codes, self._default_geocode_suffix
        try:
            cfg = load_country(country_id)
            codes = cfg.country_codes or self._default_country_codes
            suffix = (cfg.llm.geocode_suffix if cfg.llm else "") or cfg.name or self._default_geocode_suffix
            return codes, suffix
        except (OSError, TypeError, ValueError, yaml.YAMLError):
            if country_id in self.COUNTRY_MAP:
                return self.COUNTRY_MAP[country_id]
            return self._default_country_codes, self._default_geocode_suffix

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
        if event.latitude is not None and event.longitude is not None:
            return event

        has_defaults = (
            config.location.default_lat is not None
            and config.location.default_lng is not None
        )
        addr = (event.address or "").strip()
        loc_name = (event.location_name or "").strip()
        city_clean = (event.city or "").strip()

        # Use source defaults directly when no finer address or venue is available
        if has_defaults and not addr and not loc_name:
            event.latitude = config.location.default_lat
            event.longitude = config.location.default_lng
            return event

        if not config.location.geocode:
            if has_defaults:
                event.latitude = config.location.default_lat
                event.longitude = config.location.default_lng
            return event

        # Do not poison geocode_cache with "Tuntematon" when there is no address or venue
        if not addr and not loc_name and (not city_clean or city_clean.lower() == "tuntematon"):
            if has_defaults:
                event.latitude = config.location.default_lat
                event.longitude = config.location.default_lng
            return event

        country_codes, geocode_suffix = self._country_params(config.location.country)

        # Build search string
        search_parts = []
        if addr:
            search_parts.append(addr)
        elif loc_name:
            search_parts.append(loc_name)
        if city_clean and city_clean.lower() != "tuntematon":
            search_parts.append(city_clean)
        search_parts.append(geocode_suffix)
        search_str = ", ".join(search_parts)

        # Check cache
        if search_str in self._cache:
            coords = self._cache[search_str]
            if coords:
                event.latitude, event.longitude = coords
            elif has_defaults:
                event.latitude = config.location.default_lat
                event.longitude = config.location.default_lng
            return event

        # Serialize Nominatim requests and enforce 1 req/sec policy
        async with self._get_lock():
            if search_str in self._cache:
                coords = self._cache[search_str]
                if coords:
                    event.latitude, event.longitude = coords
                elif has_defaults:
                    event.latitude = config.location.default_lat
                    event.longitude = config.location.default_lng
                return event

            elapsed = time.monotonic() - self._last_request
            if elapsed < 1.1:
                await asyncio.sleep(1.1 - elapsed)
            self._last_request = time.monotonic()

            loop = asyncio.get_running_loop()
            if self._geolocator is None or self._geolocator_loop is not loop:
                if self._geolocator is not None:
                    await self.close()
                self._geolocator = Nominatim(
                    user_agent=user_agent(),
                    adapter_factory=AioHTTPAdapter,
                    timeout=10,
                )
                self._geolocator_loop = loop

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
                        if has_defaults:
                            event.latitude = config.location.default_lat
                            event.longitude = config.location.default_lng
                        logger.debug("geocode_miss", address=search_str)
                    break  # Success — exit retry loop

                except Exception as e:
                    is_timeout = isinstance(e, (TimeoutError, GeocoderTimedOut)) or "timeout" in str(e).lower()
                    if attempt < 2 and is_timeout:
                        await asyncio.sleep(2 ** attempt)
                        continue
                    logger.warning("geocode_error", address=search_str, error=str(e))
                    # Do not persist transient failures to geocode_cache
                    if has_defaults:
                        event.latitude = config.location.default_lat
                        event.longitude = config.location.default_lng
                    break

        return event

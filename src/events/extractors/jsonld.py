"""JSON-LD extractor — extract events from Schema.org Event markup in HTML."""

from __future__ import annotations

import json
import re

import structlog
from bs4 import BeautifulSoup

from events.models import RawEvent, SourceConfig
from events.fetchers.base import FetchResult

logger = structlog.get_logger()


class JsonLdExtractor:
    """Extract events from <script type="application/ld+json"> blocks containing Schema.org Event data.

    Completely free — no LLM calls. Many WordPress sites and modern CMSes embed
    structured event data as JSON-LD that can be parsed deterministically.
    """

    async def extract(
        self,
        fetch_result: FetchResult,
        config: SourceConfig,
    ) -> list[RawEvent]:
        if not fetch_result.ok:
            return []

        soup = BeautifulSoup(fetch_result.content, "lxml")
        scripts = soup.find_all("script", {"type": "application/ld+json"})

        if not scripts:
            return []

        event_objects: list[dict] = []
        for script in scripts:
            try:
                data = json.loads(script.string or "")
                event_objects.extend(self._find_events(data))
            except (json.JSONDecodeError, TypeError):
                continue

        if not event_objects:
            return []

        events = []
        for obj in event_objects:
            try:
                event = self._map_to_raw_event(obj, config)
                if event:
                    events.append(event)
            except Exception as e:
                logger.debug("jsonld_event_error", error=str(e), source=config.id)

        logger.info("jsonld_extract_ok", source=config.id, events=len(events))
        return events

    def _find_events(self, data: dict | list) -> list[dict]:
        """Recursively find all Schema.org Event objects in JSON-LD data."""
        results = []

        if isinstance(data, list):
            for item in data:
                results.extend(self._find_events(item))
            return results

        if not isinstance(data, dict):
            return results

        # Check @graph (common wrapper in WordPress/Yoast)
        if "@graph" in data:
            results.extend(self._find_events(data["@graph"]))

        # Check if this object is an Event
        obj_type = data.get("@type", "")
        if isinstance(obj_type, list):
            obj_type = " ".join(obj_type)
        if "Event" in obj_type:
            results.append(data)

        return results

    def _map_to_raw_event(self, obj: dict, config: SourceConfig) -> RawEvent | None:
        """Map a Schema.org Event object to a RawEvent."""
        title = obj.get("name", "").strip()
        if not title:
            return None

        start_date, start_time = self._split_datetime(obj.get("startDate"))
        end_date, end_time = self._split_datetime(obj.get("endDate"))

        location = obj.get("location", {})
        if isinstance(location, list):
            location = location[0] if location else {}
        if isinstance(location, str):
            location = {"name": location}

        location_name = location.get("name", "")
        address_obj = location.get("address", {})
        if isinstance(address_obj, str):
            address = address_obj
            city = ""
        else:
            address = address_obj.get("streetAddress", "")
            city = address_obj.get("addressLocality", "")

        # Price from offers
        price = ""
        offers = obj.get("offers", {})
        if isinstance(offers, list):
            offers = offers[0] if offers else {}
        if isinstance(offers, dict):
            p = offers.get("price", "")
            currency = offers.get("priceCurrency", "")
            if p:
                price = f"{p}{currency}" if currency else str(p)

        # Image
        image = obj.get("image", "")
        if isinstance(image, list):
            image = image[0] if image else ""
        if isinstance(image, dict):
            image = image.get("url", "")

        # Description
        description = obj.get("description", "")
        if description:
            description = re.sub(r"<[^>]+>", "", description).strip()

        return RawEvent(
            title=title,
            description=description or None,
            start_date=start_date,
            start_time=start_time,
            end_date=end_date,
            end_time=end_time,
            location_name=location_name or None,
            address=address or None,
            city=city or config.location.default_city,
            price=price or None,
            image_url=image or None,
            source_url=obj.get("url", config.url),
            organizer=self._get_organizer(obj),
            raw_data={"_extract_method": "jsonld"},
        )

    def _get_organizer(self, obj: dict) -> str | None:
        org = obj.get("organizer", {})
        if isinstance(org, list):
            org = org[0] if org else {}
        if isinstance(org, str):
            return org
        if isinstance(org, dict):
            return org.get("name", "") or None
        return None

    @staticmethod
    def _split_datetime(dt_str: str | None) -> tuple[str | None, str | None]:
        """Split an ISO datetime string into (date, time) components.

        A time that carries a zone ("...T18:00:00Z", "...T18:00:00+02:00") keeps
        the whole string as the date, so normalization reads the zone and writes
        the wall clock of the source's country; the time is its HH:MM, which
        marks the event as timed. A floating time is split as written.
        """
        if not dt_str:
            return None, None
        dt_str = str(dt_str).strip()
        if "T" in dt_str:
            date_part, time_part = dt_str.split("T", 1)
            time_clean = re.sub(r"[Z+\-].*$", "", time_part, flags=re.IGNORECASE)
            if time_clean != time_part:
                return dt_str, time_clean[:5]
            return date_part, time_clean[:5]  # HH:MM
        return dt_str[:10], None

"""JSON-LD extractor — extract events from Schema.org Event markup in HTML."""

from __future__ import annotations

import html as html_lib
import json
import re
from urllib.parse import urljoin

import structlog
from bs4 import BeautifulSoup

from events.fetchers.base import FetchResult
from events.models import RawEvent, SourceConfig

logger = structlog.get_logger()

_NON_EVENT_TYPES = frozenset({"EventVenue", "EventReservation", "EventSeries"})
_ISO_DT_RE = re.compile(
    r"^(\d{4}-\d{2}-\d{2})[T ](\d{1,2}:\d{2})(?::\d{2}(?:\.\d+)?)?([Zz]|[+-]\d{2}:?\d{2})?$"
)


def _is_event_type(obj_type: object) -> bool:
    if isinstance(obj_type, str):
        types = [obj_type]
    elif isinstance(obj_type, list):
        types = [t for t in obj_type if isinstance(t, str)]
    else:
        return False
    for raw_t in types:
        name = raw_t.rsplit("/", 1)[-1].rsplit(":", 1)[-1]
        if name in _NON_EVENT_TYPES:
            continue
        if name == "Event" or name.endswith("Event"):
            return True
    return False


def _safe_http_url(value: object, base_url: str) -> str | None:
    if not isinstance(value, str) or not value.strip():
        return None
    resolved = urljoin(base_url, value.strip())
    return resolved if resolved.startswith(("http://", "https://")) else None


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
        scripts = soup.find_all("script", {"type": re.compile(r"application/ld\+json", re.I)})

        if not scripts:
            return []

        event_objects: list[dict] = []
        for script in scripts:
            raw_json = script.get_text() or ""
            if not raw_json.strip():
                continue
            try:
                data = json.loads(raw_json)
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

    def _find_events(self, data: object) -> list[dict]:
        """Recursively find all Schema.org Event objects in JSON-LD data."""
        results: list[dict] = []

        if isinstance(data, list):
            for item in data:
                results.extend(self._find_events(item))
            return results

        if not isinstance(data, dict):
            return results

        if _is_event_type(data.get("@type")):
            results.append(data)
            # Still inspect subEvent if present on an event container
            if "subEvent" in data:
                results.extend(self._find_events(data["subEvent"]))
            return results

        for key, value in data.items():
            if key in ("@graph", "itemListElement", "item", "mainEntity", "subEvent", "event", "events", "hasPart"):
                results.extend(self._find_events(value))

        return results

    def _map_to_raw_event(self, obj: dict, config: SourceConfig) -> RawEvent | None:
        """Map a Schema.org Event object to a RawEvent."""
        raw_name = obj.get("name")
        if isinstance(raw_name, list):
            raw_name = raw_name[0] if raw_name else ""
        title = str(raw_name or "").strip()
        if not title:
            return None

        start_date, start_time = self._split_datetime(obj.get("startDate"))
        end_date, end_time = self._split_datetime(obj.get("endDate"))

        location = obj.get("location")
        if isinstance(location, list):
            location = location[0] if location else {}
        if isinstance(location, str):
            location = {"name": location}
        if not isinstance(location, dict):
            location = {}

        location_name = str(location.get("name") or "").strip()
        address_obj = location.get("address")
        if isinstance(address_obj, list):
            address_obj = address_obj[0] if address_obj else {}
        if isinstance(address_obj, str):
            address = address_obj.strip()
            city = ""
        elif isinstance(address_obj, dict):
            address = str(address_obj.get("streetAddress") or "").strip()
            city = str(address_obj.get("addressLocality") or "").strip()
        else:
            address = ""
            city = ""

        # Price from offers (supports Offer, Offer[], AggregateOffer.lowPrice, priceSpecification)
        price = ""
        offers = obj.get("offers")
        offer_list = offers if isinstance(offers, list) else ([offers] if isinstance(offers, dict) else [])
        for offer in offer_list:
            if not isinstance(offer, dict):
                continue
            p = offer.get("price")
            if p is None or p == "":
                p = offer.get("lowPrice")
            if (p is None or p == "") and isinstance(offer.get("priceSpecification"), dict):
                p = offer["priceSpecification"].get("price")
            currency = str(offer.get("priceCurrency") or "").strip()
            if p is not None and p != "" and not isinstance(p, bool):
                price = f"{p}{currency}" if currency else str(p)
                break

        # Image
        image = obj.get("image")
        if isinstance(image, list):
            image = image[0] if image else ""
        if isinstance(image, dict):
            image = image.get("url", "")
        image_url = _safe_http_url(image, config.url)

        # Description (strip HTML tags with spacing and unescape entities)
        raw_desc = obj.get("description")
        if isinstance(raw_desc, list):
            raw_desc = " ".join(str(x) for x in raw_desc if x)
        description = str(raw_desc or "")
        if description:
            if "<" in description and ">" in description:
                description = BeautifulSoup(description, "lxml").get_text(" ", strip=True)
            description = html_lib.unescape(description).strip()

        source_url = _safe_http_url(obj.get("url"), config.url) or config.url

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
            image_url=image_url,
            source_url=source_url,
            organizer=self._get_organizer(obj),
            raw_data={"_extract_method": "jsonld"},
        )

    def _get_organizer(self, obj: dict) -> str | None:
        org = obj.get("organizer")
        if isinstance(org, list):
            org = org[0] if org else {}
        if isinstance(org, str):
            return org.strip() or None
        if isinstance(org, dict):
            return str(org.get("name") or "").strip() or None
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
        m = _ISO_DT_RE.match(dt_str)
        if m:
            date_part, hhmm, zone = m.group(1), m.group(2), m.group(3)
            if len(hhmm.split(":")[0]) == 1:
                hhmm = "0" + hhmm
            if zone:
                return dt_str, hhmm
            return date_part, hhmm
        return dt_str, None

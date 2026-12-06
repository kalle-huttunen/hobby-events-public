"""JSON map extractor — transform API responses using field mappings."""

from __future__ import annotations

import json
from urllib.parse import urljoin

import structlog

from events.extractors.jsonld import JsonLdExtractor
from events.fetchers.base import FetchResult
from events.models import RawEvent, SourceConfig

logger = structlog.get_logger()

# Default field mappings for common API formats.
# The key is our schema field, value is the source field (dot notation).
LINKEDEVENTS_MAP = {
    "title": "name.fi|name.en",
    "description": "description.fi|description.en",
    "start_date": "start_time",
    "end_date": "end_time",
    "location_name": "location.name.fi|location.name.en",
    "address": "location.street_address.fi",
    "city": "location.address_locality.fi",
    "image_url": "images.0.url",
    "registration_url": "info_url.fi|info_url.en",
    "source_url": "@id",
}


class JsonMapExtractor:
    """
    Map JSON API responses to RawEvent using field mappings.

    Supports:
    - Dot notation: "location.name.fi"
    - Array index: "images.0.url"
    - Fallback chains: "name.fi|name.en" (try fi first, fall back to en)
    """

    async def extract(
        self,
        fetch_result: FetchResult,
        config: SourceConfig,
    ) -> list[RawEvent]:
        if not fetch_result.ok:
            return []

        try:
            items = json.loads(fetch_result.content)
        except json.JSONDecodeError as e:
            logger.error("json_parse_error", source=config.id, error=str(e))
            return []

        if not isinstance(items, list):
            items = [items]

        # Use source-specific field map, or fall back to LinkedEvents (most common in FI)
        field_map = (config.api and config.api.field_map) or LINKEDEVENTS_MAP

        events = []
        for item in items:
            try:
                mapped = {}
                for our_field, source_path in field_map.items():
                    value = self._resolve(item, source_path)
                    if value is not None:
                        mapped[our_field] = value

                # Parse datetime strings into date/time components (keep explicit start_time/end_time)
                if mapped.get("start_date"):
                    date_part, time_part = self._split_datetime(mapped["start_date"])
                    mapped["start_date"] = date_part
                    if time_part:
                        mapped.setdefault("start_time", time_part)
                if mapped.get("end_date"):
                    date_part, time_part = self._split_datetime(mapped["end_date"])
                    mapped["end_date"] = date_part
                    if time_part:
                        mapped.setdefault("end_time", time_part)

                # Handle categories: if it's a list of objects with @id, extract IDs
                if "categories" in mapped and isinstance(mapped["categories"], list):
                    cats = []
                    for cat in mapped["categories"]:
                        if isinstance(cat, dict):
                            # LinkedEvents keyword objects have @id like "https://.../yso:p916/"
                            kid = cat.get("@id", "")
                            cats.append(kid.rstrip("/").split("/")[-1] if "/" in kid else str(cat))
                        elif isinstance(cat, str):
                            cats.append(cat)
                    mapped["categories"] = cats

                # Convert numeric price to string (ignore bool; scale cents only when configured or mapped)
                if "price" in mapped:
                    raw_price = mapped["price"]
                    is_cents = bool(
                        (config.api and config.api.price_in_cents)
                        or ("cent" in field_map.get("price", "").lower())
                    )
                    if isinstance(raw_price, bool):
                        mapped.pop("price", None)
                    elif isinstance(raw_price, (int, float)):
                        if raw_price == 0:
                            mapped["price"] = "0"
                        elif is_cents:
                            mapped["price"] = f"{raw_price / 100:.2f}€"
                        else:
                            mapped["price"] = f"{raw_price:.2f}€"

                # Apply defaults and resolve/sanitize URLs
                if not mapped.get("city") and config.location.default_city:
                    mapped["city"] = config.location.default_city

                for url_field in ("registration_url", "image_url"):
                    val = mapped.get(url_field)
                    if isinstance(val, str) and val.strip():
                        resolved = urljoin(config.url, val.strip())
                        mapped[url_field] = resolved if resolved.startswith(("http://", "https://")) else None
                    elif val is not None:
                        mapped[url_field] = None
                src_url = mapped.get("source_url")
                if isinstance(src_url, str) and src_url.strip():
                    resolved_src = urljoin(config.url, src_url.strip())
                    mapped["source_url"] = (
                        resolved_src if resolved_src.startswith(("http://", "https://")) else config.url
                    )
                else:
                    mapped["source_url"] = config.url

                event = RawEvent(**mapped)
                events.append(event)

            except Exception as e:
                logger.warning(
                    "json_map_error",
                    source=config.id,
                    error=str(e),
                    item_keys=list(item.keys()) if isinstance(item, dict) else "not_dict",
                )

        logger.info("json_map_ok", source=config.id, events=len(events))
        return events

    def _resolve(self, data: dict, path: str):
        """Resolve a dot-notation path with | fallback chains."""
        for option in path.split("|"):
            value = self._resolve_single(data, option.strip())
            if value is not None and value != "" and value != {} and value != []:
                return value
        return None

    def _resolve_single(self, data: dict, path: str):
        """Resolve a single dot-notation path."""
        current = data
        for key in path.split("."):
            if current is None:
                return None
            if isinstance(current, dict):
                current = current.get(key)
            elif isinstance(current, list):
                try:
                    current = current[int(key)]
                except (IndexError, ValueError):
                    return None
            else:
                return None
        return current

    @staticmethod
    def _split_datetime(dt_str: str) -> tuple[str | None, str | None]:
        """Split an ISO datetime string into (date, time) components, as the
        JSON-LD extractor does: a time with a zone (LinkedEvents gives UTC) keeps
        the whole string as the date, for normalization to convert."""
        return JsonLdExtractor._split_datetime(dt_str)

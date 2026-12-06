"""CSS template extractor — extract events using configurable CSS selectors."""

from __future__ import annotations

import re
from urllib.parse import urljoin

import structlog
from bs4 import BeautifulSoup, Tag

from events.fetchers.base import FetchResult
from events.models import RawEvent, SourceConfig, TemplateConfig

logger = structlog.get_logger()

# Default date pattern (Finnish/Estonian dd.mm.[yyyy] and ISO yyyy-mm-dd)
DEFAULT_DATE_RE = re.compile(
    r"(?<!\d)(\d{1,2}\.\d{1,2}\.(?:20\d{2})?)(?!\d)"
    r"|\b(20\d{2}-\d{2}-\d{2})\b"
)

# Attributes to check for specific field types
ATTR_FIELDS = {
    "source_url": "href",
    "image_url": "src",
    "registration_url": "href",
}


class CssTemplateExtractor:
    """Extract events from HTML using CSS selectors for containers and fields.

    Completely free — no LLM calls. Requires a TemplateConfig with at least
    a container selector. Field selectors are optional; missing fields are
    left as None.
    """

    async def extract(
        self,
        fetch_result: FetchResult,
        config: SourceConfig,
    ) -> list[RawEvent]:
        if not fetch_result.ok:
            return []

        template = config.extract.template
        if not template:
            logger.debug("css_template_no_config", source=config.id)
            return []

        soup = BeautifulSoup(fetch_result.content, "lxml")

        # Scope to all matches of css_selector (keeps paginated pages 2..N)
        roots: list[BeautifulSoup | Tag] = [soup]
        if config.extract.css_selector:
            try:
                scoped = soup.select(config.extract.css_selector)
                if scoped:
                    roots = scoped
            except Exception as e:
                logger.warning("css_template_selector_error", source=config.id, selector=config.extract.css_selector, error=str(e))
                return []

        containers: list[Tag] = []
        seen_containers: set[int] = set()
        try:
            root_ids = {id(r) for r in roots}
            top_roots = [
                r for r in roots
                if not any(id(p) in root_ids for p in getattr(r, "parents", ()))
            ]
            for root in top_roots:
                for c in root.select(template.container):
                    if id(c) not in seen_containers:
                        seen_containers.add(id(c))
                        containers.append(c)
        except Exception as e:
            logger.warning("css_template_container_error", source=config.id, selector=template.container, error=str(e))
            return []

        if not containers:
            logger.debug("css_template_no_containers", source=config.id, selector=template.container)
            return []

        try:
            date_re = re.compile(template.date_regex) if template.date_regex else DEFAULT_DATE_RE
        except re.error as e:
            logger.warning("css_template_regex_error", source=config.id, regex=template.date_regex, error=str(e))
            return []

        events = []
        for container in containers:
            event = self._extract_from_container(container, template, date_re, config)
            if event:
                events.append(event)

        logger.info("css_template_extract_ok", source=config.id, events=len(events))
        return events

    def _extract_from_container(
        self,
        container: Tag,
        template: TemplateConfig,
        date_re: re.Pattern,
        config: SourceConfig,
    ) -> RawEvent | None:
        """Extract a single RawEvent from an HTML container element."""
        fields: dict[str, str | None] = {}

        for field_name, selector in template.fields.items():
            fields[field_name] = self._extract_field(container, field_name, selector, config.url)

        # If no explicit date selector, try regex on container text
        if "start_date" not in template.fields or not fields.get("start_date"):
            text = container.get_text(" ", strip=True)
            match = date_re.search(text)
            if match:
                # Use first capturing group if available, otherwise full match
                groups = [g for g in match.groups() if g] if match.groups() else []
                fields["start_date"] = groups[0] if groups else match.group(0)

        title = (fields.get("title") or "").strip()
        start_date = (fields.get("start_date") or "").strip()

        # Skip containers without a real title (avoids blank calendar cells becoming "Untitled")
        if not title or len(title) < 3:
            return None

        return RawEvent(
            title=title,
            description=fields.get("description"),
            start_date=start_date or None,
            end_date=fields.get("end_date"),
            start_time=fields.get("start_time"),
            end_time=fields.get("end_time"),
            location_name=fields.get("location_name"),
            address=fields.get("address"),
            city=fields.get("city") or config.location.default_city,
            price=fields.get("price"),
            image_url=fields.get("image_url"),
            source_url=fields.get("source_url") or config.url,
            registration_url=fields.get("registration_url"),
            raw_data={"_extract_method": "css_template"},
        )

    def _extract_field(
        self,
        container: Tag,
        field_name: str,
        selector: str,
        base_url: str,
    ) -> str | None:
        """Extract a field value from a container using CSS selector(s).

        Tries each comma-separated selector in order, returns first match.
        For URL fields (source_url, image_url), extracts the href/src attribute.
        For time[datetime], extracts the datetime attribute.
        """
        for sel in selector.split(","):
            sel = sel.strip()
            if not sel:
                continue

            try:
                el = container.select_one(sel)
            except Exception:
                continue
            if not el:
                continue

            # URL/attribute fields must never fall back to visible link/button text
            if field_name in ATTR_FIELDS:
                attr = ATTR_FIELDS[field_name]
                val = el.get(attr, "")
                if not val and field_name == "image_url":
                    img = el if el.name == "img" else el.find("img")
                    val = img.get("src", "") if img else ""
                elif not val and attr == "href":
                    anchor = el if el.name == "a" else el.find("a", href=True)
                    val = anchor.get("href", "") if anchor else ""
                if val:
                    resolved = urljoin(base_url, str(val).strip())
                    if resolved.startswith(("http://", "https://")):
                        return resolved
                continue

            # time[datetime] attribute
            if el.name == "time" and el.get("datetime"):
                return str(el["datetime"])

            # Default: text content
            text = el.get_text(" ", strip=True)
            if text:
                return text

        return None

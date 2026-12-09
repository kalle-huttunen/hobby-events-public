"""Smart extractor: cost funnel that tries free methods before LLM fallback."""

from __future__ import annotations

from typing import Any

import structlog
from bs4 import BeautifulSoup

from events.extractors.html_clean import DATE_RE, build_date_re
from events.extractors.quality import QualityGate
from events.fetchers.base import FetchResult
from events.models import ExtractMethod, RawEvent, SourceConfig

logger = structlog.get_logger()

# Shared date pattern matching dotted, slash, ISO, and configured month-name dates
DATE_PATTERN = DATE_RE


class SmartExtractor:
    """Orchestrating extractor that tries free methods in cost order.

    Cascade:
    1. JSON-LD (Schema.org Event in <script> tags) — FREE
    2. CSS template (if config has template block) — FREE
    3. Auto-detect CSS containers with date patterns — FREE
    4. LLM extraction — PAID (Haiku fallback)

    Each step is validated by the QualityGate. The first method that produces
    passing results wins. Tags each event with the method that produced it.
    """

    def __init__(
        self,
        extractors: dict[ExtractMethod, Any],
        quality_gate: QualityGate | None = None,
    ):
        self._extractors = extractors
        self._quality_gate = quality_gate or QualityGate()

    async def extract(
        self,
        fetch_result: FetchResult,
        config: SourceConfig,
    ) -> list[RawEvent]:
        if not fetch_result.ok:
            return []

        # Stage 1: Try JSON-LD
        jsonld = self._extractors.get(ExtractMethod.JSONLD)
        if jsonld:
            events = await jsonld.extract(fetch_result, config)
            if events and self._quality_gate.check(events).passed:
                logger.info("smart_method_used", source=config.id, method="jsonld", events=len(events))
                return events

        # Stage 2: Try CSS template (if configured)
        css_template = self._extractors.get(ExtractMethod.CSS_TEMPLATE)
        if css_template and config.extract.template:
            events = await css_template.extract(fetch_result, config)
            if events and self._quality_gate.check(events).passed:
                logger.info("smart_method_used", source=config.id, method="css_template", events=len(events))
                return events

        # Stage 3: Try auto-detected CSS containers
        auto_events = await self._try_auto_css(fetch_result, config)
        if auto_events and self._quality_gate.check(auto_events).passed:
            logger.info("smart_method_used", source=config.id, method="auto_css", events=len(auto_events))
            return auto_events

        # Stage 4: Fall back to LLM only when the page has date-like content
        llm = self._extractors.get(ExtractMethod.LLM)
        if llm:
            date_re = build_date_re(config.location.country) if config.location.country else DATE_PATTERN
            date_count = len(date_re.findall(fetch_result.content))
            if date_count == 0:
                logger.info("smart_skip_llm_no_dates", source=config.id)
                return []
            logger.info("smart_llm_fallback", source=config.id, dates_found=date_count)
            events = await llm.extract(fetch_result, config)
            self._tag_events(events, "llm")
            return events

        logger.warning("smart_no_extractor", source=config.id)
        return []

    async def _try_auto_css(
        self,
        fetch_result: FetchResult,
        config: SourceConfig,
    ) -> list[RawEvent]:
        """Try to auto-detect event containers in HTML and extract from them."""
        soup = BeautifulSoup(fetch_result.content, "lxml")

        # Remove noise
        for tag in soup.find_all(["script", "style", "nav", "footer", "header"]):
            tag.decompose()

        # Try common event container selectors (ordered from most to least specific)
        # Avoid generic containers (li, tr, div) which catch news/blog/navigation items
        candidates = [
            (".event-item", "h2, h3, h4, .title, a"),
            (".event-card", "h2, h3, h4, .title, a"),
            ("[class*='event']", "h2, h3, h4, .title, a"),
            ("article", "h2, h3, h4, .title"),
            (".tribe-events-calendar td", "a"),
        ]

        date_re = build_date_re(config.location.country) if config.location.country else DATE_PATTERN

        for container_sel, title_sel in candidates:
            containers = soup.select(container_sel)
            if len(containers) < 2:
                continue

            # Check if these containers have dates
            dated_containers = []
            for c in containers:
                text = c.get_text(" ", strip=True)
                if date_re.search(text):
                    dated_containers.append(c)

            if len(dated_containers) < 2:
                continue

            # Extract events from dated containers
            events = []
            for c in dated_containers:
                title_el = c.select_one(title_sel)
                title = title_el.get_text(strip=True) if title_el else ""
                if not title or len(title) < 3:
                    continue

                # Clean common UI noise from titles
                for noise in ["Tämä linkki aukeaa uuteen välilehteen",
                              "Avautuu uuteen välilehteen", "Lue lisää"]:
                    title = title.replace(noise, "").strip()
                if not title or len(title) < 3:
                    continue

                # Reject garbage titles (concatenated tags, too long without spaces)
                if len(title) > 100 and title.count(" ") < 3:
                    continue

                text = c.get_text(" ", strip=True)
                date_match = date_re.search(text)
                start_date = date_match.group(0) if date_match else None

                events.append(RawEvent(
                    title=title,
                    start_date=start_date,
                    city=config.location.default_city,
                    source_url=config.url,
                    raw_data={"_extract_method": "auto_css", "_selector": container_sel},
                ))

            if events:
                return events

        return []

    @staticmethod
    def _tag_events(events: list[RawEvent], method: str) -> None:
        """Tag events with the extraction method used."""
        for event in events:
            if event.raw_data is None:
                event.raw_data = {}
            event.raw_data["_extract_method"] = method

"""Smart extractor — cost funnel that tries free methods before LLM fallback."""

from __future__ import annotations

from typing import Any
from urllib.parse import urljoin

import structlog
from bs4 import BeautifulSoup

from events.extractors.html_clean import DATE_RE, clean_html
from events.extractors.quality import QualityGate
from events.fetchers.base import FetchResult
from events.models import ExtractMethod, RawEvent, SourceConfig

logger = structlog.get_logger()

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

        best_structured: tuple[str, list[RawEvent], float] | None = None

        # Stage 1: Try JSON-LD
        jsonld = self._extractors.get(ExtractMethod.JSONLD)
        if jsonld:
            events = await jsonld.extract(fetch_result, config)
            if events:
                report = self._quality_gate.check(events)
                filtered = self._quality_gate.filter_valid(events)
                if report.passed and filtered:
                    logger.info("smart_method_used", source=config.id, method="jsonld", events=len(filtered))
                    return filtered
                if filtered and self._quality_gate.check(events, min_score=0.0).passed:
                    best_structured = ("jsonld", filtered, report.score)

        # Stage 2: Try CSS template (if configured)
        css_template = self._extractors.get(ExtractMethod.CSS_TEMPLATE)
        if css_template and config.extract.template:
            events = await css_template.extract(fetch_result, config)
            if events:
                report = self._quality_gate.check(events)
                filtered = self._quality_gate.filter_valid(events)
                if report.passed and filtered:
                    logger.info("smart_method_used", source=config.id, method="css_template", events=len(filtered))
                    return filtered
                if (
                    filtered
                    and self._quality_gate.check(events, min_score=0.0).passed
                    and (best_structured is None or report.score > best_structured[2])
                ):
                    best_structured = ("css_template", filtered, report.score)

        # Stage 3: Try auto-detected CSS containers
        # If JSON-LD or CSS template already produced valid dated events (only scoring
        # below min_score), keep those richer structured events over bare auto_css.
        if best_structured is not None:
            method_name, structured_events, _ = best_structured
            logger.info("smart_method_used", source=config.id, method=method_name, events=len(structured_events))
            return structured_events

        auto_events = await self._try_auto_css(fetch_result, config)
        if auto_events and self._quality_gate.check(auto_events, min_score=0.0).passed:
            filtered_auto = self._quality_gate.filter_valid(auto_events)
            if filtered_auto:
                logger.info("smart_method_used", source=config.id, method="auto_css", events=len(filtered_auto))
                return filtered_auto

        # Stage 4: Fall back to LLM — but only if visible page content has date-like text
        llm = self._extractors.get(ExtractMethod.LLM)
        if llm:
            visible = clean_html(fetch_result.content, config.extract.css_selector, scope_to_dates=False)
            date_count = len(DATE_PATTERN.findall(visible))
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

        # Remove page-level noise while preserving <header>/<footer> inside <article> cards
        for tag in soup.find_all(["script", "style", "nav", "footer", "header"]):
            if tag.name in ("header", "footer") and tag.find_parent("article") is not None:
                continue
            tag.decompose()

        # Respect source css_selector when provided
        roots = [soup]
        if config.extract.css_selector:
            try:
                selected = soup.select(config.extract.css_selector)
                if selected:
                    roots = selected
            except Exception as e:
                logger.warning("smart_css_selector_error", source=config.id, error=str(e))

        # Try common event container selectors (ordered from most to least specific)
        # Avoid generic containers (li, tr, div) which catch news/blog/navigation items
        candidates = [
            (".event-item", "h2, h3, h4, .title, a"),
            (".event-card", "h2, h3, h4, .title, a"),
            ("[class*='event']", "h2, h3, h4, .title, a"),
            ("article", "h2, h3, h4, .title"),
            (".tribe-events-calendar td", "a"),
        ]

        for container_sel, title_sel in candidates:
            containers = []
            for root in roots:
                containers.extend(root.select(container_sel))
            # Skip outer wrapper elements that contain nested matches of the same selector
            container_ids = {id(c) for c in containers}
            containers = [
                c for c in containers
                if not any(id(desc) in container_ids for desc in c.descendants)
            ]
            if len(containers) < 2:
                continue

            # Check if these containers have dates
            dated_containers = []
            for c in containers:
                text = c.get_text(" ", strip=True)
                if DATE_PATTERN.search(text):
                    dated_containers.append(c)

            if len(dated_containers) < 2:
                continue

            # Extract events from dated containers
            events = []
            for c in dated_containers:
                title_el = c.select_one(title_sel)
                title = title_el.get_text(" ", strip=True) if title_el else ""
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
                date_match = DATE_PATTERN.search(text)
                start_date = date_match.group(0) if date_match else None

                link_el = title_el if (title_el and title_el.name == "a" and title_el.get("href")) else c.select_one("a[href]")
                event_url = config.url
                if link_el and link_el.get("href"):
                    candidate_url = urljoin(config.url, str(link_el["href"]).strip())
                    if candidate_url.startswith(("http://", "https://")):
                        event_url = candidate_url

                events.append(RawEvent(
                    title=title,
                    start_date=start_date,
                    city=config.location.default_city,
                    source_url=event_url,
                    raw_data={"_extract_method": "auto_css", "_selector": container_sel},
                ))

            if events and (len(events) / len(dated_containers)) >= self._quality_gate.min_valid_ratio:
                return events

        return []

    @staticmethod
    def _tag_events(events: list[RawEvent], method: str) -> None:
        """Tag events with the extraction method used."""
        for event in events:
            if event.raw_data is None:
                event.raw_data = {}
            event.raw_data["_extract_method"] = method

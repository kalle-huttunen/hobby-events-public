"""Event page classifier — determines whether a website has event listings."""

from __future__ import annotations

import json
import re
from urllib.parse import urljoin

import httpx
import structlog
from anthropic import AnthropicError, AsyncAnthropic, AuthenticationError, PermissionDeniedError
from bs4 import BeautifulSoup

from events.config import classifier_min_delay, classifier_model, classifier_stop_after, user_agent
from events.discovery.prober import get_event_paths
from events.extractors.llm import effort_kwargs, response_text
from events.fetchers.gate import RobotsDisallowed, RobotsUnreachable, gate

from .models import ClassificationResult, URLCandidate

logger = structlog.get_logger()

# Key under which the gate spaces the classification calls to the Claude API.
_CLAUDE_API = "https://api.anthropic.com/"


class ClassificationFailed(Exception):
    """This attempt says nothing about the site: no result, one failed attempt.

    The orchestrator counts it against the site's EVENTS_CLASSIFY_MAX_ATTEMPTS.
    An AnthropicError (the call failed after the SDK's retries) counts the same.
    """


class UnreadableAnswer(ClassificationFailed):
    """The classifier's answer is not a JSON object the result model accepts."""

    def __init__(self, url: str) -> None:
        super().__init__(f"unreadable classifier answer for {url}")


class PageUnavailable(ClassificationFailed):
    """The site's page could not be fetched (an error status, robots.txt down)."""


class ApiUnavailable(Exception):
    """The run stopped calling Claude: an authentication error, or
    EVENTS_CLASSIFIER_STOP_AFTER failed calls in a row. The site was not tried,
    so it keeps its state and costs no attempt."""


# Call failures that are about the key or the account, never about one site:
# they stop the run at once and count against no site.
FATAL_API_ERRORS = (AuthenticationError, PermissionDeniedError)


CLASSIFY_PROMPT = """\
You analyze websites to determine if they list upcoming events.

Given the page content, determine:
1. Does this site have pages listing upcoming events, classes, camps, courses, or activities?
2. Check for MULTIPLE event pages: a dedicated calendar (/tapahtumat, /events, /calendar) \
AND a news/blog page where events are announced (/ajankohtaista, /news, /uutiset).
3. Is there an iCal (.ics) feed or API endpoint visible?
4. Is the content rendered by JavaScript (needs a headless browser)?

Respond with ONLY this JSON (no markdown, no explanation):
{
  "has_events": true/false,
  "event_url": "URL of the main events page" or null,
  "page_type": "calendar" | "blog" | "list" | "ical" | "api" | null,
  "has_ical": true/false,
  "ical_url": "URL" or null,
  "has_api": true/false,
  "api_url": "URL" or null,
  "fetch_method": "http" | "playwright" | "ical" | "api",
  "extract_method": "llm" | "ical" | "json_map",
  "confidence": 0.0-1.0,
  "notes": "Brief note about what you found. Mention if site has both calendar AND news pages with events."
}
"""


class EventPageClassifier:
    """
    Classify whether a website has event listings.

    Two-phase approach:
    1. Heuristic scan — check for common event page paths (free, fast)
    2. LLM classification — send nav + snippets to Haiku for judgment (cheap)
    """

    def __init__(
        self,
        model: str | None = None,
        timeout: float = 20.0,
        country_id: str | None = None,
    ):
        self.client = AsyncAnthropic()
        self.model = model  # None: EVENTS_CLASSIFIER_MODEL, read at each call
        self._event_paths = get_event_paths(country_id)
        self.timeout = timeout
        # Run-level stop: consecutive failed calls, and why the run stopped calling.
        self._failed_calls = 0
        self.api_stopped: str | None = None

    def start_run(self) -> None:
        """Forget the previous run's failed calls and stop."""
        self._failed_calls = 0
        self.api_stopped = None

    def _call_failed(self, error: AnthropicError) -> None:
        """Count a failed call; stop the run on a fatal one or too many in a row."""
        if isinstance(error, FATAL_API_ERRORS):
            reason = f"{type(error).__name__}: {str(error)[:200]}"
        else:
            self._failed_calls += 1
            if self._failed_calls < classifier_stop_after():
                return
            reason = f"{self._failed_calls} failed calls in a row, last {type(error).__name__}"
        if self.api_stopped is None:
            self.api_stopped = reason
            logger.error("classify_run_stopped", reason=reason)

    async def classify(self, candidate: URLCandidate) -> ClassificationResult:
        """Classify whether a URL candidate has event pages.

        Returns a result only when the site was read: robots.txt refusing the
        site gives has_events=False. Raises ClassificationFailed or an
        AnthropicError for an attempt that says nothing about the site, and
        ApiUnavailable once the run has stopped calling Claude.
        """
        try:
            # Phase 1: Fetch homepage and scan for event-related links
            try:
                page_content, nav_links, found_ical = await self._fetch_and_scan(candidate.url)
            except RobotsDisallowed:
                return ClassificationResult(has_events=False, notes="robots.txt disallows the site")

            if not page_content:
                raise PageUnavailable(f"could not fetch {candidate.url}")

            # Quick win: if we found an iCal link, we're done
            if found_ical:
                return ClassificationResult(
                    has_events=True,
                    event_url=found_ical,
                    page_type="ical",
                    has_ical=True,
                    ical_url=found_ical,
                    fetch_method="ical",
                    extract_method="ical",
                    confidence=0.95,
                    notes="Found iCal feed link",
                )

            # Phase 2: LLM classification
            return await self._llm_classify(candidate, page_content, nav_links)

        except (AnthropicError, ClassificationFailed, ApiUnavailable):
            raise
        except Exception as e:
            # A network error after the gate's retries, a page that cannot be
            # parsed: nothing learnt about the site.
            logger.warning("classify_error", url=candidate.url, error=str(e))
            raise ClassificationFailed(f"{type(e).__name__}: {str(e)[:200]}") from e

    async def _fetch_and_scan(
        self, url: str
    ) -> tuple[str, list[dict], str | None]:
        """Fetch a page and scan for event-related links and iCal feeds."""
        async with httpx.AsyncClient(
            timeout=self.timeout,
            follow_redirects=True,
            headers={"User-Agent": user_agent()},
        ) as client:
            try:
                resp = await gate.get(client, url)
            except RobotsDisallowed as e:
                logger.info("classify_fetch_refused", url=url, error=str(e))
                raise
            except RobotsUnreachable as e:
                logger.info("classify_fetch_refused", url=url, error=str(e))
                raise PageUnavailable(str(e)) from e
            if resp.status_code >= 400:
                raise PageUnavailable(f"{url} answered {resp.status_code}")

            html = resp.text
            soup = BeautifulSoup(html, "lxml")

            # Remove noise
            for tag in soup.find_all(["script", "style", "noscript"]):
                tag.decompose()

            # Scan all links
            nav_links: list[dict] = []
            found_ical: str | None = None

            _ICAL_LINK_RE = re.compile(r"(?:^|[/?&=])ical(?:endar)?(?:$|[/?&=.]|=1)", re.IGNORECASE)

            for link in soup.find_all("a", href=True):
                href = link["href"]
                text = link.get_text(strip=True)[:80]
                href_lower = href.lower()

                # Check for iCal (strict token match so /musical, /local, /practical don't match)
                if (
                    href_lower.split("?", 1)[0].endswith(".ics")
                    or href_lower.startswith(("webcal://", "webcals://"))
                    or _ICAL_LINK_RE.search(href_lower)
                ):
                    abs_url = urljoin(url, href)
                    found_ical = abs_url

                # Check for event-like paths
                is_event_link = any(p in href_lower for p in self._event_paths)
                # Also match link text against event path keywords
                path_keywords = [p.strip("/") for p in self._event_paths]
                if is_event_link or any(kw in text.lower() for kw in path_keywords):
                    abs_url = urljoin(url, href) if not href.startswith("http") else href
                    nav_links.append({"url": abs_url, "text": text})

            # Also check <link> tags for iCal only (never RSS/Atom feeds)
            for link_tag in soup.find_all("link", {"type": re.compile(r"text/calendar", re.IGNORECASE)}):
                href = link_tag.get("href", "")
                if href:
                    found_ical = urljoin(url, href)

            # Get condensed page content for LLM (nav + headings + first paragraphs)
            condensed = self._condense_page(soup, url)

            return condensed, nav_links, found_ical

    def _condense_page(self, soup: BeautifulSoup, base_url: str) -> str:
        """Extract the minimum content needed for classification."""
        parts = [f"URL: {base_url}"]

        # Page title
        title = soup.find("title")
        if title:
            parts.append(f"Title: {title.get_text(strip=True)}")

        # Meta description
        meta = soup.find("meta", {"name": "description"})
        if meta and meta.get("content"):
            parts.append(f"Description: {meta['content'][:200]}")

        # Navigation links (potential event pages)
        nav = soup.find("nav") or soup.find(class_=re.compile(r"nav|menu", re.IGNORECASE))
        if nav:
            links = []
            for a in nav.find_all("a", href=True):
                text = a.get_text(strip=True)
                if text:
                    links.append(f"  {text} → {a['href']}")
            if links:
                parts.append("Navigation:\n" + "\n".join(links[:20]))

        # Headings
        headings = []
        for h in soup.find_all(["h1", "h2", "h3"])[:10]:
            text = h.get_text(strip=True)
            if text:
                headings.append(f"  {h.name}: {text}")
        if headings:
            parts.append("Headings:\n" + "\n".join(headings))

        return "\n\n".join(parts)

    async def _llm_classify(
        self,
        candidate: URLCandidate,
        page_content: str,
        nav_links: list[dict],
    ) -> ClassificationResult:
        """Send condensed page content to Haiku for classification."""
        # Add discovered nav links to the content
        if nav_links:
            links_text = "\n".join(f"  {link['text']} → {link['url']}" for link in nav_links[:10])
            page_content += f"\n\nEvent-related links found:\n{links_text}"

        if candidate.category_hint:
            page_content += f"\n\nExpected category: {candidate.category_hint}"

        try:
            model = self.model or classifier_model()
            # A batch runs up to `concurrency` calls at once, and the SDK retries a
            # 429 only twice. A call that still fails leaves the site unclassified
            # until the next run, so the calls start EVENTS_CLASSIFIER_MIN_DELAY apart.
            await gate.wait_turn(_CLAUDE_API, classifier_min_delay())
            if self.api_stopped:
                raise ApiUnavailable(self.api_stopped)
            # Haiku 5.5 thinks before it answers, and thinking counts against max_tokens.
            response = await self.client.messages.create(
                model=model,
                max_tokens=2000,
                system=CLASSIFY_PROMPT,
                messages=[{"role": "user", "content": page_content[:8000]}],
                **effort_kwargs(model),
            )

            self._failed_calls = 0
            text = response_text(response).strip()
            if text.startswith("```"):
                m = re.match(r"^```[a-zA-Z0-9_-]*\s*\n?(.*?)\s*```$", text, re.DOTALL)
                if m:
                    text = m.group(1).strip()
                else:
                    parts = text.split("\n", 1)
                    text = parts[1].rsplit("```", 1)[0].strip() if len(parts) > 1 else text.strip("`").strip()

            try:
                # model_validate also refuses JSON that is not an object
                result = ClassificationResult.model_validate(json.loads(text))
            except ValueError as e:  # json.JSONDecodeError and pydantic's ValidationError too
                logger.warning("classify_json_error", url=candidate.url, error=str(e)[:200])
                raise UnreadableAnswer(candidate.url) from e

            # Resolve relative event_url and ical_url
            if result.event_url and not result.event_url.startswith("http"):
                result.event_url = urljoin(candidate.url, result.event_url)
            if result.ical_url and not result.ical_url.startswith(("http", "webcal")):
                result.ical_url = urljoin(candidate.url, result.ical_url)

            logger.debug(
                "classified",
                url=candidate.url,
                has_events=result.has_events,
                confidence=result.confidence,
                tokens_in=response.usage.input_tokens,
                tokens_out=response.usage.output_tokens,
            )
            return result

        except AnthropicError as e:
            # The call failed after the SDK's retries: that says nothing about the
            # site. It counts as a failed attempt, and towards the run's stop.
            logger.warning("classify_llm_error", url=candidate.url, error=str(e))
            self._call_failed(e)
            raise
        except (UnreadableAnswer, ApiUnavailable):
            raise  # likewise: no result for the site
        except Exception as e:
            logger.warning("classify_llm_error", url=candidate.url, error=str(e))
            raise ClassificationFailed(f"{type(e).__name__}: {str(e)[:200]}") from e

    async def classify_batch(
        self,
        candidates: list[URLCandidate],
        concurrency: int = 5,
    ) -> list[tuple[URLCandidate, ClassificationResult | Exception]]:
        """Classify multiple candidates with controlled concurrency.

        Each candidate comes back with its result, or with the exception its
        attempt ended in (ClassificationFailed, an AnthropicError, or
        ApiUnavailable for a candidate not tried because the run stopped).
        """
        import asyncio

        semaphore = asyncio.Semaphore(concurrency)
        results: list[tuple[URLCandidate, ClassificationResult | Exception]] = []

        async def _classify_one(candidate: URLCandidate):
            async with semaphore:
                if self.api_stopped:
                    results.append((candidate, ApiUnavailable(self.api_stopped)))
                    return
                try:
                    result: ClassificationResult | Exception = await self.classify(candidate)
                except Exception as e:
                    result = e
                results.append((candidate, result))

        await asyncio.gather(*(_classify_one(c) for c in candidates))

        return results

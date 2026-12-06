"""Site prober — detect APIs, iCal feeds, and event page structure. All free (no LLM)."""

from __future__ import annotations

import re
from urllib.parse import urljoin, urlparse

import httpx
import structlog
from bs4 import BeautifulSoup

from events.config import user_agent
from events.extractors.html_clean import DATE_RE as DATE_PATTERN
from events.fetchers.gate import RobotsDisallowed, RobotsUnreachable, gate

logger = structlog.get_logger()

# Default event page paths (used when no country config is available)
DEFAULT_EVENT_PATHS = [
    "/events", "/events/", "/calendar",
]


def get_event_paths(country_id: str | None = None) -> list[str]:
    """Load event paths from country config, falling back to defaults."""
    if country_id:
        try:
            from events.country import load_country
            config = load_country(country_id)
            if config.discovery.event_paths:
                return config.discovery.event_paths
        except (FileNotFoundError, ImportError):
            pass
    return DEFAULT_EVENT_PATHS


# Known API platforms to detect
PLATFORM_SIGNATURES = {
    "eventz": ["eventz.today", "hobbiez.today", "localhub.fi"],
    "ahooy": ["placekeep.ahooy.fi"],
    "wordpress": ["wp-content", "wp-json"],
    "drupal": ["sites/default/files"],
}


class SiteProber:
    """Probe a website for free extraction methods (API, iCal, WP REST, structured data)."""

    def __init__(self, timeout: float = 10.0, event_paths: list[str] | None = None):
        self.timeout = timeout
        self.event_paths = event_paths or DEFAULT_EVENT_PATHS

    async def probe(self, url: str, category_hint: str = "") -> ProbeResult:
        """Run the full probe waterfall on a URL. Returns the best extraction method found."""
        try:
            async with httpx.AsyncClient(
                timeout=self.timeout, follow_redirects=True,
                headers={"User-Agent": user_agent()},
            ) as client:
                resp = await gate.get(client, url)
                if resp.status_code >= 400:
                    return ProbeResult(reachable=False)

                html = resp.text
                final_url = str(resp.url)
                domain = urlparse(final_url).netloc

                result = ProbeResult(reachable=True, final_url=final_url)

                # 1. Detect platform
                result.platform = self._detect_platform(html)

                # 2. Check for JSON-LD Event data
                result.jsonld_count = self._find_jsonld_events(html)

                # 3. Check for iCal feeds
                ical_url = self._find_ical(html, final_url)
                if ical_url:
                    is_real = await self._validate_ical(client, ical_url)
                    if is_real:
                        result.ical_url = ical_url
                        result.best_method = "ical"
                        return result

                # 3b. If JSON-LD events found and no iCal, mark as best method
                if result.jsonld_count > 0 and not result.best_method:
                    result.best_method = "jsonld"

                # 4. Check for WordPress REST API (preserve jsonld if already found)
                parsed_final = urlparse(final_url)
                scheme = parsed_final.scheme or "https"
                wp_endpoint = await self._probe_wp_api(client, domain, scheme=scheme)
                if wp_endpoint:
                    result.wp_api_endpoint = wp_endpoint
                    if not result.best_method:
                        result.best_method = "wp_api"

                # 4. Check for date patterns on page
                dates = DATE_PATTERN.findall(html)
                result.date_count = len(dates)

                # 5. Analyze page structure for CSS selectors
                result.css_selector = self._find_css_selector(html)
                result.hint = self._generate_hint(final_url, category_hint)

                if result.date_count >= 2:
                    result.best_method = result.best_method or "http_with_dates"
                if not result.best_method:
                    result.best_method = "unknown"

                return result

        except (RobotsDisallowed, RobotsUnreachable) as e:
            logger.info("probe_refused", url=url, error=str(e))
            return ProbeResult(reachable=False)
        except Exception as e:
            logger.debug("probe_error", url=url, error=str(e))
            return ProbeResult(reachable=False)

    async def scan_event_pages(self, base_url: str) -> list[tuple[str, int]]:
        """Scan common event paths on a site. Returns [(url, date_count)]."""
        parsed = urlparse(base_url.rstrip("/"))
        site_root = f"{parsed.scheme}://{parsed.netloc}"

        urls_to_check = {f"{site_root}{path}" for path in self.event_paths}
        urls_to_check.add(base_url)

        results = []
        seen_urls = set()

        async with httpx.AsyncClient(
            timeout=self.timeout, follow_redirects=True,
            headers={"User-Agent": user_agent()},
        ) as client:
            for url in urls_to_check:
                try:
                    resp = await gate.get(client, url)
                    final_url = str(resp.url)
                    if final_url in seen_urls or resp.status_code >= 400:
                        continue
                    seen_urls.add(final_url)

                    dates = DATE_PATTERN.findall(resp.text)
                    if len(dates) >= 2:
                        results.append((url, len(dates)))
                except Exception:
                    continue

        results.sort(key=lambda x: -x[1])
        return results

    def _detect_platform(self, html: str) -> str | None:
        html_lower = html.lower()
        for platform, signatures in PLATFORM_SIGNATURES.items():
            if any(sig in html_lower for sig in signatures):
                return platform
        return None

    def _find_ical(self, html: str, base_url: str) -> str | None:
        """Find iCal feed URLs in HTML."""
        # Check <link> tags
        soup = BeautifulSoup(html, "lxml")
        for link in soup.find_all("link", {"type": re.compile(r"text/calendar")}):
            href = link.get("href", "")
            if href:
                return urljoin(base_url, href)

        # Check <a> tags for iCal links (including .ics?query and webcal(s)://)
        for a in soup.find_all("a", href=True):
            href = str(a["href"]).strip()
            href_lower = href.lower()
            is_ical = (
                href_lower.startswith(("webcal://", "webcals://"))
                or re.search(r"\.ics(?:[?#]|$)", href_lower) is not None
                or re.search(r"[?&](?:ical|format=ical)(?:[=&]|$)", href_lower) is not None
            )
            if is_ical:
                abs_url = urljoin(base_url, href)
                # Filter out RSS/comment feeds
                if any(bad in abs_url.lower() for bad in ["/feed", "comments", "rss", "atom"]):
                    continue
                return abs_url

        return None

    async def _validate_ical(self, client: httpx.AsyncClient, url: str) -> bool:
        from events.fetchers.ical import http_url

        try:
            resp = await gate.get(client, http_url(url))
            return "BEGIN:VCALENDAR" in resp.text.lstrip("\ufeff")[:500].upper()
        except Exception:
            return False

    async def _probe_wp_api(self, client: httpx.AsyncClient, domain: str, *, scheme: str = "https") -> str | None:
        for endpoint in [
            "/wp-json/wp/v2/tribe_events?per_page=1",
            "/wp-json/tribe/events/v1/events?per_page=1",
        ]:
            try:
                resp = await gate.get(client, f"{scheme}://{domain}{endpoint}")
                if resp.status_code == 200:
                    data = resp.json()
                    if (isinstance(data, list) and len(data) > 0) or (
                        isinstance(data, dict) and isinstance(data.get("events"), list) and data["events"]
                    ):
                        return f"{scheme}://{domain}{endpoint.split('?')[0]}"
            except Exception:
                pass
        return None

    def _find_css_selector(self, html: str) -> str | None:
        soup = BeautifulSoup(html, "lxml")
        for tag in soup.find_all(["script", "style", "nav", "footer"]):
            tag.decompose()

        selectors = [
            ("article", soup.find_all("article")),
            (".entry-content", soup.select(".entry-content")),
            (".event-item", soup.select(".event-item")),
            ("[class*='event']", soup.select("[class*='event']")),
            ("main", soup.find_all("main")),
        ]
        for selector_str, elements in selectors:
            if elements:
                text = " ".join(el.get_text() for el in elements[:3])
                if DATE_PATTERN.search(text):
                    return selector_str
        return None

    def _find_jsonld_events(self, html: str) -> int:
        """Count Schema.org Event objects in JSON-LD blocks."""
        import json
        soup = BeautifulSoup(html, "lxml")
        count = 0
        for script in soup.find_all("script", {"type": re.compile(r"application/ld\+json", re.I)}):
            try:
                data = json.loads(script.get_text() or "")
                count += self._count_events_in_jsonld(data)
            except (json.JSONDecodeError, TypeError):
                continue
        return count

    def _count_events_in_jsonld(self, data) -> int:
        """Recursively count Event objects in JSON-LD data."""
        if isinstance(data, list):
            return sum(self._count_events_in_jsonld(item) for item in data)
        if not isinstance(data, dict):
            return 0
        count = 0
        if "@graph" in data:
            count += self._count_events_in_jsonld(data["@graph"])
        obj_type = data.get("@type", "")
        if isinstance(obj_type, list):
            obj_type = " ".join(obj_type)
        if "Event" in obj_type:
            count += 1
        return count

    def _generate_hint(self, url: str, category_hint: str = "") -> str:
        parts = []
        if category_hint:
            parts.append(f"This is a {category_hint} organization.")

        path = urlparse(url).path.lower()
        if "ajankohtaista" in path:
            parts.append("News/blog page. Extract only posts about specific upcoming events with dates.")
        elif "kalenteri" in path or "calendar" in path:
            parts.append("Event calendar page.")
        elif "tapahtumat" in path or "events" in path:
            parts.append("Events listing page.")
        elif "kurssit" in path or "courses" in path:
            parts.append("Courses/classes page.")

        return " ".join(parts)


class ProbeResult:
    """Result of probing a website for extraction methods."""

    def __init__(
        self,
        reachable: bool = True,
        final_url: str = "",
        best_method: str = "unknown",
        platform: str | None = None,
        ical_url: str | None = None,
        wp_api_endpoint: str | None = None,
        jsonld_count: int = 0,
        date_count: int = 0,
        css_selector: str | None = None,
        hint: str = "",
    ):
        self.reachable = reachable
        self.final_url = final_url
        self.best_method = best_method if best_method != "unknown" else ""
        self.platform = platform
        self.ical_url = ical_url
        self.wp_api_endpoint = wp_api_endpoint
        self.jsonld_count = jsonld_count
        self.date_count = date_count
        self.css_selector = css_selector
        self.hint = hint

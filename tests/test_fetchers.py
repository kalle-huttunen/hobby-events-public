"""Tests for fetchers — http, api, ical (using httpx mock transport)."""

from __future__ import annotations

import json
import threading
from datetime import date as _date
from datetime import timedelta as _timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import ClassVar
from unittest.mock import patch
from urllib.parse import parse_qs as _parse_qs
from urllib.parse import urlsplit as _urlsplit

import httpx
import pytest
from structlog.testing import capture_logs

from events.config import user_agent
from events.extractors.ical import IcalExtractor
from events.fetchers.api import ApiFetcher
from events.fetchers.base import FetchResult
from events.fetchers.gate import RobotsDisallowed, gate
from events.fetchers.http import HttpFetcher
from events.fetchers.ical import IcalFetcher
from events.fetchers.playwright import PlaywrightFetcher
from events.healing.detector import HEALABLE_CATEGORIES
from events.maintenance import categorize_error
from events.models import SourceConfig

# ---------------------------------------------------------------------------
# Mock transport for httpx
# ---------------------------------------------------------------------------

class MockTransport(httpx.AsyncBaseTransport):
    """Simple mock transport that returns predefined responses by URL pattern."""

    def __init__(self, responses: dict[str, httpx.Response]):
        self._responses = responses

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        url_str = str(request.url)
        for pattern, response in self._responses.items():
            if pattern in url_str:
                return response
        return httpx.Response(404, text="Not found")


def _make_client(transport: MockTransport):
    """Create a patched AsyncClient constructor that injects the mock transport."""
    _OrigClient = httpx.AsyncClient

    class PatchedClient(_OrigClient):
        def __init__(self, **kwargs):
            kwargs.pop("timeout", None)
            kwargs.pop("follow_redirects", None)
            super().__init__(transport=transport, follow_redirects=True, **kwargs)

    return PatchedClient


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

@pytest.fixture
def http_config() -> SourceConfig:
    return SourceConfig(
        id="test-http",
        name="Test HTTP",
        url="https://example.com/events",
        fetch={"method": "http", "max_pages": 3},
        extract={"method": "llm"},
        location={"default_city": "Helsinki", "geocode": False},
        tags=[],
    )


@pytest.fixture
def api_config() -> SourceConfig:
    return SourceConfig(
        id="test-api",
        name="Test API",
        url="https://api.example.com/v1/",
        fetch={"method": "api", "max_pages": 5, "pagination": "cursor"},
        extract={"method": "json_map"},
        api={
            "base_url": "https://api.example.com",
            "endpoint": "/v1/events/",
            "params": {"start": "today"},
            "response_path": "data",
            "field_map": {"title": "name"},
        },
        location={"default_city": "Helsinki", "geocode": False},
        tags=[],
    )


@pytest.fixture
def ical_config() -> SourceConfig:
    return SourceConfig(
        id="test-ical",
        name="Test iCal",
        url="https://example.com/cal.ics",
        fetch={"method": "ical"},
        extract={"method": "ical"},
        location={"default_city": "Kuopio", "geocode": False},
        tags=[],
    )


SAMPLE_HTML = "<html><body><h1>Events</h1><p>Tapahtuma 1</p></body></html>"

SAMPLE_ICAL_CONTENT = """\
BEGIN:VCALENDAR
VERSION:2.0
BEGIN:VEVENT
DTSTART:20260715T180000Z
SUMMARY:Test Event
END:VEVENT
END:VCALENDAR
"""


# ---------------------------------------------------------------------------
# HttpFetcher
# ---------------------------------------------------------------------------

class TestHttpFetcher:
    @pytest.mark.asyncio
    async def test_basic_fetch(self, http_config):
        transport = MockTransport({"example.com/events": httpx.Response(200, text=SAMPLE_HTML)})
        with patch("events.fetchers.http.httpx.AsyncClient", _make_client(transport)):
            fetcher = HttpFetcher()
            result = await fetcher.fetch(http_config)

        assert result.ok
        assert "Events" in result.content
        assert result.url == "https://example.com/events"

    @pytest.mark.asyncio
    async def test_http_error_returns_error_result(self, http_config):
        transport = MockTransport({
            "example.com/robots.txt": httpx.Response(404),
            "example.com": httpx.Response(500, text="Server Error"),
        })
        with patch("events.fetchers.http.httpx.AsyncClient", _make_client(transport)):
            fetcher = HttpFetcher()
            result = await fetcher.fetch(http_config)

        assert not result.ok


# ---------------------------------------------------------------------------
# ApiFetcher
# ---------------------------------------------------------------------------

class TestApiFetcher:
    @pytest.mark.asyncio
    async def test_single_page_fetch(self, api_config):
        response_data = {
            "data": [{"name": "Event 1"}, {"name": "Event 2"}],
            "meta": {"next": None},
        }
        transport = MockTransport({"api.example.com": httpx.Response(200, json=response_data)})
        with patch("events.fetchers.api.httpx.AsyncClient", _make_client(transport)):
            fetcher = ApiFetcher()
            result = await fetcher.fetch(api_config)

        assert result.ok
        items = json.loads(result.content)
        assert len(items) == 2
        assert items[0]["name"] == "Event 1"

    @pytest.mark.asyncio
    async def test_no_api_config_returns_error(self):
        config = SourceConfig(
            id="bad", name="Bad", url="https://example.com",
            fetch={"method": "api"}, extract={"method": "json_map"},
            location={"default_city": "Helsinki", "geocode": False},
            tags=[],
        )
        fetcher = ApiFetcher()
        result = await fetcher.fetch(config)

        assert not result.ok
        assert "No API config" in result.error


# ---------------------------------------------------------------------------
# IcalFetcher
# ---------------------------------------------------------------------------

class TestIcalFetcher:
    @pytest.mark.asyncio
    async def test_valid_ical(self, ical_config):
        transport = MockTransport({"example.com/cal.ics": httpx.Response(200, text=SAMPLE_ICAL_CONTENT)})
        with patch("events.fetchers.ical.httpx.AsyncClient", _make_client(transport)):
            fetcher = IcalFetcher()
            result = await fetcher.fetch(ical_config)

        assert result.ok
        assert "BEGIN:VCALENDAR" in result.content
        assert result.content_type == "text/calendar"

    @pytest.mark.asyncio
    async def test_non_ical_response_returns_error(self, ical_config):
        transport = MockTransport({"example.com/cal.ics": httpx.Response(200, text="<html>Not iCal</html>")})
        with patch("events.fetchers.ical.httpx.AsyncClient", _make_client(transport)):
            fetcher = IcalFetcher()
            result = await fetcher.fetch(ical_config)

        assert not result.ok
        assert "not valid iCal" in result.error

    @pytest.mark.asyncio
    async def test_non_ical_response_is_logged_and_categorised_as_parse(self, ical_config):
        site = Site(pages={"/cal.ics": _page("<html>Not iCal</html>")})
        with _patched("ical", site), capture_logs() as logs:
            result = await IcalFetcher().fetch(ical_config)

        assert result.error.startswith("ical_parse_error:")
        assert categorize_error("Fetch failed: " + result.error) == "parse"
        assert [e["event"] for e in logs if e["log_level"] == "warning"] == ["ical_not_ical_data"]

    @pytest.mark.asyncio
    async def test_webcal_url_is_fetched_over_https(self):
        config = SourceConfig(
            id="test-webcal", name="Test webcal", url="webcal://example.com/cal.ics",
            fetch={"method": "ical"}, extract={"method": "ical"},
            location={"default_city": "Kuopio", "geocode": False},
            tags=[],
        )
        site = Site(pages={"/cal.ics": lambda: httpx.Response(200, text=SAMPLE_ICAL_CONTENT)})
        with _patched("ical", site):
            result = await IcalFetcher().fetch(config)

        assert result.ok, result.error
        assert "BEGIN:VCALENDAR" in result.content
        assert [str(r.url) for r in site.seen] == [
            "https://example.com/robots.txt", "https://example.com/cal.ics",
        ]

    @pytest.mark.asyncio
    async def test_webcals_url_is_fetched_over_https(self):
        config = SourceConfig(
            id="test-webcals", name="Test webcals", url="webcals://example.com/cal.ics",
            fetch={"method": "ical"}, extract={"method": "ical"},
            location={"default_city": "Kuopio", "geocode": False},
            tags=[],
        )
        site = Site(pages={"/cal.ics": lambda: httpx.Response(200, text=SAMPLE_ICAL_CONTENT)})
        with _patched("ical", site):
            result = await IcalFetcher().fetch(config)

        assert result.ok, result.error
        assert [str(r.url) for r in site.seen] == [
            "https://example.com/robots.txt", "https://example.com/cal.ics",
        ]

    @pytest.mark.asyncio
    async def test_empty_feed_is_a_feed_without_events(self, ical_config):
        # The Events Calendar (WordPress) answers ?ical=1 with an empty 200 body
        # when there are no upcoming events. That is no events, not a broken
        # feed: a failure here would switch the source off after three runs.
        site = Site(pages={"/cal.ics": lambda: httpx.Response(200, text="", headers={"content-type": "text/html"})})
        with _patched("ical", site), capture_logs() as logs:
            result = await IcalFetcher().fetch(ical_config)
            events = await IcalExtractor().extract(result, ical_config)

        assert result.ok, result.error
        assert events == []
        assert [e["event"] for e in logs if e["log_level"] in ("warning", "error")] == []

    @pytest.mark.asyncio
    async def test_http_error(self, ical_config):
        transport = MockTransport({
            "example.com/robots.txt": httpx.Response(404),
            "example.com": httpx.Response(500, text="Error"),
        })
        with patch("events.fetchers.ical.httpx.AsyncClient", _make_client(transport)):
            fetcher = IcalFetcher()
            result = await fetcher.fetch(ical_config)

        assert not result.ok


# ---------------------------------------------------------------------------
# Request gate: robots.txt, per-host delay, User-Agent, error categories
# ---------------------------------------------------------------------------

class Site:
    """Handler for httpx.MockTransport: robots.txt, pages by path+query, a request log."""

    def __init__(self, robots: str | int = 404, pages: dict | None = None) -> None:
        self.robots = robots
        self.pages = pages or {}
        self.seen: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.seen.append(request)
        target = request.url.raw_path.decode()
        if target == "/robots.txt":
            if isinstance(self.robots, int):
                return httpx.Response(self.robots)
            return httpx.Response(200, text=self.robots)
        factory = self.pages.get(target)
        if factory is None:
            return httpx.Response(404, text="Not found")
        return factory()

    def requested(self, target: str) -> int:
        return sum(1 for r in self.seen if r.url.raw_path.decode() == target)


def _patched(module: str, site: Site):
    return patch(
        f"events.fetchers.{module}.httpx.AsyncClient",
        _make_client(httpx.MockTransport(site)),
    )


def _page(html: str = SAMPLE_HTML):
    return lambda: httpx.Response(200, text=html)


class FakeClock:
    def __init__(self) -> None:
        self.now = 500.0
        self.pauses: list[float] = []

    def clock(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.pauses.append(seconds)
        self.now += seconds


@pytest.mark.asyncio
async def test_http_fetch_refuses_disallowed_url(http_config):
    site = Site(robots="User-agent: *\nDisallow: /events", pages={"/events": _page()})
    with _patched("http", site):
        result = await HttpFetcher().fetch(http_config)
    assert result.ok is False and result.error.startswith("robots_disallowed")
    assert site.requested("/events") == 0


@pytest.mark.asyncio
async def test_http_pagination_requests_are_gated(monkeypatch):
    config = SourceConfig(
        id="test-paged", name="Paged", url="https://example.com/events",
        fetch={"method": "http", "max_pages": 3, "pagination": "next_link"},
        extract={"method": "llm"},
        location={"default_city": "Helsinki", "geocode": False},
        tags=[],
    )
    site = Site(pages={
        "/events": _page('<a rel="next" href="/events?page=2">next</a>'),
        "/events?page=2": _page('<a rel="next" href="/events?page=3">next</a>'),
        "/events?page=3": _page("<p>last page</p>"),
    })
    t = FakeClock()
    monkeypatch.setattr(gate, "min_delay", 1.0)
    monkeypatch.setattr(gate, "sleep", t.sleep)
    monkeypatch.setattr(gate, "clock", t.clock)
    with _patched("http", site):
        result = await HttpFetcher().fetch(config)
    assert result.ok
    page_requests = [r for r in site.seen if r.url.path != "/robots.txt"]
    assert len(page_requests) == 3
    assert len(result.pages) == 3
    assert sum(1 for p in t.pauses if p == pytest.approx(1.0)) >= 2


@pytest.mark.asyncio
async def test_ical_fetch_refuses_disallowed_url(ical_config):
    site = Site(
        robots="User-agent: *\nDisallow: /cal.ics",
        pages={"/cal.ics": lambda: httpx.Response(200, text=SAMPLE_ICAL_CONTENT)},
    )
    with _patched("ical", site):
        result = await IcalFetcher().fetch(ical_config)
    assert result.ok is False and result.error.startswith("robots_disallowed")
    assert site.requested("/cal.ics") == 0


GOOGLE_PUBLIC_ICAL_PATH = "/calendar/ical/club%40gmail.com/public/basic.ics"


def _ical_source(url: str) -> SourceConfig:
    return SourceConfig(
        id="test-ical", name="Test iCal", url=url,
        fetch={"method": "ical"}, extract={"method": "ical"},
        location={"default_city": "Kuopio", "geocode": False},
        tags=[],
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("url", [
    "https://calendar.google.com" + GOOGLE_PUBLIC_ICAL_PATH,
    "webcal://calendar.google.com" + GOOGLE_PUBLIC_ICAL_PATH,
    "https://CALENDAR.google.com" + GOOGLE_PUBLIC_ICAL_PATH,
])
async def test_ical_fetch_of_google_public_calendar_skips_robots(url):
    # A Google Calendar public iCal address is a feed the calendar's owner
    # published, like an API: fetched although robots.txt disallows it.
    site = Site(
        robots="User-agent: *\nDisallow: /",
        pages={GOOGLE_PUBLIC_ICAL_PATH: lambda: httpx.Response(200, text=SAMPLE_ICAL_CONTENT)},
    )
    with _patched("ical", site):
        result = await IcalFetcher().fetch(_ical_source(url))
    assert result.ok, result.error
    assert result.content == SAMPLE_ICAL_CONTENT
    assert site.requested("/robots.txt") == 0
    assert site.requested(GOOGLE_PUBLIC_ICAL_PATH) == 1


@pytest.mark.asyncio
async def test_ical_fetch_of_google_public_calendar_keeps_the_rest_of_the_gate(monkeypatch):
    # Only the robots.txt check is skipped: the User-Agent, the per-host delay
    # and the retries still apply.
    monkeypatch.setenv("EVENTS_CONTACT", "ops@events.example")
    t = FakeClock()
    monkeypatch.setattr(gate, "min_delay", 1.0)
    monkeypatch.setattr(gate, "sleep", t.sleep)
    monkeypatch.setattr(gate, "clock", t.clock)
    answers = [httpx.Response(503), httpx.Response(200, text=SAMPLE_ICAL_CONTENT)]
    site = Site(
        robots="User-agent: *\nDisallow: /",
        pages={GOOGLE_PUBLIC_ICAL_PATH: lambda: answers.pop(0)},
    )
    with _patched("ical", site):
        result = await IcalFetcher().fetch(
            _ical_source("https://calendar.google.com" + GOOGLE_PUBLIC_ICAL_PATH)
        )
    assert result.ok, result.error
    assert site.requested(GOOGLE_PUBLIC_ICAL_PATH) == 2  # the 503 was retried
    assert site.requested("/robots.txt") == 0
    assert all("+ops@events.example" in r.headers["User-Agent"] for r in site.seen)
    # the retry waited at least the per-host delay after the first request
    assert t.pauses and all(p >= 1.0 for p in t.pauses)


@pytest.mark.asyncio
@pytest.mark.parametrize("url", [
    # an ordinary iCal source
    "https://example.com/cal.ics",
    # other addresses on calendar.google.com
    "https://calendar.google.com/calendar/embed?src=club%40gmail.com",
    "https://calendar.google.com/calendar/ical/club%40gmail.com/private-0123abcd/basic.ics",
    "https://calendar.google.com/calendar/ical/club%40gmail.com/public/full.ics",
    "https://calendar.google.com/calendar/ical/a/b/public/basic.ics",
    "https://calendar.google.com/calendar/ical/../public/basic.ics",
    # a calendar id that is a dot segment or holds a slash once percent-decoded
    "https://calendar.google.com/calendar/ical/%2e%2e/public/basic.ics",
    "https://calendar.google.com/calendar/ical/%2E%2E/public/basic.ics",
    "https://calendar.google.com/calendar/ical/.%2e/public/basic.ics",
    "https://calendar.google.com/calendar/ical/%2e/public/basic.ics",
    "https://calendar.google.com/calendar/ical/a%2Fb/public/basic.ics",
    "https://calendar.google.com/calendar/ical/a%2fb/public/basic.ics",
    "https://calendar.google.com/calendar/ical/a%5Cb/public/basic.ics",
    "https://calendar.google.com" + GOOGLE_PUBLIC_ICAL_PATH + "?x=1",
    "https://calendar.google.com:8443" + GOOGLE_PUBLIC_ICAL_PATH,
    "https://user@calendar.google.com" + GOOGLE_PUBLIC_ICAL_PATH,
    # plain http
    "http://calendar.google.com" + GOOGLE_PUBLIC_ICAL_PATH,
    # look-alike hosts
    "https://calendar.google.com.example.org" + GOOGLE_PUBLIC_ICAL_PATH,
    "https://evil.example/calendar.google.com" + GOOGLE_PUBLIC_ICAL_PATH,
    "https://evilcalendar.google.com" + GOOGLE_PUBLIC_ICAL_PATH,
])
async def test_ical_fetch_of_other_addresses_keeps_robots_check(url):
    target = httpx.URL(url).raw_path.decode()
    site = Site(
        robots="User-agent: *\nDisallow: /",
        pages={target: lambda: httpx.Response(200, text=SAMPLE_ICAL_CONTENT)},
    )
    with _patched("ical", site):
        result = await IcalFetcher().fetch(_ical_source(url))
    assert result.ok is False and result.error.startswith("robots_disallowed"), result.error
    assert site.requested("/robots.txt") == 1
    assert site.requested(target) == 0


@pytest.mark.asyncio
async def test_api_fetch_ignores_robots(api_config):
    site = Site(
        robots="User-agent: *\nDisallow: /",
        pages={"/v1/events/?start=today": lambda: httpx.Response(
            200, json={"data": [{"name": "Event 1"}], "meta": {"next": None}},
        )},
    )
    with _patched("api", site):
        result = await ApiFetcher().fetch(api_config)
    assert result.ok
    assert json.loads(result.content) == [{"name": "Event 1"}]
    assert site.requested("/robots.txt") == 0


@pytest.mark.asyncio
async def test_playwright_refuses_disallowed_url_without_launching(monkeypatch):
    async def refuse(client, url):
        raise RobotsDisallowed(url)

    def no_browser(*args, **kwargs):
        pytest.fail("the browser must not start for a disallowed URL")

    monkeypatch.setattr(gate, "check_robots", refuse)
    monkeypatch.setattr("playwright.async_api.async_playwright", no_browser)
    config = SourceConfig(
        id="test-pw", name="Test PW", url="https://spa.example.com/events",
        fetch={"method": "playwright"}, extract={"method": "llm"},
        location={"default_city": "Helsinki", "geocode": False},
        tags=[],
    )
    result = await PlaywrightFetcher().fetch(config)
    assert result.ok is False
    assert result.error.startswith("robots_disallowed")


@pytest.mark.asyncio
async def test_playwright_checks_robots_and_waits_before_rendering(monkeypatch):
    monkeypatch.setenv("EVENTS_CONTACT", "ops@events.example")
    monkeypatch.setenv("EVENTS_PLAYWRIGHT_MIN_DELAY", "3.5")
    t = FakeClock()
    monkeypatch.setattr(gate, "sleep", t.sleep)
    monkeypatch.setattr(gate, "clock", t.clock)
    site = Site(robots="User-agent: *\nDisallow: /private")
    rendered: list[tuple[str, list[float]]] = []

    async def fake_render(self, config):
        rendered.append((config.url, list(t.pauses)))
        return FetchResult(content="<html></html>", content_type="text/html", url=config.url)

    monkeypatch.setattr(PlaywrightFetcher, "_render", fake_render)
    config = SourceConfig(
        id="test-pw", name="Test PW", url="https://spa.example.com/events",
        fetch={"method": "playwright"}, extract={"method": "llm"},
        location={"default_city": "Helsinki", "geocode": False},
        tags=[],
    )
    with _patched("playwright", site):
        result = await PlaywrightFetcher().fetch(config)
    assert result.ok
    robots = [r for r in site.seen if r.url.raw_path.decode() == "/robots.txt"]
    assert len(robots) == 1
    assert robots[0].url.host == "spa.example.com"
    assert "+ops@events.example" in robots[0].headers["User-Agent"]
    # the page load waited the Playwright delay after the robots.txt request
    assert rendered == [("https://spa.example.com/events", [pytest.approx(3.5)])]


@pytest.mark.asyncio
async def test_fetchers_send_the_configured_user_agent(
    http_config, ical_config, api_config, monkeypatch,
):
    monkeypatch.setenv("EVENTS_CONTACT", "ops@events.example")
    site = Site(pages={
        "/events": _page(),
        "/cal.ics": lambda: httpx.Response(200, text=SAMPLE_ICAL_CONTENT),
        "/v1/events/?start=today": lambda: httpx.Response(200, json={"data": []}),
    })
    with _patched("http", site):
        assert (await HttpFetcher().fetch(http_config)).ok
    with _patched("ical", site):
        assert (await IcalFetcher().fetch(ical_config)).ok
    with _patched("api", site):
        assert (await ApiFetcher().fetch(api_config)).ok
    for target in ("/events", "/cal.ics", "/v1/events/?start=today"):
        request = next(r for r in site.seen if r.url.raw_path.decode() == target)
        assert "+ops@events.example" in request.headers["User-Agent"], target


@pytest.mark.asyncio
async def test_robots_5xx_gives_robots_unreachable(http_config):
    site = Site(robots=503, pages={"/events": _page()})
    with _patched("http", site):
        result = await HttpFetcher().fetch(http_config)
    assert result.ok is False
    assert result.error.startswith("robots_unreachable")
    assert site.requested("/events") == 0


def test_robots_errors_are_their_own_category():
    assert categorize_error("Fetch failed: robots_disallowed: https://x.example/a") == "robots"
    assert categorize_error(
        "Fetch failed: robots_unreachable: https://x.example/robots.txt answered 503"
    ) == "http_5xx"
    assert "robots" not in HEALABLE_CATEGORIES


def test_robots_outage_is_an_outage_whatever_the_status():
    for status, expected in ((500, "http_5xx"), (520, "http_5xx"), (599, "http_5xx"), (429, "rate_limited")):
        category = categorize_error(
            f"Fetch failed: robots_unreachable: https://x.example/robots.txt answered {status}"
        )
        assert category == expected
        assert category not in HEALABLE_CATEGORIES
    # the host name does not decide the category
    assert categorize_error(
        "Fetch failed: robots_unreachable: https://dnsclub.example/robots.txt answered 503"
    ) == "http_5xx"


def test_a_429_inside_a_url_is_not_a_rate_limit():
    assert categorize_error(
        "Fetch failed: HTTPStatusError: Client error '404 Not Found' "
        "for url 'https://x.example/events/429'"
    ) == "http_404"
    assert categorize_error(
        "Fetch failed: HTTPStatusError: Client error '429 Too Many Requests' "
        "for url 'https://x.example/events'"
    ) == "rate_limited"
    assert categorize_error("Fetch failed: upstream said status=429") == "rate_limited"
    # no part of a URL decides: not the path, the query or the host
    for url in ("https://x.example/e,429", "https://x.example/e?page=429", "https://429.example/e",
                "https://sslclub.example/dns/timeout"):
        assert categorize_error(
            f"Fetch failed: HTTPStatusError: Client error '404 Not Found' for url '{url}'"
        ) == "http_404"


def test_failed_name_resolution_is_dns():
    assert categorize_error(
        "Fetch failed: ConnectError: [Errno -3] Temporary failure in name resolution"
    ) == "dns"


def test_chromium_name_resolution_failure_is_dns():
    category = categorize_error(
        "Fetch failed: Error: Page.goto: net::ERR_NAME_RESOLUTION_FAILED at https://x.example/e"
    )
    assert category == "dns"
    assert category not in HEALABLE_CATEGORIES


def test_chromium_connection_timeout_is_timeout():
    category = categorize_error(
        "Fetch failed: Error: Page.goto: net::ERR_CONNECTION_TIMED_OUT at https://x.example/e"
    )
    assert category == "timeout"
    assert category not in HEALABLE_CATEGORIES


@pytest.mark.asyncio
async def test_real_network_failures_keep_a_usable_category(http_config):
    def raises(exc):
        def factory():
            raise exc
        return factory

    cases = [
        (raises(httpx.ReadTimeout("")), "timeout"),
        (raises(httpx.ConnectError("All connection attempts failed")), "connection"),
        (raises(httpx.RemoteProtocolError(
            "Server disconnected without sending a response."
        )), "connection"),
        (lambda: httpx.Response(429, text="Too Many Requests"), "rate_limited"),
    ]
    for factory, expected in cases:
        site = Site(pages={"/events": factory})
        with _patched("http", site):
            result = await HttpFetcher().fetch(http_config)
        assert result.ok is False
        assert categorize_error("Fetch failed: " + result.error) == expected, result.error
    # the 429 case asked three times: one try and two retries
    assert site.requested("/events") == 3


@pytest.mark.asyncio
async def test_disallowed_later_page_ends_pagination_and_keeps_earlier_pages():
    config = SourceConfig(
        id="test-paged", name="Paged", url="https://example.com/events",
        fetch={"method": "http", "max_pages": 3, "pagination": "next_link"},
        extract={"method": "llm"},
        location={"default_city": "Helsinki", "geocode": False},
        tags=[],
    )
    site = Site(
        robots="User-agent: *\nDisallow: /archive",
        pages={
            "/events": _page('<a rel="next" href="/events?page=2">next</a>'),
            "/events?page=2": _page('<a rel="next" href="/archive/3">next</a>'),
            "/archive/3": _page("<p>old</p>"),
        },
    )
    with _patched("http", site):
        result = await HttpFetcher().fetch(config)
    assert result.ok
    assert len(result.pages) == 2
    assert site.requested("/archive/3") == 0


class _RecordingHandler(BaseHTTPRequestHandler):
    """Serves a small page on every path but robots.txt; records (path, User-Agent)."""

    seen: ClassVar[list[tuple[str, str | None]]] = []

    def do_GET(self):
        self.seen.append((self.path, self.headers.get("User-Agent")))
        if self.path == "/robots.txt":
            self.send_response(404)
            self.end_headers()
            return
        body = b"<html><body><p>Kesaleiri 15.7.2026</p></body></html>"
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


@pytest.mark.asyncio
async def test_playwright_browser_sends_the_configured_user_agent(monkeypatch):
    # Starts real Chromium: the other Playwright tests replace _render.
    monkeypatch.setenv("EVENTS_CONTACT", "ops@events.example")
    monkeypatch.setenv("EVENTS_ALLOW_PRIVATE_URLS", "1")
    _RecordingHandler.seen = []
    server = ThreadingHTTPServer(("127.0.0.1", 0), _RecordingHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        url = f"http://127.0.0.1:{server.server_port}/events"
        config = SourceConfig(
            id="test-pw", name="Test PW", url=url,
            fetch={"method": "playwright"}, extract={"method": "llm"},
            location={"default_city": "Helsinki", "geocode": False},
            tags=[],
        )
        result = await PlaywrightFetcher().fetch(config)
    finally:
        server.shutdown()
        server.server_close()
    assert result.ok, result.error
    assert "Kesaleiri" in result.content
    page_requests = [ua for path, ua in _RecordingHandler.seen if path == "/events"]
    assert page_requests == [user_agent()]
    assert "+ops@events.example" in page_requests[0]


# ---------------------------------------------------------------------------
# iCal: The Events Calendar lists at most 30 events per feed; the fetcher
# pages on with ?tribe-bar-date=<date of the last event> (checked live on
# muhos.fi and sysma.fi, ECPv6.18.4.1, on 2026-11-30)
# ---------------------------------------------------------------------------

_TEC_HEAD = """BEGIN:VCALENDAR
VERSION:2.0
PRODID:-//Seuran kunta - ECPv6.18.4.1//NONSGML v1.0//EN
CALSCALE:GREGORIAN
METHOD:PUBLISH
X-WR-CALNAME:Seuran kunta
X-ORIGINAL-URL:https://kunta.example
BEGIN:VTIMEZONE
TZID:Europe/Helsinki
BEGIN:STANDARD
TZOFFSETFROM:+0300
TZOFFSETTO:+0200
TZNAME:EET
DTSTART:20261025T010000
END:STANDARD
END:VTIMEZONE
"""


def _tec_event(i: int, day: _date) -> str:
    stamp = day.strftime("%Y%m%d")
    return (
        "BEGIN:VEVENT\n"
        f"DTSTART;TZID=Europe/Helsinki:{stamp}T180000\n"
        f"DTEND;TZID=Europe/Helsinki:{stamp}T190000\n"
        f"UID:{40000 + i}-{stamp}@kunta.example\n"
        f"SUMMARY:Tapahtuma {i}\n"
        "END:VEVENT\n"
    )


class TecSite:
    """A The Events Calendar site: `?ical=1` lists the first `page_size` events from
    today, `&tribe-bar-date=YYYY-MM-DD` the first `page_size` from that date."""

    def __init__(self, days: list[_date], robots: str | int = 404, page_size: int = 30,
                 prodid_marker: str = "ECPv6.18.4.1", fail_from_page: int | None = None):
        self.events = list(enumerate(days))
        self.robots = robots
        self.page_size = page_size
        self.prodid_marker = prodid_marker
        self.fail_from_page = fail_from_page
        self.feed_requests: list[str] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            if isinstance(self.robots, int):
                return httpx.Response(self.robots)
            return httpx.Response(200, text=self.robots)
        self.feed_requests.append(str(request.url))
        if self.fail_from_page and len(self.feed_requests) >= self.fail_from_page:
            return httpx.Response(500)
        query = _parse_qs(_urlsplit(str(request.url)).query)
        start = _date.fromisoformat(query["tribe-bar-date"][0]) if "tribe-bar-date" in query else _date.min
        listed = [(i, d) for i, d in self.events if d >= start][: self.page_size]
        body = _TEC_HEAD.replace("ECPv6.18.4.1", self.prodid_marker)
        body += "".join(_tec_event(i, d) for i, d in listed) + "END:VCALENDAR\n"
        return httpx.Response(200, text=body, headers={"content-type": "text/calendar"})


def _tec_config(max_pages: int | None = None) -> SourceConfig:
    fetch = {"method": "ical"} | ({"max_pages": max_pages} if max_pages else {})
    return SourceConfig(
        id="tec", name="TEC", url="https://kunta.example/tapahtumat/?ical=1",
        fetch=fetch, extract={"method": "ical"},
        location={"default_city": "Muhos", "geocode": False}, tags=[],
    )


def _days(n: int, per_day: int = 1) -> list[_date]:
    first = _date(2026, 12, 1)
    return [first + _timedelta(days=k // per_day) for k in range(n)]


async def _fetch_tec(site: TecSite, config: SourceConfig):
    with patch(
        "events.fetchers.ical.httpx.AsyncClient", _make_client(httpx.MockTransport(site)),
    ), capture_logs() as logs:
        result = await IcalFetcher().fetch(config)
        events = await IcalExtractor().extract(result, config)
    return result, events, logs


class TestTecPaging:
    @pytest.mark.asyncio
    async def test_feed_of_30_is_paged_by_the_date_of_its_last_event(self):
        site = TecSite(_days(75))
        result, events, _ = await _fetch_tec(site, _tec_config())
        assert result.ok, result.error
        assert sorted(e.title for e in events) == sorted(f"Tapahtuma {i}" for i in range(75))
        assert site.feed_requests == [
            "https://kunta.example/tapahtumat/?ical=1",
            "https://kunta.example/tapahtumat/?ical=1&tribe-bar-date=2026-12-30",
            "https://kunta.example/tapahtumat/?ical=1&tribe-bar-date=2027-01-28",
        ]

    @pytest.mark.asyncio
    async def test_max_pages_bounds_the_paging(self):
        site = TecSite(_days(200))
        _, events, _ = await _fetch_tec(site, _tec_config(max_pages=2))
        assert len(site.feed_requests) == 2
        assert len(events) == 59  # 30, then 29 new (the last day of page 1 comes again)

    @pytest.mark.asyncio
    async def test_short_feed_is_fetched_once_and_left_as_it_came(self):
        site = TecSite(_days(29))
        result, events, _ = await _fetch_tec(site, _tec_config())
        assert len(site.feed_requests) == 1
        assert len(events) == 29
        assert result.content.startswith("BEGIN:VCALENDAR\nVERSION:2.0\nPRODID:-//Seuran kunta")

    @pytest.mark.asyncio
    async def test_feed_of_another_producer_is_not_paged(self):
        site = TecSite(_days(60), prodid_marker="Google Inc")
        _, events, _ = await _fetch_tec(site, _tec_config())
        assert len(site.feed_requests) == 1
        assert len(events) == 30

    @pytest.mark.asyncio
    async def test_page_that_brings_nothing_new_ends_the_paging(self):
        # 70 events on one day: the window from that day lists the same 30, and
        # asking for that day again would not move on.
        site = TecSite(_days(70, per_day=70))
        _, events, _ = await _fetch_tec(site, _tec_config())
        assert site.feed_requests == [
            "https://kunta.example/tapahtumat/?ical=1",
            "https://kunta.example/tapahtumat/?ical=1&tribe-bar-date=2026-12-01",
        ]
        assert len(events) == 30

    @pytest.mark.asyncio
    async def test_later_page_refused_by_robots_keeps_the_first(self):
        site = TecSite(_days(75), robots="User-agent: *\nDisallow: /*?tribe-bar-date=\nDisallow: /*&tribe-bar-date=\n")
        result, events, logs = await _fetch_tec(site, _tec_config())
        assert result.ok, result.error
        assert len(events) == 30
        assert site.feed_requests == ["https://kunta.example/tapahtumat/?ical=1"]
        assert "ical_page_stopped" in [e["event"] for e in logs]

    @pytest.mark.asyncio
    async def test_later_page_that_fails_keeps_the_pages_before_it(self):
        site = TecSite(_days(75), fail_from_page=3)
        result, events, logs = await _fetch_tec(site, _tec_config())
        assert result.ok, result.error
        assert len(events) == 59
        assert "ical_page_stopped" in [e["event"] for e in logs]

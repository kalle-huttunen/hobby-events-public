"""Tests for the discovery pipeline — prober, onboarder, classifier."""

from __future__ import annotations

import asyncio
from itertools import pairwise
from unittest.mock import AsyncMock, MagicMock, patch

import httpx2
import pytest
from anthropic import AuthenticationError, InternalServerError, RateLimitError
from anthropic.types import Message, TextBlock, Usage

from events.discovery.classifier import EventPageClassifier
from events.discovery.models import (
    CandidateStatus,
    ClassificationResult,
    SeedSource,
    URLCandidate,
)
from events.discovery.onboarder import SourceOnboarder
from events.discovery.orchestrator import DiscoveryOrchestrator
from events.discovery.prober import ProbeResult, SiteProber
from events.fetchers.gate import gate

# ---------------------------------------------------------------------------
# Sample HTML fixtures
# ---------------------------------------------------------------------------

HTML_WITH_ICAL = """
<html><body>
<h1>Events</h1>
<a href="/tapahtumat/?ical=1">Subscribe to calendar</a>
<p>Next event: 15.6.2026 Summer Camp</p>
<p>Also: 20.7.2026 Tournament</p>
</body></html>
"""

HTML_WITH_DATES = """
<html><body>
<article class="event-item">
  <h2>Summer Camp 2026</h2>
  <p>Date: 15.6.2026 - 17.6.2026</p>
  <p>Location: Helsinki</p>
</article>
<article class="event-item">
  <h2>Autumn Tournament</h2>
  <p>Date: 2026-09-20</p>
  <p>Location: Turku</p>
</article>
</body></html>
"""

HTML_NO_EVENTS = """
<html><body>
<h1>Welcome to our club</h1>
<p>We offer training on Mondays and Wednesdays.</p>
<nav><a href="/about">About</a></nav>
</body></html>
"""

HTML_WITH_RSS_FAKE_ICAL = """
<html><body>
<h1>News</h1>
<a href="/comments/feed/">RSS Feed</a>
<a href="/feed/rss">News RSS</a>
<p>Event on 15.4.2026</p>
<p>Event on 20.5.2026</p>
</body></html>
"""

HTML_WORDPRESS = """
<html><body>
<div class="wp-content">
  <article>Event 15.6.2026</article>
  <article>Event 20.7.2026</article>
</div>
</body></html>
"""

HTML_EVENTZ_PLATFORM = """
<html><body>
<script src="https://backend.ver5.eventz.today/api/script.js"></script>
<div>Events loading...</div>
</body></html>
"""

VALID_ICAL = """BEGIN:VCALENDAR
VERSION:2.0
BEGIN:VEVENT
DTSTART:20260715T180000Z
SUMMARY:Test Event
END:VEVENT
END:VCALENDAR
"""


# ---------------------------------------------------------------------------
# Prober tests
# ---------------------------------------------------------------------------

class TestSiteProber:
    @pytest.mark.asyncio
    async def test_detect_ical_feed(self):
        prober = SiteProber()

        async def mock_get(url, **kwargs):
            resp = MagicMock()
            if "ical=1" in url:
                resp.text = VALID_ICAL
                resp.status_code = 200
            else:
                resp.text = HTML_WITH_ICAL
                resp.status_code = 200
            resp.url = url
            return resp

        with patch("events.discovery.prober.httpx.AsyncClient") as mock_client:
            instance = AsyncMock()
            instance.get = mock_get
            instance.__aenter__ = AsyncMock(return_value=instance)
            instance.__aexit__ = AsyncMock(return_value=False)
            mock_client.return_value = instance

            result = await prober.probe("https://example.com/events")

        assert result.reachable
        assert result.ical_url is not None
        assert "ical=1" in result.ical_url
        assert result.best_method == "ical"

    @pytest.mark.asyncio
    async def test_detect_dates_on_page(self):
        prober = SiteProber()

        async def mock_get(url, **kwargs):
            resp = MagicMock()
            resp.text = HTML_WITH_DATES
            resp.status_code = 200
            resp.url = url
            return resp

        with patch("events.discovery.prober.httpx.AsyncClient") as mock_client:
            instance = AsyncMock()
            instance.get = mock_get
            instance.__aenter__ = AsyncMock(return_value=instance)
            instance.__aexit__ = AsyncMock(return_value=False)
            mock_client.return_value = instance

            result = await prober.probe("https://example.com/tapahtumat")

        assert result.reachable
        assert result.date_count >= 2
        assert result.best_method == "http_with_dates"

    @pytest.mark.asyncio
    async def test_no_events_page(self):
        prober = SiteProber()

        async def mock_get(url, **kwargs):
            resp = MagicMock()
            resp.text = HTML_NO_EVENTS
            resp.status_code = 200
            resp.url = url
            return resp

        with patch("events.discovery.prober.httpx.AsyncClient") as mock_client:
            instance = AsyncMock()
            instance.get = mock_get
            instance.__aenter__ = AsyncMock(return_value=instance)
            instance.__aexit__ = AsyncMock(return_value=False)
            mock_client.return_value = instance

            result = await prober.probe("https://example.com/")

        assert result.reachable
        assert result.date_count == 0
        assert result.best_method == "unknown"

    @pytest.mark.asyncio
    async def test_detect_eventz_platform(self):
        prober = SiteProber()

        async def mock_get(url, **kwargs):
            resp = MagicMock()
            resp.text = HTML_EVENTZ_PLATFORM
            resp.status_code = 200
            resp.url = url
            return resp

        with patch("events.discovery.prober.httpx.AsyncClient") as mock_client:
            instance = AsyncMock()
            instance.get = mock_get
            instance.__aenter__ = AsyncMock(return_value=instance)
            instance.__aexit__ = AsyncMock(return_value=False)
            mock_client.return_value = instance

            result = await prober.probe("https://tapahtumat.example.fi/")

        assert result.platform == "eventz"

    @pytest.mark.asyncio
    async def test_detect_wordpress(self):
        prober = SiteProber()

        async def mock_get(url, **kwargs):
            resp = MagicMock()
            resp.text = HTML_WORDPRESS
            resp.status_code = 200
            resp.url = url
            return resp

        with patch("events.discovery.prober.httpx.AsyncClient") as mock_client:
            instance = AsyncMock()
            instance.get = mock_get
            instance.__aenter__ = AsyncMock(return_value=instance)
            instance.__aexit__ = AsyncMock(return_value=False)
            mock_client.return_value = instance

            result = await prober.probe("https://example.com/events")

        assert result.platform == "wordpress"

    @pytest.mark.asyncio
    async def test_unreachable_site(self):
        prober = SiteProber()

        async def mock_get(url, **kwargs):
            resp = MagicMock()
            resp.status_code = 404
            resp.url = url
            return resp

        with patch("events.discovery.prober.httpx.AsyncClient") as mock_client:
            instance = AsyncMock()
            instance.get = mock_get
            instance.__aenter__ = AsyncMock(return_value=instance)
            instance.__aexit__ = AsyncMock(return_value=False)
            mock_client.return_value = instance

            result = await prober.probe("https://dead.example.com/")

        assert not result.reachable

    def test_generate_hint_from_url(self):
        prober = SiteProber()
        assert "news" in prober._generate_hint("https://example.com/ajankohtaista/", "sports").lower()
        assert "calendar" in prober._generate_hint("https://example.com/kalenteri/").lower()
        assert "events" in prober._generate_hint("https://example.com/tapahtumat/").lower()

    def test_find_css_selector(self):
        prober = SiteProber()
        selector = prober._find_css_selector(HTML_WITH_DATES)
        assert selector is not None  # Should find "article" or similar


# ---------------------------------------------------------------------------
# Onboarder tests
# ---------------------------------------------------------------------------

class TestOnboarder:
    def test_fix_classification_filters_rss(self):
        onboarder = SourceOnboarder()
        candidate = URLCandidate(
            url="https://example.com",
            seed_source=SeedSource.FEDERATION,
        )
        classification = ClassificationResult(
            has_events=True,
            event_url="https://example.com/comments/feed/",
            has_ical=True,
            ical_url="https://example.com/comments/feed/",
        )

        fixed = onboarder._fix_classification(candidate, classification)

        assert fixed.event_url == "https://example.com"  # Reverted to candidate URL
        assert fixed.has_ical is False  # Fake iCal filtered
        assert fixed.ical_url is None

    def test_build_config_ical(self):
        onboarder = SourceOnboarder()
        candidate = URLCandidate(
            url="https://example.com",
            name="Test Club",
            seed_source=SeedSource.FEDERATION,
            category_hint="sports",
        )
        probe = ProbeResult(
            reachable=True,
            ical_url="https://example.com/events/?ical=1",
            best_method="ical",
        )

        config = onboarder._build_config(candidate, probe, "https://example.com/events/")

        assert config["fetch"]["method"] == "ical"
        assert config["extract"]["method"] == "ical"
        assert config["url"] == "https://example.com/events/?ical=1"

    def test_build_config_http_smart(self):
        onboarder = SourceOnboarder()
        candidate = URLCandidate(
            url="https://example.com",
            name="Test Club",
            seed_source=SeedSource.LIPAS,
            category_hint="martial_arts",
        )
        probe = ProbeResult(
            reachable=True,
            best_method="http_with_dates",
            css_selector="article",
            hint="This is a martial_arts organization. Events listing page.",
        )

        config = onboarder._build_config(candidate, probe, "https://example.com/tapahtumat/")

        assert config["fetch"]["method"] == "http"
        assert config["extract"]["method"] == "smart"
        assert config["extract"]["css_selector"] == "article"
        assert "martial_arts" in config["extract"]["hint"]

    def test_infer_tags(self):
        onboarder = SourceOnboarder()
        candidate = URLCandidate(
            url="https://example.com",
            seed_source=SeedSource.LIPAS,
            category_hint="dance",
        )

        tags = onboarder._infer_tags(candidate)

        assert "dance" in tags
        assert "seed_lipas" in tags


# ---------------------------------------------------------------------------
# Classifier: pacing of the Claude calls
# ---------------------------------------------------------------------------

class VirtualTime:
    """A clock for concurrent callers: sleeps that overlap end together, as in real time."""

    def __init__(self) -> None:
        self.now = 1000.0

    def clock(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        wake = self.now + seconds
        for _ in range(3):
            await asyncio.sleep(0)
        self.now = max(self.now, wake)


def _answer(value: str) -> Message:
    return Message(
        id="msg_test", type="message", role="assistant", model="claude-haiku-5-5",
        content=[TextBlock(type="text", text=value)], stop_reason="end_turn",
        usage=Usage(input_tokens=100, output_tokens=20),
    )


def _candidates(n: int) -> list[URLCandidate]:
    return [URLCandidate(url=f"https://club{i}.example/", seed_source=SeedSource.MANUAL) for i in range(n)]


async def _classify_and_time(monkeypatch, llm, count: int = 4) -> list[float]:
    """Classify `count` sites at concurrency 5; the virtual time each Claude call started."""
    t = VirtualTime()
    monkeypatch.setattr(gate, "clock", t.clock)
    monkeypatch.setattr(gate, "sleep", t.sleep)
    started: list[float] = []

    async def create(**_kwargs):
        started.append(t.now)
        return await llm()

    client = MagicMock()
    client.messages.create = AsyncMock(side_effect=create)
    page = ("URL: https://club.example/\nHeadings: Tapahtumat", [], None)
    with (
        patch("events.discovery.classifier.AsyncAnthropic", return_value=client),
        patch.object(EventPageClassifier, "_fetch_and_scan", AsyncMock(return_value=page)),
    ):
        await EventPageClassifier().classify_batch(_candidates(count), concurrency=5)
    return started


async def _has_events() -> Message:
    return _answer('{"has_events": true, "confidence": 0.9}')


@pytest.mark.asyncio
async def test_classification_calls_start_one_second_apart_by_default(monkeypatch):
    monkeypatch.delenv("EVENTS_CLASSIFIER_MIN_DELAY", raising=False)
    started = await _classify_and_time(monkeypatch, _has_events)
    assert [b - a for a, b in pairwise(started)] == [1.0, 1.0, 1.0]


@pytest.mark.asyncio
async def test_classification_spacing_is_read_from_environment(monkeypatch):
    monkeypatch.setenv("EVENTS_CLASSIFIER_MIN_DELAY", "2.5")
    started = await _classify_and_time(monkeypatch, _has_events)
    assert [b - a for a, b in pairwise(started)] == [2.5, 2.5, 2.5]
    monkeypatch.setenv("EVENTS_CLASSIFIER_MIN_DELAY", "0")
    started = await _classify_and_time(monkeypatch, _has_events)
    assert len(set(started)) == 1


def _rate_limited() -> RateLimitError:
    request = httpx2.Request("POST", "https://api.anthropic.com/v1/messages")
    body = {"type": "error", "error": {"type": "rate_limit_error", "message": "slow down"}}
    return RateLimitError(
        "Error code: 429 - slow down", response=httpx2.Response(429, request=request), body=body,
    )


@pytest.mark.asyncio
async def test_site_whose_classification_call_fails_stays_new(monkeypatch, tmp_path):
    # A 429 that outlasts the SDK's retries says nothing about the site: it must
    # be classified on the next run, not stored as no_events (never retried).
    calls = 0

    async def flaky(**_kwargs):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise _rate_limited()
        return await _has_events()

    client = MagicMock()
    client.messages.create = AsyncMock(side_effect=flaky)
    page = ("URL: https://club.example/\nHeadings: Tapahtumat", [], None)
    with (
        patch("events.discovery.classifier.AsyncAnthropic", return_value=client),
        patch.object(EventPageClassifier, "_fetch_and_scan", AsyncMock(return_value=page)),
    ):
        orch = DiscoveryOrchestrator(config_dir=tmp_path / "sources", state_file=tmp_path / "state.json")
        orch.add_urls(["https://a.example/", "https://b.example/", "https://c.example/"])
        has_events, no_events = await orch.classify_new(concurrency=1)
    assert (has_events, no_events) == (2, 0)
    statuses = {c.url: c.status for c in orch._candidates.values()}
    assert statuses["https://b.example/"] == CandidateStatus.NEW
    assert list(statuses.values()).count(CandidateStatus.HAS_EVENTS) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("href", ["webcal://club.example/feed", "webcals://club.example/feed"])
async def test_webcal_and_webcals_links_are_found_as_ical_feeds(href):
    import httpx

    page = f'<html><body><h1>Seura</h1><a href="{href}">Tilaa kalenteri</a></body></html>'

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return httpx.Response(404)
        return httpx.Response(200, text=page)

    real_client = httpx.AsyncClient
    with (
        patch("events.discovery.classifier.AsyncAnthropic"),
        patch(
            "events.discovery.classifier.httpx.AsyncClient",
            lambda **kw: real_client(transport=httpx.MockTransport(handler), **kw),
        ),
    ):
        _content, _links, found_ical = await EventPageClassifier()._fetch_and_scan("https://club.example/")
    assert found_ical == href


@pytest.mark.asyncio
@pytest.mark.parametrize("answer", [
    "This site lists club events.",       # not JSON
    '["https://b.example/events"]',        # JSON, not an object
    '{"has_events": "maybe"}',             # an object the result model refuses
])
async def test_site_whose_classifier_answer_cannot_be_read_stays_new(tmp_path, answer):
    # An answer that cannot be read says nothing about the site. Stored as
    # no_events it would never be classified again (only `new` sites are).
    calls = 0

    async def answers(**_kwargs):
        nonlocal calls
        calls += 1
        return _answer(answer) if calls == 2 else await _has_events()

    client = MagicMock()
    client.messages.create = AsyncMock(side_effect=answers)
    page = ("URL: https://club.example/\nHeadings: Tapahtumat", [], None)
    with (
        patch("events.discovery.classifier.AsyncAnthropic", return_value=client),
        patch.object(EventPageClassifier, "_fetch_and_scan", AsyncMock(return_value=page)),
    ):
        orch = DiscoveryOrchestrator(config_dir=tmp_path / "sources", state_file=tmp_path / "state.json")
        orch.add_urls(["https://a.example/", "https://b.example/", "https://c.example/"])
        has_events, no_events = await orch.classify_new(concurrency=1)
    assert (has_events, no_events) == (2, 0)
    statuses = {c.url: c.status for c in orch._candidates.values()}
    assert statuses["https://b.example/"] == CandidateStatus.NEW


# ---------------------------------------------------------------------------
# Classifier: failed attempts are bounded per site and per run
# ---------------------------------------------------------------------------

def _api_error(cls, status: int, kind: str):
    request = httpx2.Request("POST", "https://api.anthropic.com/v1/messages")
    body = {"type": "error", "error": {"type": kind, "message": kind}}
    return cls(f"Error code: {status} - {kind}", response=httpx2.Response(status, request=request), body=body)


_PAGE = ("URL: https://club.example/\nHeadings: Tapahtumat", [], None)


async def _classify_run(tmp_path, monkeypatch, create, urls, concurrency=1):
    """One `discover classify` run over the state file in tmp_path; returns the
    orchestrator and the URLs Claude was called for (virtual clock)."""
    t = VirtualTime()
    monkeypatch.setattr(gate, "clock", t.clock)
    monkeypatch.setattr(gate, "sleep", t.sleep)
    called: list[str] = []

    async def recording_create(**kwargs):
        called.append(kwargs["messages"][0]["content"].split("\n", 1)[0])
        return await create(**kwargs)

    client = MagicMock()
    client.messages.create = AsyncMock(side_effect=recording_create)

    async def page_of(url):
        return (f"URL: {url}\nHeadings: Tapahtumat", [], None)

    with (
        patch("events.discovery.classifier.AsyncAnthropic", return_value=client),
        patch.object(EventPageClassifier, "_fetch_and_scan", AsyncMock(side_effect=page_of)),
    ):
        orch = DiscoveryOrchestrator(config_dir=tmp_path / "sources", state_file=tmp_path / "state.json")
        orch.add_urls(urls)
        await orch.classify_new(concurrency=concurrency)
    return orch, [c.removeprefix("URL: ") for c in called]


@pytest.mark.asyncio
async def test_site_whose_classification_keeps_failing_is_given_up_after_the_cap(tmp_path, monkeypatch):
    # Without a cap a site whose call fails (or whose answer cannot be read)
    # stays `new` and costs a paid call on every run for ever.
    monkeypatch.delenv("EVENTS_CLASSIFY_MAX_ATTEMPTS", raising=False)
    url = "https://flaky.example/"

    async def overloaded(**_kwargs):
        raise _api_error(InternalServerError, 529, "overloaded_error")

    for run in range(1, 4):
        orch, called = await _classify_run(tmp_path, monkeypatch, overloaded, [url])
        candidate = orch._candidates[url]
        assert called == [url]
        assert candidate.classify_attempts == run
        assert "InternalServerError" in candidate.classify_error
    assert candidate.status == CandidateStatus.CLASSIFY_FAILED  # not no_events

    # The fourth run leaves it alone.
    orch, called = await _classify_run(tmp_path, monkeypatch, overloaded, [url])
    assert called == []
    assert orch.get_status_counts() == {"classify_failed": 1}

    # An operator puts it back; the saved state keeps that.
    assert orch.reset_classify_failed() == 1
    orch, called = await _classify_run(tmp_path, monkeypatch, _ok, [url])
    assert called == [url]
    assert orch._candidates[url].status == CandidateStatus.HAS_EVENTS
    assert orch._candidates[url].classify_error == ""


async def _ok(**_kwargs):
    return await _has_events()


@pytest.mark.asyncio
async def test_cap_is_read_from_environment(tmp_path, monkeypatch):
    monkeypatch.setenv("EVENTS_CLASSIFY_MAX_ATTEMPTS", "1")

    async def prose(**_kwargs):
        return _answer("This club has events.")

    orch, _ = await _classify_run(tmp_path, monkeypatch, prose, ["https://a.example/"])
    assert orch._candidates["https://a.example/"].status == CandidateStatus.CLASSIFY_FAILED


@pytest.mark.asyncio
@pytest.mark.parametrize("concurrency", [1, 5])
async def test_authentication_error_stops_the_run_and_costs_no_site_an_attempt(
    tmp_path, monkeypatch, concurrency,
):
    urls = [f"https://club{i}.example/" for i in range(6)]

    async def bad_key(**_kwargs):
        raise _api_error(AuthenticationError, 401, "authentication_error")

    orch, called = await _classify_run(tmp_path, monkeypatch, bad_key, urls, concurrency)
    assert len(called) == 1
    assert orch.classify_stopped and "AuthenticationError" in orch.classify_stopped
    assert [(c.status, c.classify_attempts) for c in orch._candidates.values()] == [
        (CandidateStatus.NEW, 0)
    ] * 6


@pytest.mark.asyncio
async def test_consecutive_call_failures_stop_the_run(tmp_path, monkeypatch):
    monkeypatch.delenv("EVENTS_CLASSIFIER_STOP_AFTER", raising=False)
    urls = [f"https://club{i}.example/" for i in range(6)]

    async def down(**_kwargs):
        raise _api_error(InternalServerError, 500, "api_error")

    orch, called = await _classify_run(tmp_path, monkeypatch, down, urls)
    assert called == urls[:3]
    assert "3 failed calls in a row" in orch.classify_stopped
    attempts = [orch._candidates[u].classify_attempts for u in urls]
    assert attempts == [1, 1, 1, 0, 0, 0]
    assert orch.classify_failures == 3


@pytest.mark.asyncio
async def test_a_good_call_resets_the_run_stop_count(tmp_path, monkeypatch):
    monkeypatch.delenv("EVENTS_CLASSIFIER_STOP_AFTER", raising=False)
    urls = [f"https://club{i}.example/" for i in range(6)]
    calls = 0

    async def every_third_ok(**_kwargs):
        nonlocal calls
        calls += 1
        if calls % 3:
            raise _api_error(InternalServerError, 500, "api_error")
        return await _has_events()

    orch, called = await _classify_run(tmp_path, monkeypatch, every_third_ok, urls)
    assert called == urls
    assert orch.classify_stopped is None


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["503", "connect"])
async def test_page_that_cannot_be_fetched_is_a_failed_attempt_not_no_events(tmp_path, fault):
    # One passing outage of the site must not store it as no_events for good.
    import httpx

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return httpx.Response(404)
        if fault == "connect":
            raise httpx.ConnectError("connection refused", request=request)
        return httpx.Response(503)

    llm = MagicMock()
    llm.messages.create = AsyncMock(side_effect=AssertionError("LLM must not be called"))
    real_client = httpx.AsyncClient
    with (
        patch("events.discovery.classifier.AsyncAnthropic", return_value=llm),
        patch(
            "events.discovery.classifier.httpx.AsyncClient",
            lambda **kw: real_client(transport=httpx.MockTransport(handler), **kw),
        ),
    ):
        orch = DiscoveryOrchestrator(config_dir=tmp_path / "sources", state_file=tmp_path / "state.json")
        orch.add_urls(["https://down.example/"])
        assert await orch.classify_new() == (0, 0)
    candidate = orch._candidates["https://down.example/"]
    assert (candidate.status, candidate.classify_attempts) == (CandidateStatus.NEW, 1)
    llm.messages.create.assert_not_called()


def test_state_file_from_before_the_attempt_count_loads(tmp_path):
    import json

    state = tmp_path / "state.json"
    state.write_text(json.dumps({"candidates": [
        {"url": "https://old.example/", "seed_source": "manual", "status": "new"},
        {"url": "https://gone.example/", "seed_source": "lipas", "status": "no_events"},
    ]}))
    orch = DiscoveryOrchestrator(config_dir=tmp_path / "sources", state_file=state)
    old = orch._candidates["https://old.example/"]
    assert (old.status, old.classify_attempts, old.classify_error) == (CandidateStatus.NEW, 0, "")
    assert orch.get_status_counts() == {"new": 1, "no_events": 1}

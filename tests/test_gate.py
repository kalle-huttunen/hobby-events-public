"""Tests for the request gate: robots.txt, per-host spacing and retries."""

from __future__ import annotations

import asyncio

import httpx
import pytest

from events import config
from events.fetchers.gate import FetchGate, RobotsDisallowed, RobotsUnreachable


class FakeTime:
    """A clock that only moves when the gate sleeps, and records every pause."""

    def __init__(self) -> None:
        self.now = 1000.0
        self.pauses: list[float] = []

    def clock(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.pauses.append(seconds)
        self.now += seconds


class VirtualTime:
    """A clock for concurrent callers: sleeps that overlap end together, as in real time."""

    def __init__(self) -> None:
        self.now = 1000.0

    def clock(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        wake = self.now + seconds
        # Let the other tasks run up to their own sleep before time moves.
        for _ in range(3):
            await asyncio.sleep(0)
        self.now = max(self.now, wake)


def make_gate(t: FakeTime | VirtualTime, *, min_delay: float = 0.0, retries: int = 2) -> FetchGate:
    return FetchGate(min_delay=min_delay, retries=retries, sleep=t.sleep, clock=t.clock)


class Site:
    """MockTransport handler: robots.txt text or status, page answers, and a request log."""

    def __init__(self, robots: str | int = 404, pages: list | None = None) -> None:
        self.robots = robots
        self.pages = list(pages or [])
        self.seen: list[tuple[str, str]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.seen.append((request.method, request.url.path))
        if request.url.path == "/robots.txt":
            if isinstance(self.robots, int):
                return httpx.Response(self.robots)
            return httpx.Response(200, text=self.robots)
        if self.pages:
            answer = self.pages.pop(0) if len(self.pages) > 1 else self.pages[0]
            if isinstance(answer, Exception):
                raise answer
            return answer
        return httpx.Response(200, text="ok")

    def paths(self, path: str) -> int:
        return sum(1 for _, p in self.seen if p == path)


def client_for(handler) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


@pytest.mark.asyncio
async def test_allowed_url_is_fetched():
    t = FakeTime()
    site = Site(robots="User-agent: *\nDisallow: /private")
    async with client_for(site) as client:
        resp = await make_gate(t).get(client, "https://a.example/events")
    assert resp.status_code == 200
    assert site.paths("/events") == 1


@pytest.mark.asyncio
async def test_disallowed_url_raises_and_is_never_requested():
    t = FakeTime()
    site = Site(robots="User-agent: *\nDisallow: /private")
    async with client_for(site) as client:
        with pytest.raises(RobotsDisallowed) as exc:
            await make_gate(t).get(client, "https://a.example/private/x")
    assert str(exc.value) == "robots_disallowed: https://a.example/private/x"
    assert site.paths("/private/x") == 0
    assert site.paths("/robots.txt") == 1


@pytest.mark.asyncio
async def test_robots_404_means_allowed():
    t = FakeTime()
    site = Site(robots=404)
    async with client_for(site) as client:
        resp = await make_gate(t).get(client, "https://a.example/anything")
    assert resp.status_code == 200
    assert site.paths("/anything") == 1


@pytest.mark.asyncio
async def test_robots_500_raises_unreachable_and_page_is_not_requested():
    t = FakeTime()
    site = Site(robots=500)
    gate = make_gate(t)
    async with client_for(site) as client:
        with pytest.raises(RobotsUnreachable) as exc:
            await gate.get(client, "https://a.example/events")
        assert str(exc.value) == (
            "robots_unreachable: https://a.example/robots.txt answered 500"
        )
        assert site.paths("/events") == 0
        assert site.paths("/robots.txt") == 3  # one try plus two retries
        # Nothing was stored: the next caller asks again.
        with pytest.raises(RobotsUnreachable):
            await gate.get(client, "https://a.example/events")
    assert site.paths("/robots.txt") == 6


@pytest.mark.asyncio
async def test_robots_429_raises_unreachable_and_is_not_stored_as_allowed():
    t = FakeTime()
    site = Site(robots=429)
    gate = make_gate(t)
    async with client_for(site) as client:
        with pytest.raises(RobotsUnreachable) as exc:
            await gate.get(client, "https://a.example/events")
        assert str(exc.value) == (
            "robots_unreachable: https://a.example/robots.txt answered 429"
        )
        assert site.paths("/events") == 0
        # Nothing was stored: once robots.txt answers, its rules apply.
        site.robots = "User-agent: *\nDisallow: /events"
        with pytest.raises(RobotsDisallowed):
            await gate.get(client, "https://a.example/events")
    assert site.paths("/events") == 0


@pytest.mark.asyncio
async def test_robots_request_sends_the_user_agent(monkeypatch):
    monkeypatch.setenv("EVENTS_CONTACT", "ops@events.example")
    t = FakeTime()
    agents: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            agents.append(request.headers["User-Agent"])
        return httpx.Response(200, text="")

    async with client_for(handler) as client:
        await make_gate(t).get(client, "https://a.example/events")
    assert agents == ["HobbyEventsFI/0.1 (hobby event aggregator; +ops@events.example)"]


@pytest.mark.asyncio
async def test_robots_network_error_propagates_unchanged():
    t = FakeTime()

    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("All connection attempts failed", request=request)

    async with client_for(handler) as client:
        with pytest.raises(httpx.ConnectError, match="All connection attempts failed"):
            await make_gate(t).get(client, "https://down.example/events")


@pytest.mark.asyncio
async def test_robots_is_fetched_once_per_host():
    t = FakeTime()
    site = Site(robots="User-agent: *\nDisallow:")
    gate = make_gate(t)
    async with client_for(site) as client:
        await gate.get(client, "https://a.example/one")
        await gate.get(client, "https://a.example/two")
    assert site.paths("/robots.txt") == 1
    assert site.paths("/one") == 1 and site.paths("/two") == 1


@pytest.mark.asyncio
async def test_concurrent_first_requests_fetch_robots_once():
    t = FakeTime()
    site = Site(robots="User-agent: *\nDisallow:")

    async def slow_handler(request: httpx.Request) -> httpx.Response:
        # Yield to the loop several times so the other callers reach the gate meanwhile.
        for _ in range(5):
            await asyncio.sleep(0)
        return site(request)

    gate = make_gate(t)
    async with client_for(slow_handler) as client:
        results = await asyncio.gather(
            *(gate.get(client, f"https://new.example/p{i}") for i in range(3))
        )
    assert [r.status_code for r in results] == [200, 200, 200]
    assert site.paths("/robots.txt") == 1


@pytest.mark.asyncio
async def test_same_host_requests_are_spaced():
    t = FakeTime()
    site = Site(robots=404)
    gate = make_gate(t, min_delay=1.0)
    async with client_for(site) as client:
        await gate.get(client, "https://a.example/one")
        t.pauses.clear()
        await gate.get(client, "https://a.example/two")
    assert t.pauses == [pytest.approx(1.0)]


@pytest.mark.asyncio
async def test_concurrent_same_host_requests_are_spaced():
    t = VirtualTime()
    sent_at: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent_at.append(t.now)
        return httpx.Response(200, text="ok")

    gate = make_gate(t, min_delay=1.0)
    async with client_for(handler) as client:
        await asyncio.gather(
            *(gate.get(client, f"https://a.example/p{i}", check_robots=False) for i in range(3))
        )
    assert sorted(sent_at) == [1000.0, 1001.0, 1002.0]


def test_locks_are_renewed_for_a_new_event_loop():
    t = VirtualTime()
    gate = make_gate(t, min_delay=1.0)
    served: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        served.append(request.url.path)
        return httpx.Response(200, text="ok")

    async def burst() -> None:
        # Three callers at once: two of them wait on the host's pacing lock,
        # which ties that lock to the running loop.
        async with client_for(handler) as client:
            await asyncio.gather(
                *(gate.get(client, f"https://a.example/p{i}", check_robots=False) for i in range(3))
            )

    asyncio.run(burst())
    asyncio.run(burst())  # a lock kept from the first loop raises RuntimeError here
    assert len(served) == 6


@pytest.mark.asyncio
async def test_different_hosts_do_not_wait_for_each_other():
    t = FakeTime()
    site = Site(robots=404)
    gate = make_gate(t, min_delay=1.0)
    async with client_for(site) as client:
        await gate.get(client, "https://a.example/one", check_robots=False)
        await gate.get(client, "https://b.example/one", check_robots=False)
    assert t.pauses == []


@pytest.mark.asyncio
async def test_5xx_is_retried_then_returned():
    t = FakeTime()
    site = Site(
        robots=404,
        pages=[httpx.Response(503), httpx.Response(503), httpx.Response(200, text="fine")],
    )
    async with client_for(site) as client:
        resp = await make_gate(t, retries=2).get(client, "https://a.example/events")
    assert resp.status_code == 200
    assert site.paths("/events") == 3
    assert t.pauses == [1.0, 2.0]


@pytest.mark.asyncio
async def test_429_waits_for_retry_after_capped():
    t = FakeTime()
    site = Site(
        robots=404,
        pages=[httpx.Response(429, headers={"Retry-After": "120"}), httpx.Response(200)],
    )
    async with client_for(site) as client:
        resp = await make_gate(t).get(client, "https://a.example/events")
    assert resp.status_code == 200
    assert t.pauses == [30.0]


@pytest.mark.asyncio
async def test_retry_after_that_is_not_a_finite_number_uses_the_default_pause():
    t = FakeTime()
    site = Site(
        robots=404,
        pages=[httpx.Response(429, headers={"Retry-After": "nan"}), httpx.Response(200)],
    )
    async with client_for(site) as client:
        resp = await make_gate(t).get(client, "https://a.example/events")
    assert resp.status_code == 200
    assert t.pauses == [1.0]


@pytest.mark.asyncio
async def test_429_holds_back_every_request_to_that_host():
    t = FakeTime()
    site = Site(robots=404)
    answers = {"/limited": httpx.Response(429, headers={"Retry-After": "10"})}

    def handler(request: httpx.Request) -> httpx.Response:
        return answers.get(request.url.path) or site(request)

    gate = make_gate(t, retries=0)
    async with client_for(handler) as client:
        resp = await gate.get(client, "https://a.example/limited", check_robots=False)
        assert resp.status_code == 429
        assert t.pauses == []  # no tries left, so the caller itself does not wait
        await gate.get(client, "https://b.example/other", check_robots=False)
        assert t.pauses == []  # another host is not held
        await gate.get(client, "https://a.example/other", check_robots=False)
    assert t.pauses == [10.0]


@pytest.mark.asyncio
async def test_429_hold_also_delays_a_head_request():
    t = FakeTime()
    site = Site(robots=404)
    answers = {"/limited": httpx.Response(429, headers={"Retry-After": "10"})}

    def handler(request: httpx.Request) -> httpx.Response:
        return answers.get(request.url.path) or site(request)

    gate = make_gate(t, retries=0)
    async with client_for(handler) as client:
        await gate.get(client, "https://a.example/limited", check_robots=False)
        assert t.pauses == []
        resp = await gate.head(client, "https://a.example/other", check_robots=False)
    assert resp.status_code == 200
    assert ("HEAD", "/other") in site.seen
    assert t.pauses == [10.0]


@pytest.mark.asyncio
async def test_429_hold_also_delays_the_robots_fetch():
    t = FakeTime()
    site = Site(robots=404)
    answers = {"/limited": httpx.Response(429, headers={"Retry-After": "10"})}

    def handler(request: httpx.Request) -> httpx.Response:
        return answers.get(request.url.path) or site(request)

    gate = make_gate(t, retries=0)
    async with client_for(handler) as client:
        await gate.get(client, "https://a.example/limited", check_robots=False)
        assert t.pauses == []
        await gate.check_robots(client, "https://a.example/events")
    assert site.paths("/robots.txt") == 1
    assert t.pauses == [10.0]


@pytest.mark.asyncio
async def test_a_shorter_retry_after_does_not_cut_a_running_hold():
    t = FakeTime()

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/long":
            return httpx.Response(429, headers={"Retry-After": "30"})
        if request.url.path == "/short":
            # Answer after /long has answered.
            for _ in range(5):
                await asyncio.sleep(0)
            return httpx.Response(429, headers={"Retry-After": "1"})
        return httpx.Response(200, text="ok")

    gate = make_gate(t, retries=0)
    async with client_for(handler) as client:
        await asyncio.gather(
            gate.get(client, "https://a.example/short", check_robots=False),
            gate.get(client, "https://a.example/long", check_robots=False),
        )
        await gate.get(client, "https://a.example/next", check_robots=False)
    assert t.pauses == [30.0]


@pytest.mark.asyncio
async def test_4xx_is_not_retried():
    t = FakeTime()
    site = Site(robots=404, pages=[httpx.Response(404)])
    async with client_for(site) as client:
        resp = await make_gate(t).get(client, "https://a.example/missing")
    assert resp.status_code == 404
    assert site.paths("/missing") == 1
    assert t.pauses == []


@pytest.mark.asyncio
async def test_timeout_is_retried_then_raised():
    t = FakeTime()
    site = Site(pages=[httpx.ReadTimeout("")])
    async with client_for(site) as client:
        with pytest.raises(httpx.TimeoutException):
            await make_gate(t, retries=2).get(
                client, "https://a.example/slow", check_robots=False
            )
    assert site.paths("/slow") == 3
    assert t.pauses == [1.0, 2.0]


@pytest.mark.asyncio
async def test_check_robots_false_skips_robots():
    t = FakeTime()
    site = Site(robots="User-agent: *\nDisallow: /")
    async with client_for(site) as client:
        resp = await make_gate(t).get(client, "https://api.example/v1", check_robots=False)
    assert resp.status_code == 200
    assert site.paths("/robots.txt") == 0


@pytest.mark.asyncio
async def test_head_goes_through_the_same_rules():
    t = FakeTime()
    site = Site(robots="User-agent: *\nDisallow: /private")
    gate = make_gate(t, min_delay=1.0)
    async with client_for(site) as client:
        with pytest.raises(RobotsDisallowed):
            await gate.head(client, "https://a.example/private/x")
        t.pauses.clear()
        resp = await gate.head(client, "https://a.example/public")
    assert resp.status_code == 200
    assert ("HEAD", "/public") in site.seen
    assert site.paths("/private/x") == 0
    assert t.pauses == [pytest.approx(1.0)]  # spaced after the robots.txt request


def test_user_agent_carries_contact_only_when_set(monkeypatch):
    monkeypatch.delenv("EVENTS_CONTACT", raising=False)
    assert config.user_agent() == "HobbyEventsFI/0.1 (hobby event aggregator)"
    monkeypatch.setenv("EVENTS_CONTACT", "ops@events.example")
    assert config.user_agent() == (
        "HobbyEventsFI/0.1 (hobby event aggregator; +ops@events.example)"
    )


def test_config_is_read_at_call_time(monkeypatch):
    monkeypatch.delenv("EVENTS_MIN_DELAY", raising=False)
    assert config.min_delay() == 1.0
    monkeypatch.setenv("EVENTS_MIN_DELAY", "3")
    assert config.min_delay() == 3.0


# ---------------------------------------------------------------------------
# robots.txt semantics per RFC 9309: the longest match wins (2.2.2), "*" and
# "$" are special (2.2.3), a group naming the agent replaces "*" (2.2.1).
# ---------------------------------------------------------------------------

async def _verdicts(robots: str, paths: list[str]) -> list[bool]:
    """For each path: may HobbyEventsFI fetch it through the gate?"""
    gate = make_gate(FakeTime())
    site = Site(robots=robots)
    verdicts = []
    async with client_for(site) as client:
        for path in paths:
            try:
                await gate.check_robots(client, f"https://a.example{path}")
            except RobotsDisallowed:
                verdicts.append(False)
            else:
                verdicts.append(True)
    assert site.paths("/robots.txt") == 1
    return verdicts


@pytest.mark.asyncio
async def test_longer_allow_beats_an_earlier_shorter_disallow():
    rules = "User-agent: *\nDisallow: /events\nAllow: /events/public\n"
    assert await _verdicts(rules, ["/events/public/1", "/events/x"]) == [True, False]


@pytest.mark.asyncio
async def test_longer_disallow_beats_an_earlier_broad_allow():
    rules = "User-agent: *\nAllow: /\nDisallow: /private\n"
    assert await _verdicts(rules, ["/private/a", "/open"]) == [False, True]


@pytest.mark.asyncio
async def test_dollar_anchors_a_rule_at_the_end_of_the_path():
    rules = "User-agent: *\nDisallow: /*.pdf$\n"
    assert await _verdicts(rules, ["/files/a.pdf", "/files/a.pdf.html"]) == [False, True]


@pytest.mark.asyncio
async def test_star_in_a_rule_path_is_a_wildcard():
    rules = "User-agent: *\nDisallow: /*/private\n"
    assert await _verdicts(rules, ["/club/private/x", "/club/events"]) == [False, True]


@pytest.mark.asyncio
async def test_rule_ending_in_a_query_wildcard_blocks_every_query():
    rules = "User-agent: *\nDisallow: /*?\n"
    assert await _verdicts(rules, ["/tapahtumat/?ical=1", "/tapahtumat/"]) == [False, True]


@pytest.mark.asyncio
async def test_group_naming_the_agent_replaces_the_star_group():
    rules = (
        "User-agent: *\nDisallow: /\n\n"
        "User-agent: HobbyEventsFI\nDisallow: /admin\n"
    )
    assert await _verdicts(rules, ["/events", "/admin/x"]) == [True, False]
    other = "User-agent: *\nDisallow: /admin\n\nUser-agent: SomeOtherBot\nDisallow: /\n"
    assert await _verdicts(other, ["/events", "/admin/x"]) == [True, False]

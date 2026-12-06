"""Request gate: every HTTP request the tool makes passes through here.

The gate checks robots.txt, keeps a minimum delay between requests to one
host and retries transient failures (timeouts, connection errors, 5xx, 429).
robots.txt is read with protego, which follows RFC 9309: the longest matching
rule wins (Allow on a tie), `*` and `$` are special in paths, and a group
naming ROBOTS_AGENT replaces the `*` group.
Limits: the delay holds within one process, and only the URL handed to the
gate is checked against robots.txt (redirect targets are not).
"""

from __future__ import annotations

import asyncio
import math
import time
from collections.abc import Awaitable, Callable
from typing import Any
from urllib.parse import urlsplit

import httpx
import structlog
from protego import Protego

from events import config

logger = structlog.get_logger()

ROBOTS_AGENT = "HobbyEventsFI"

_RETRY_EXCEPTIONS = (httpx.TimeoutException, httpx.ConnectError, httpx.ReadError)
_RETRY_AFTER_CAP = 30.0


class RobotsDisallowed(Exception):
    """robots.txt forbids the URL for ROBOTS_AGENT."""

    def __init__(self, url: str) -> None:
        super().__init__(f"robots_disallowed: {url}")
        self.url = url


class RobotsUnreachable(Exception):
    """robots.txt answered 5xx or 429 after the retries."""

    def __init__(self, robots_url: str, status: int) -> None:
        super().__init__(f"robots_unreachable: {robots_url} answered {status}")
        self.robots_url = robots_url
        self.status = status


def _host(url: str) -> str:
    return urlsplit(url).netloc.lower()


def _origin(url: str) -> str:
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.netloc.lower()}"


def _retry_after(resp: httpx.Response) -> float | None:
    """Numeric Retry-After of a 429, capped; None when absent or not a finite number."""
    raw = resp.headers.get("Retry-After", "").strip()
    try:
        value = float(raw)
    except ValueError:
        return None
    if not math.isfinite(value):
        return None
    return min(max(value, 0.0), _RETRY_AFTER_CAP)


class FetchGate:
    """robots.txt check, per-host spacing and retries in front of an httpx client."""

    def __init__(
        self,
        *,
        min_delay: float | None = None,
        retries: int | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.min_delay = min_delay
        self.retries = retries
        self.sleep = sleep
        self.clock = clock
        self.reset()

    def reset(self) -> None:
        """Forget robots answers, last-request times, 429 holds and the per-host locks."""
        self._robots: dict[str, Protego] = {}
        self._last: dict[str, float] = {}
        # host -> clock time before which nothing is sent to it (set by a 429)
        self._hold: dict[str, float] = {}
        self._pace_locks: dict[str, asyncio.Lock] = {}
        self._robots_locks: dict[str, asyncio.Lock] = {}
        self._loop: asyncio.AbstractEventLoop | None = None

    def _lock(self, locks: dict[str, asyncio.Lock], key: str) -> asyncio.Lock:
        # asyncio locks belong to one event loop; a new loop (a second
        # asyncio.run in the same process) gets fresh locks.
        loop = asyncio.get_running_loop()
        if loop is not self._loop:
            self._pace_locks.clear()
            self._robots_locks.clear()
            self._loop = loop
        return locks.setdefault(key, asyncio.Lock())

    async def wait_turn(self, url: str, min_delay: float | None = None) -> None:
        """Sleep until the host's last request is `min_delay` old and no 429 hold
        is running, then stamp the time."""
        if min_delay is None:
            min_delay = self.min_delay if self.min_delay is not None else config.min_delay()
        host = _host(url)
        async with self._lock(self._pace_locks, host):
            ready = self._hold.get(host, -math.inf)
            last = self._last.get(host)
            if last is not None:
                ready = max(ready, last + min_delay)
            wait = ready - self.clock()
            if wait > 0:
                await self.sleep(wait)
            self._last[host] = self.clock()

    async def _send(
        self, client: httpx.AsyncClient, method: str, url: str,
        min_delay: float | None, kwargs: dict[str, Any],
    ) -> httpx.Response:
        """Send with retries; returns the last response or re-raises the last exception."""
        retries = self.retries if self.retries is not None else config.fetch_retries()
        attempt = 0
        while True:
            await self.wait_turn(url, min_delay)
            send = client.get if method == "GET" else client.head
            try:
                resp = await send(url, **kwargs)
            except _RETRY_EXCEPTIONS as e:
                if attempt >= retries:
                    raise
                pause = 2.0 ** attempt
                logger.info("fetch_retry", url=url, error=type(e).__name__, pause=pause)
            else:
                status = resp.status_code
                if not (status >= 500 or status == 429):
                    return resp
                pause = 2.0 ** attempt
                if status == 429:
                    waited = _retry_after(resp)
                    if waited is not None:
                        pause = waited
                    # A 429 speaks for the whole host: every request to it waits,
                    # also when this one has no tries left. A shorter pause
                    # never cuts a hold that is already running.
                    host = _host(url)
                    self._hold[host] = max(
                        self._hold.get(host, -math.inf), self.clock() + pause
                    )
                if attempt >= retries:
                    return resp
                logger.info("fetch_retry", url=url, status=status, pause=pause)
            await self.sleep(pause)
            attempt += 1

    async def check_robots(self, client: httpx.AsyncClient, url: str) -> None:
        """Raise RobotsDisallowed when robots.txt forbids `url`."""
        origin = _origin(url)
        async with self._lock(self._robots_locks, origin):
            parser = self._robots.get(origin)
            if parser is None:
                parser = await self._load_robots(client, origin)
                self._robots[origin] = parser
        if not parser.can_fetch(url, ROBOTS_AGENT):
            raise RobotsDisallowed(url)

    async def _load_robots(self, client: httpx.AsyncClient, origin: str) -> Protego:
        robots_url = f"{origin}/robots.txt"
        resp = await self._send(
            client, "GET", robots_url, None,
            {"headers": {"User-Agent": config.user_agent()}, "follow_redirects": True},
        )
        status = resp.status_code
        if status >= 500 or status == 429:
            # A rate limit says nothing about the rules, so it must not be
            # stored as "everything allowed".
            raise RobotsUnreachable(robots_url, status)
        if 200 <= status < 300:
            return Protego.parse(resp.text)
        # Any other 4xx (or a non-2xx, non-5xx answer): no rules, everything allowed.
        return Protego.parse("")

    async def get(
        self, client: httpx.AsyncClient, url: str, *, check_robots: bool = True,
        min_delay: float | None = None, **kwargs: Any,
    ) -> httpx.Response:
        if check_robots:
            await self.check_robots(client, url)
        return await self._send(client, "GET", url, min_delay, kwargs)

    async def head(
        self, client: httpx.AsyncClient, url: str, *, check_robots: bool = True,
        min_delay: float | None = None, **kwargs: Any,
    ) -> httpx.Response:
        if check_robots:
            await self.check_robots(client, url)
        return await self._send(client, "HEAD", url, min_delay, kwargs)


gate = FetchGate()

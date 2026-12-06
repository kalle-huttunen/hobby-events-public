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
import ipaddress
import math
import os
import socket
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Any
from urllib.parse import urljoin, urlsplit

import httpx
import structlog
from protego import Protego

from events import config

logger = structlog.get_logger()

ROBOTS_AGENT = "HobbyEventsFI"

_RETRY_EXCEPTIONS = (
    httpx.TimeoutException,
    httpx.ConnectError,
    httpx.ReadError,
    httpx.RemoteProtocolError,
    httpx.WriteError,
)
_RETRY_AFTER_CAP = 30.0
_MAX_REDIRECTS = 10
_DEFAULT_MAX_BYTES = 15 * 1024 * 1024  # 15 MiB
_ROBOTS_MAX_BYTES = 512 * 1024  # 512 KiB
_MAX_CACHE_ENTRIES = 2000

_BLOCKED_HOSTNAMES = frozenset({
    "localhost",
    "localhost.localdomain",
    "metadata.google.internal",
    "metadata",
})


class UnsafeUrlError(ValueError):
    """URL targets a disallowed scheme or a private/loopback/link-local address."""

    def __init__(self, url: str, reason: str) -> None:
        super().__init__(f"unsafe_url: {reason} ({url})")
        self.url = url
        self.reason = reason


class ResponseTooLargeError(ValueError):
    """HTTP response exceeded the configured byte cap."""

    def __init__(self, url: str, limit: int) -> None:
        super().__init__(f"response_too_large: exceeded {limit} bytes ({url})")
        self.url = url
        self.limit = limit


def _is_blocked_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return (
        not ip.is_global
        or ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    )


def _check_url_parts(url: str) -> tuple[str, int] | None:
    """Validate URL syntax, scheme, and literal IP/hostname.

    Returns `(hostname, port)` when DNS resolution is still needed, or `None`
    when `EVENTS_ALLOW_PRIVATE_URLS=1` or the host is an allowed IP literal.
    """
    if os.environ.get("EVENTS_ALLOW_PRIVATE_URLS", "").strip() == "1":
        return None
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError as e:
        raise UnsafeUrlError(url, f"malformed URL: {e}")
    scheme = parts.scheme.lower()
    if scheme not in ("http", "https"):
        raise UnsafeUrlError(url, f"disallowed scheme {parts.scheme!r}")
    hostname = (parts.hostname or "").strip().lower().rstrip(".")
    if not hostname:
        raise UnsafeUrlError(url, "missing hostname")
    if (
        hostname in _BLOCKED_HOSTNAMES
        or hostname.endswith((".localhost", ".local", ".internal"))
    ):
        raise UnsafeUrlError(url, f"blocked hostname {hostname!r}")
    try:
        ip = ipaddress.ip_address(hostname)
    except ValueError:
        ip = None
    if ip is not None:
        if _is_blocked_ip(ip):
            raise UnsafeUrlError(url, f"blocked IP {ip}")
        return None
    return hostname, port or (443 if scheme == "https" else 80)


def _check_addrinfos(url: str, hostname: str, infos: list[tuple]) -> None:
    for _, _, _, _, sockaddr in infos:
        try:
            resolved = ipaddress.ip_address(sockaddr[0])
        except ValueError:
            continue
        if _is_blocked_ip(resolved):
            raise UnsafeUrlError(url, f"hostname {hostname!r} resolves to blocked IP {resolved}")


def validate_public_url(url: str, *, resolve_dns: bool = False) -> None:
    """Validate that `url` uses http(s) and does not target private/internal hosts."""
    target = _check_url_parts(url)
    if target is None or not resolve_dns:
        return
    hostname, port = target
    try:
        infos = socket.getaddrinfo(hostname, port, type=socket.SOCK_STREAM)
    except OSError as e:
        raise httpx.ConnectError(str(e)) from e
    _check_addrinfos(url, hostname, infos)


async def validate_public_url_async(url: str, *, resolve_dns: bool = True) -> None:
    """Async counterpart to `validate_public_url` using non-blocking DNS lookup."""
    target = _check_url_parts(url)
    if target is None or not resolve_dns:
        return
    hostname, port = target
    loop = asyncio.get_running_loop()
    try:
        infos = await loop.getaddrinfo(hostname, port, type=socket.SOCK_STREAM)
    except OSError as e:
        raise httpx.ConnectError(str(e)) from e
    _check_addrinfos(url, hostname, infos)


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
    return f"{parts.scheme.lower()}://{parts.netloc.lower()}"


def _retry_after(resp: httpx.Response) -> float | None:
    """Numeric or HTTP-date Retry-After of a 429, capped; None when absent or unreadable."""
    raw = resp.headers.get("Retry-After", "").strip()
    if not raw:
        return None
    try:
        value = float(raw)
    except ValueError:
        try:
            dt = parsedate_to_datetime(raw)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=UTC)
            value = (dt - datetime.now(UTC)).total_seconds()
        except (TypeError, ValueError):
            return None
    if not math.isfinite(value):
        return None
    return min(max(value, 0.0), _RETRY_AFTER_CAP)


_REAL_ASYNC_CLIENT = httpx.AsyncClient
_REAL_HTTP_TRANSPORT = httpx.AsyncHTTPTransport


def _is_real_network_client(client: httpx.AsyncClient) -> bool:
    transport = getattr(client, "_transport", None)
    return isinstance(client, _REAL_ASYNC_CLIENT) and isinstance(transport, _REAL_HTTP_TRANSPORT)


def _bounded_set(mapping: OrderedDict, key: str, value: Any) -> None:
    if key in mapping:
        mapping.move_to_end(key)
    mapping[key] = value
    while len(mapping) > _MAX_CACHE_ENTRIES:
        mapping.popitem(last=False)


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
        self._robots: OrderedDict[str, Protego] = OrderedDict()
        self._last: OrderedDict[str, float] = OrderedDict()
        # host -> clock time before which nothing is sent to it (set by a 429)
        self._hold: OrderedDict[str, float] = OrderedDict()
        self._pace_locks: OrderedDict[str, asyncio.Lock] = OrderedDict()
        self._robots_locks: OrderedDict[str, asyncio.Lock] = OrderedDict()
        self._loop: asyncio.AbstractEventLoop | None = None

    def _lock(self, locks: OrderedDict[str, asyncio.Lock], key: str) -> asyncio.Lock:
        # asyncio locks belong to one event loop; a new loop (a second
        # asyncio.run in the same process) gets fresh locks.
        loop = asyncio.get_running_loop()
        if loop is not self._loop:
            self._pace_locks.clear()
            self._robots_locks.clear()
            self._loop = loop
        if key in locks:
            locks.move_to_end(key)
            return locks[key]
        lock = asyncio.Lock()
        _bounded_set(locks, key, lock)
        return lock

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
            _bounded_set(self._last, host, self.clock())

    async def _send_once(
        self,
        client: httpx.AsyncClient,
        method: str,
        url: str,
        min_delay: float | None,
        kwargs: dict[str, Any],
        max_bytes: int,
    ) -> httpx.Response:
        """Execute one HTTP request with redirect SSRF validation and byte cap."""
        real_net = _is_real_network_client(client)
        await validate_public_url_async(url, resolve_dns=real_net)

        follow = kwargs.get("follow_redirects")
        if follow is None:
            follow = getattr(client, "follow_redirects", False)

        # For real network clients with streaming & redirect validation
        if real_net and hasattr(client, "stream"):
            current_url = url
            req_kwargs = {k: v for k, v in kwargs.items() if k != "follow_redirects"}
            for _ in range(_MAX_REDIRECTS + 1):
                await validate_public_url_async(current_url, resolve_dns=True)
                async with client.stream(method, current_url, follow_redirects=False, **req_kwargs) as resp:
                    if follow and resp.is_redirect and "location" in resp.headers:
                        next_url = urljoin(str(resp.url), resp.headers["location"])
                        await validate_public_url_async(next_url, resolve_dns=True)
                        if _origin(next_url) != _origin(current_url) and "headers" in req_kwargs:
                            # Strip sensitive headers on cross-origin or HTTPS->HTTP downgrade redirects
                            req_kwargs = {
                                **req_kwargs,
                                "headers": {
                                    k: v for k, v in req_kwargs["headers"].items()
                                    if k.lower() not in ("authorization", "proxy-authorization", "cookie")
                                },
                            }
                        if _host(next_url) != _host(current_url):
                            await self.wait_turn(next_url, min_delay)
                        current_url = next_url
                        req_kwargs = {k: v for k, v in req_kwargs.items() if k != "params"}
                        continue
                    cl = resp.headers.get("content-length")
                    if cl and cl.isdigit() and int(cl) > max_bytes:
                        raise ResponseTooLargeError(current_url, max_bytes)
                    chunks: list[bytes] = []
                    total = 0
                    async for chunk in resp.aiter_bytes():
                        total += len(chunk)
                        if total > max_bytes:
                            raise ResponseTooLargeError(current_url, max_bytes)
                        chunks.append(chunk)
                    body = b"".join(chunks)
                    # `aiter_bytes()` already decoded Content-Encoding and chunked framing;
                    # strip framing/encoding headers so `httpx.Response` does not decode twice.
                    clean_headers = [
                        (k, v)
                        for k, v in resp.headers.multi_items()
                        if k.lower() not in ("content-encoding", "content-length", "transfer-encoding")
                    ]
                    return httpx.Response(
                        status_code=resp.status_code,
                        headers=clean_headers,
                        content=body,
                        request=resp.request,
                    )
            raise httpx.TooManyRedirects(f"Exceeded {_MAX_REDIRECTS} redirects for {url}")

        send = client.get if method == "GET" else client.head
        resp = await send(url, **kwargs)
        history = getattr(resp, "history", None)
        if isinstance(history, list):
            for hop in history:
                if "location" in hop.headers:
                    validate_public_url(urljoin(str(hop.url), hop.headers["location"]), resolve_dns=False)
        raw_content = getattr(resp, "content", None)
        if isinstance(raw_content, (bytes, bytearray)) and len(raw_content) > max_bytes:
            raise ResponseTooLargeError(url, max_bytes)
        return resp

    async def _send(
        self, client: httpx.AsyncClient, method: str, url: str,
        min_delay: float | None, kwargs: dict[str, Any],
        *, max_bytes: int = _DEFAULT_MAX_BYTES,
    ) -> httpx.Response:
        """Send with retries; returns the last response or re-raises the last exception."""
        retries = self.retries if self.retries is not None else config.fetch_retries()
        attempt = 0
        while True:
            await self.wait_turn(url, min_delay)
            try:
                resp = await self._send_once(client, method, url, min_delay, kwargs, max_bytes)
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
                    _bounded_set(
                        self._hold,
                        host,
                        max(self._hold.get(host, -math.inf), self.clock() + pause),
                    )
                if attempt >= retries:
                    return resp
                logger.info("fetch_retry", url=url, status=status, pause=pause)
            await self.sleep(pause)
            attempt += 1

    async def check_robots(self, client: httpx.AsyncClient, url: str) -> None:
        """Raise RobotsDisallowed when robots.txt forbids `url`."""
        await validate_public_url_async(url, resolve_dns=_is_real_network_client(client))
        origin = _origin(url)
        async with self._lock(self._robots_locks, origin):
            parser = self._robots.get(origin)
            if parser is None:
                parser = await self._load_robots(client, origin)
                _bounded_set(self._robots, origin, parser)
            else:
                self._robots.move_to_end(origin)
        if not parser.can_fetch(url, ROBOTS_AGENT):
            raise RobotsDisallowed(url)

    async def _load_robots(self, client: httpx.AsyncClient, origin: str) -> Protego:
        robots_url = f"{origin}/robots.txt"
        resp = await self._send(
            client, "GET", robots_url, None,
            {"headers": {"User-Agent": config.user_agent()}, "follow_redirects": True},
            max_bytes=_ROBOTS_MAX_BYTES,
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
        min_delay: float | None = None, max_bytes: int | None = None, **kwargs: Any,
    ) -> httpx.Response:
        if check_robots:
            await self.check_robots(client, url)
        limit = max_bytes if max_bytes is not None else _DEFAULT_MAX_BYTES
        return await self._send(client, "GET", url, min_delay, kwargs, max_bytes=limit)

    async def head(
        self, client: httpx.AsyncClient, url: str, *, check_robots: bool = True,
        min_delay: float | None = None, max_bytes: int | None = None, **kwargs: Any,
    ) -> httpx.Response:
        if check_robots:
            await self.check_robots(client, url)
        limit = max_bytes if max_bytes is not None else _DEFAULT_MAX_BYTES
        return await self._send(client, "HEAD", url, min_delay, kwargs, max_bytes=limit)


gate = FetchGate()

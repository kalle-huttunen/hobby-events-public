"""Playwright fetcher for JavaScript-rendered pages."""

from __future__ import annotations

import asyncio
from urllib.parse import urljoin, urlsplit

import httpx
import structlog

from events.config import playwright_concurrency, playwright_min_delay, user_agent
from events.country import load_country
from events.models import SourceConfig

from .base import FetchResult
from .gate import (
    _DEFAULT_MAX_BYTES,
    _MAX_REDIRECTS,
    ResponseTooLargeError,
    RobotsDisallowed,
    RobotsUnreachable,
    UnsafeUrlError,
    gate,
    validate_public_url,
    validate_public_url_async,
)

logger = structlog.get_logger()


def _origin(url: str) -> str:
    parts = urlsplit(url)
    return f"{parts.scheme.lower()}://{parts.netloc.lower()}"


def _browser_locale(country_id: str | None) -> str:
    if not country_id:
        return "fi-FI"
    try:
        cfg = load_country(country_id)
        lang = cfg.languages[0] if cfg.languages else "en"
        cc = cfg.country_codes[0].upper() if cfg.country_codes else ""
        return f"{lang}-{cc}" if cc else lang
    except Exception:
        return "fi-FI"


class PlaywrightFetcher:
    """Render JS-heavy pages with a headless browser, return the final HTML.

    Only the page URL is checked against robots.txt; browser subrequests are
    screened against private/loopback/metadata addresses.
    """

    def __init__(self, timeout: float = 30_000):
        self.timeout = timeout  # Playwright uses ms
        self._semaphore: asyncio.Semaphore | None = None
        self._semaphore_loop: asyncio.AbstractEventLoop | None = None

    def _get_semaphore(self) -> asyncio.Semaphore:
        loop = asyncio.get_running_loop()
        if self._semaphore is None or self._semaphore_loop is not loop:
            self._semaphore = asyncio.Semaphore(playwright_concurrency())
            self._semaphore_loop = loop
        return self._semaphore

    async def fetch(self, config: SourceConfig) -> FetchResult:
        try:
            validate_public_url(config.url, resolve_dns=False)
            robots_timeout = self.timeout / 1000  # Playwright ms -> httpx seconds
            async with httpx.AsyncClient(timeout=robots_timeout, follow_redirects=True) as client:
                await gate.check_robots(client, config.url)

            async with self._get_semaphore():
                await gate.wait_turn(config.url, playwright_min_delay())
                return await self._render(config)

        except (RobotsDisallowed, RobotsUnreachable, UnsafeUrlError, ResponseTooLargeError) as e:
            logger.warning("playwright_fetch_refused", source=config.id, error=str(e))
            return FetchResult(content="", url=config.url, status_code=0, error=str(e))

        except Exception as e:
            error = f"{type(e).__name__}: {e}"
            logger.error("playwright_fetch_error", source=config.id, error=error)
            return FetchResult(content="", url=config.url, status_code=0, error=error)

    async def _render(self, config: SourceConfig) -> FetchResult:
        from playwright.async_api import async_playwright

        async with async_playwright() as p:
            browser = await p.chromium.launch(headless=True)
            context = None
            try:
                target_origin = _origin(config.url)
                ctx_kwargs: dict = {
                    "locale": _browser_locale(config.location.country),
                    "user_agent": user_agent(),
                    "service_workers": "block",
                }
                context = await browser.new_context(**ctx_kwargs)
                if hasattr(context, "route_web_socket"):
                    await context.route_web_socket("**/*", lambda ws: ws.close())

                async def _guard_route(route):
                    req_url = route.request.url
                    if req_url.startswith(("data:", "blob:", "about:")):
                        await route.continue_()
                        return
                    current_url = req_url
                    req_headers = dict(route.request.headers)
                    if config.fetch.headers and _origin(current_url) == target_origin:
                        req_headers.update(config.fetch.headers)
                    api_resp = None
                    try:
                        for _ in range(_MAX_REDIRECTS + 1):
                            await validate_public_url_async(current_url, resolve_dns=True)
                            api_resp = await route.fetch(
                                url=current_url,
                                headers=req_headers,
                                max_redirects=0,
                            )
                            if 300 <= api_resp.status < 400 and "location" in api_resp.headers:
                                next_url = urljoin(current_url, api_resp.headers["location"])
                                if _origin(next_url) != _origin(current_url):
                                    req_headers = {
                                        k: v for k, v in req_headers.items()
                                        if k.lower() not in ("authorization", "proxy-authorization", "cookie")
                                    }
                                await api_resp.dispose()
                                api_resp = None
                                current_url = next_url
                                continue
                            cl = api_resp.headers.get("content-length")
                            if cl and cl.isdigit() and int(cl) > _DEFAULT_MAX_BYTES:
                                await api_resp.dispose()
                                api_resp = None
                                await route.abort("blockedbyclient")
                                return
                            body = await api_resp.body()
                            if len(body) > _DEFAULT_MAX_BYTES:
                                await api_resp.dispose()
                                api_resp = None
                                await route.abort("blockedbyclient")
                                return
                            await route.fulfill(
                                response=api_resp,
                                body=body,
                            )
                            await api_resp.dispose()
                            api_resp = None
                            return
                        await route.abort("failed")
                    except (UnsafeUrlError, ValueError):
                        if api_resp is not None:
                            await api_resp.dispose()
                        await route.abort("blockedbyclient")
                    except Exception:
                        if api_resp is not None:
                            await api_resp.dispose()
                        await route.abort("failed")

                await context.route("**/*", _guard_route)
                page = await context.new_page()

                response = await page.goto(config.url, wait_until="networkidle", timeout=self.timeout)
                status = response.status if response is not None else 200
                if status >= 400:
                    return FetchResult(
                        content="",
                        url=config.url,
                        status_code=status,
                        error=f"HTTP {status}",
                    )

                # If a specific element should be present before we extract
                if config.fetch.wait_selector:
                    await page.wait_for_selector(
                        config.fetch.wait_selector, timeout=self.timeout
                    )

                # Scroll to load lazy content if needed
                if config.fetch.pagination and config.fetch.pagination.value == "scroll":
                    await self._infinite_scroll(page, config.fetch.max_pages)

                content = await page.content()

                logger.info(
                    "playwright_fetch_ok",
                    source=config.id,
                    size=len(content),
                )
                return FetchResult(
                    content=content,
                    content_type="text/html",
                    url=config.url,
                    status_code=status,
                )
            finally:
                if context is not None:
                    await context.close()
                await browser.close()

    async def _infinite_scroll(self, page, max_scrolls: int = 10):
        """Scroll down to trigger lazy-loading content."""
        previous_height = 0
        for _ in range(max_scrolls):
            current_height = await page.evaluate("document.body.scrollHeight")
            if current_height == previous_height:
                break
            await page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
            await page.wait_for_timeout(1500)
            previous_height = current_height

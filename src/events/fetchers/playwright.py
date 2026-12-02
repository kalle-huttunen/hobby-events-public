"""Playwright fetcher for JavaScript-rendered pages."""

from __future__ import annotations

import asyncio

import httpx
import structlog
from events.config import playwright_concurrency, playwright_min_delay, user_agent
from events.models import SourceConfig
from .base import FetchResult
from .gate import RobotsDisallowed, RobotsUnreachable, gate

logger = structlog.get_logger()


class PlaywrightFetcher:
    """Render JS-heavy pages with a headless browser, return the final HTML.

    Only the page URL is checked against robots.txt; requests the page makes
    on its own are not.
    """

    def __init__(self, timeout: float = 30_000):
        self.timeout = timeout  # Playwright uses ms
        self._semaphore: asyncio.Semaphore | None = None

    async def fetch(self, config: SourceConfig) -> FetchResult:
        if self._semaphore is None:
            self._semaphore = asyncio.Semaphore(playwright_concurrency())
        try:
            robots_timeout = self.timeout / 1000  # Playwright ms -> httpx seconds
            async with httpx.AsyncClient(timeout=robots_timeout, follow_redirects=True) as client:
                await gate.check_robots(client, config.url)

            async with self._semaphore:
                await gate.wait_turn(config.url, playwright_min_delay())
                return await self._render(config)

        except (RobotsDisallowed, RobotsUnreachable) as e:
            logger.warning("playwright_fetch_refused", source=config.id, error=str(e))
            return FetchResult(content="", url=config.url, error=str(e))

        except Exception as e:
            error = f"{type(e).__name__}: {e}"
            logger.error("playwright_fetch_error", source=config.id, error=error)
            return FetchResult(content="", url=config.url, error=error)

    async def _render(self, config: SourceConfig) -> FetchResult:
        from playwright.async_api import async_playwright

        async with async_playwright() as p:
            browser = await p.chromium.launch(headless=True)
            context = await browser.new_context(
                locale="fi-FI",
                user_agent=user_agent(),
            )
            page = await context.new_page()

            await page.goto(config.url, wait_until="networkidle", timeout=self.timeout)

            # If a specific element should be present before we extract
            if config.fetch.wait_selector:
                await page.wait_for_selector(
                    config.fetch.wait_selector, timeout=self.timeout
                )

            # Scroll to load lazy content if needed
            if config.fetch.pagination and config.fetch.pagination.value == "scroll":
                await self._infinite_scroll(page, config.fetch.max_pages)

            content = await page.content()
            await browser.close()

            logger.info(
                "playwright_fetch_ok",
                source=config.id,
                size=len(content),
            )
            return FetchResult(
                content=content,
                content_type="text/html",
                url=config.url,
            )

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

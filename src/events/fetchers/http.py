"""Simple HTTP fetcher for static HTML pages."""

from __future__ import annotations

import httpx
import structlog
from bs4 import BeautifulSoup

from events.config import user_agent
from events.models import SourceConfig
from .base import FetchResult
from .gate import RobotsDisallowed, RobotsUnreachable, gate

logger = structlog.get_logger()

# Respectful default headers; the User-Agent comes from config.user_agent() per request
DEFAULT_HEADERS = {
    "Accept": "text/html,application/xhtml+xml",
    "Accept-Language": "fi,en;q=0.9",
}


class HttpFetcher:
    """Fetch static HTML pages with optional pagination."""

    def __init__(self, timeout: float = 30.0):
        self.timeout = timeout

    async def fetch(self, config: SourceConfig) -> FetchResult:
        headers = {"User-Agent": user_agent(), **DEFAULT_HEADERS, **config.fetch.headers}

        try:
            async with httpx.AsyncClient(timeout=self.timeout, follow_redirects=True) as client:
                # First page
                resp = await gate.get(client, config.url, headers=headers)
                resp.raise_for_status()
                pages = [resp.text]

                # Handle pagination if configured
                if config.fetch.pagination and config.fetch.pagination.value == "next_link":
                    pages = await self._paginate_next_link(
                        client, resp.text, config.url, headers, config.fetch.max_pages
                    )
                elif config.fetch.pagination and config.fetch.pagination.value == "page_param":
                    pages = await self._paginate_page_param(
                        client, config.url, headers, config.fetch.max_pages
                    )

                # Combine all pages
                content = "\n<!-- PAGE_BREAK -->\n".join(pages)

                logger.info(
                    "http_fetch_ok",
                    source=config.id,
                    pages=len(pages),
                    size=len(content),
                )
                return FetchResult(
                    content=content,
                    content_type="text/html",
                    url=config.url,
                    pages=pages,
                )

        except (RobotsDisallowed, RobotsUnreachable) as e:
            logger.warning("http_fetch_refused", source=config.id, error=str(e))
            return FetchResult(content="", url=config.url, error=str(e))

        except httpx.HTTPError as e:
            error = f"{type(e).__name__}: {e}"
            logger.error("http_fetch_error", source=config.id, error=error)
            return FetchResult(
                content="",
                url=config.url,
                status_code=getattr(e, "response", None) and e.response.status_code or 0,
                error=error,
            )

    async def _paginate_next_link(
        self,
        client: httpx.AsyncClient,
        first_page: str,
        base_url: str,
        headers: dict,
        max_pages: int,
    ) -> list[str]:
        """Follow 'next' links in the HTML."""
        pages = [first_page]
        current_html = first_page

        for _ in range(max_pages - 1):
            soup = BeautifulSoup(current_html, "lxml")
            next_link = (
                soup.select_one('a[rel="next"]')
                or soup.select_one('a.next')
                or soup.select_one('.pagination a:last-child')
            )
            if not next_link or not next_link.get("href"):
                break

            next_url = next_link["href"]
            if not next_url.startswith("http"):
                # Relative URL — resolve against base
                from urllib.parse import urljoin
                next_url = urljoin(base_url, next_url)

            try:
                resp = await gate.get(client, next_url, headers=headers)
            except RobotsDisallowed as e:
                logger.info("http_pagination_disallowed", url=next_url, error=str(e))
                break
            resp.raise_for_status()
            pages.append(resp.text)
            current_html = resp.text

        return pages

    async def _paginate_page_param(
        self,
        client: httpx.AsyncClient,
        base_url: str,
        headers: dict,
        max_pages: int,
    ) -> list[str]:
        """Increment ?page=N parameter."""
        pages = []
        for page_num in range(1, max_pages + 1):
            sep = "&" if "?" in base_url else "?"
            url = f"{base_url}{sep}page={page_num}"
            try:
                resp = await gate.get(client, url, headers=headers)
            except RobotsDisallowed as e:
                logger.info("http_pagination_disallowed", url=url, error=str(e))
                break
            if resp.status_code == 404:
                break
            resp.raise_for_status()
            pages.append(resp.text)
        return pages

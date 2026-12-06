"""Simple HTTP fetcher for static HTML pages."""

from __future__ import annotations

from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit

import httpx
import structlog
from bs4 import BeautifulSoup

from events.config import user_agent
from events.models import SourceConfig

from .base import FetchResult
from .gate import ResponseTooLargeError, RobotsDisallowed, RobotsUnreachable, UnsafeUrlError, gate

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
                current_url = str(getattr(resp, "url", None) or config.url)
                init_parts = urlsplit(config.url)
                curr_parts = urlsplit(current_url)
                page_headers = headers
                if (curr_parts.scheme.lower(), curr_parts.netloc.lower()) != (
                    init_parts.scheme.lower(),
                    init_parts.netloc.lower(),
                ):
                    page_headers = {
                        k: v for k, v in headers.items()
                        if k.lower() not in ("authorization", "proxy-authorization", "cookie")
                    }

                # Handle pagination if configured
                if config.fetch.pagination and config.fetch.pagination.value == "next_link":
                    pages = await self._paginate_next_link(
                        client, resp.text, current_url, page_headers, config.fetch.max_pages
                    )
                elif config.fetch.pagination and config.fetch.pagination.value == "page_param":
                    pages = await self._paginate_page_param(
                        client, resp.text, current_url, page_headers, config.fetch.max_pages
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

        except (RobotsDisallowed, RobotsUnreachable, UnsafeUrlError, ResponseTooLargeError) as e:
            logger.warning("http_fetch_refused", source=config.id, error=str(e))
            return FetchResult(content="", url=config.url, status_code=0, error=str(e))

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
        """Follow 'next' links in the HTML within the same host."""
        pages = [first_page]
        current_html = first_page
        current_url = base_url
        base_host = urlsplit(base_url).netloc.lower()
        seen_urls = {base_url}

        for _ in range(max_pages - 1):
            soup = BeautifulSoup(current_html, "lxml")
            next_link = (
                soup.select_one('a[rel="next"]')
                or soup.select_one("a.next")
                or soup.select_one("a.next-page")
            )
            if not next_link or not next_link.get("href"):
                break

            raw_href = str(next_link["href"]).strip()
            if not raw_href or raw_href.startswith("#"):
                break
            next_url = urljoin(current_url, raw_href)
            parsed = urlsplit(next_url)
            if parsed.scheme.lower() not in ("http", "https") or parsed.netloc.lower() != base_host:
                break
            if next_url in seen_urls:
                break
            seen_urls.add(next_url)

            try:
                resp = await gate.get(client, next_url, headers=headers)
            except (RobotsDisallowed, RobotsUnreachable, UnsafeUrlError, ResponseTooLargeError, httpx.HTTPError) as e:
                logger.info("http_pagination_stopped", url=next_url, error=str(e))
                break
            if resp.status_code >= 400:
                break
            if resp.text == current_html:
                break
            pages.append(resp.text)
            current_html = resp.text
            current_url = str(getattr(resp, "url", None) or next_url)

        return pages

    async def _paginate_page_param(
        self,
        client: httpx.AsyncClient,
        first_page: str,
        base_url: str,
        headers: dict,
        max_pages: int,
    ) -> list[str]:
        """Keep page 1 and increment ?page=N for pages 2..max_pages."""
        pages = [first_page]
        parts = urlsplit(base_url)
        raw_pairs = parse_qsl(parts.query, keep_blank_values=True)
        existing_page = next((v for k, v in raw_pairs if k == "page"), None)
        try:
            start_page = int(existing_page) if existing_page is not None else 1
        except ValueError:
            start_page = 1
        base_query = [(k, v) for k, v in raw_pairs if k != "page"]

        for offset in range(1, max_pages):
            page_num = start_page + offset
            query = [*base_query, ("page", str(page_num))]
            url = urlunsplit(parts._replace(query=urlencode(query), fragment=""))
            try:
                resp = await gate.get(client, url, headers=headers)
            except (RobotsDisallowed, RobotsUnreachable, UnsafeUrlError, ResponseTooLargeError, httpx.HTTPError) as e:
                logger.info("http_pagination_stopped", url=url, error=str(e))
                break
            if resp.status_code >= 400:
                break
            if resp.text == pages[-1]:
                break
            pages.append(resp.text)
        return pages

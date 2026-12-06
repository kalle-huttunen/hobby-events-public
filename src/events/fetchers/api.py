"""API fetcher for structured JSON endpoints (LinkedEvents, etc.)."""

from __future__ import annotations

import json
from urllib.parse import urljoin, urlsplit

import httpx
import structlog

from events.config import user_agent
from events.models import SourceConfig

from .base import FetchResult
from .gate import ResponseTooLargeError, RobotsDisallowed, RobotsUnreachable, UnsafeUrlError, gate

logger = structlog.get_logger()


class ApiFetcher:
    """
    Fetch structured data from REST APIs.

    Supports cursor-based and page-param pagination.
    Returns raw JSON string for the extractor to parse.
    """

    def __init__(self, timeout: float = 30.0):
        self.timeout = timeout

    async def fetch(self, config: SourceConfig) -> FetchResult:
        if not config.api:
            return FetchResult(content="", url=config.url, status_code=0, error="No API config provided")

        api = config.api
        url = f"{api.base_url.rstrip('/')}/{api.endpoint.lstrip('/')}"
        base_host = urlsplit(url).netloc.lower()
        headers = {"User-Agent": user_agent(), **config.fetch.headers}
        all_items: list[dict] = []

        try:
            async with httpx.AsyncClient(timeout=self.timeout, follow_redirects=True) as client:
                params = {**api.params}
                try:
                    start_page = int(params.get("page", "1"))
                except ValueError:
                    start_page = 1
                pages_fetched = 0
                seen_urls = {url}
                prev_items: list[dict] | None = None
                init_origin = (urlsplit(url).scheme.lower(), urlsplit(url).netloc.lower())

                while pages_fetched < config.fetch.max_pages:
                    # Configured API endpoints, not crawled pages: no robots.txt check.
                    resp = await gate.get(
                        client, url, check_robots=False, params=params, headers=headers,
                    )
                    if pages_fetched > 0 and resp.status_code in (400, 404):
                        # Many 1-indexed APIs (e.g. WP REST) return 400/404 past the last page.
                        break
                    resp.raise_for_status()
                    resolved_url = str(getattr(resp, "url", None) or url)
                    seen_urls.add(resolved_url)
                    if pages_fetched == 0:
                        res_parts = urlsplit(resolved_url)
                        base_host = res_parts.netloc.lower() or base_host
                        if (res_parts.scheme.lower(), res_parts.netloc.lower()) != init_origin:
                            headers = {
                                k: v for k, v in headers.items()
                                if k.lower() not in ("authorization", "proxy-authorization", "cookie")
                            }
                    data = resp.json()

                    # Extract items from response using dot-notation path
                    items = self._extract_path(data, api.response_path)
                    if not items:
                        break
                    if prev_items is not None and items == prev_items:
                        break
                    prev_items = items
                    all_items.extend(items)
                    pages_fetched += 1

                    # Handle pagination
                    if config.fetch.pagination and config.fetch.pagination.value == "page_param":
                        params["page"] = str(start_page + pages_fetched)
                        continue

                    next_url = self._get_next_url(data, config, resolved_url)
                    if not next_url:
                        break
                    if urlsplit(next_url).netloc.lower() != base_host or next_url in seen_urls:
                        break
                    seen_urls.add(next_url)
                    url = next_url
                    params = {}  # Next URL typically includes params

                logger.info(
                    "api_fetch_ok",
                    source=config.id,
                    items=len(all_items),
                    pages=pages_fetched,
                )
                return FetchResult(
                    content=json.dumps(all_items, ensure_ascii=False),
                    content_type="application/json",
                    url=config.url,
                )

        except (RobotsDisallowed, RobotsUnreachable, UnsafeUrlError, ResponseTooLargeError) as e:
            logger.warning("api_fetch_refused", source=config.id, error=str(e))
            return FetchResult(content="", url=config.url, status_code=0, error=str(e))

        except Exception as e:
            error = f"{type(e).__name__}: {e}"
            logger.error("api_fetch_error", source=config.id, error=error)
            status = getattr(getattr(e, "response", None), "status_code", 0) or 0
            return FetchResult(content="", url=config.url, status_code=status, error=error)

    def _extract_path(self, data: dict | list, path: str) -> list[dict]:
        """Navigate a dot-separated path into a JSON structure.

        Examples:
            "data" → data["data"]
            "data.results" → data["data"]["results"]
            "." → data (if it's already a list)
        """
        if path == ".":
            if data is None or data == {}:
                return []
            return data if isinstance(data, list) else [data]

        current = data
        for key in path.split("."):
            if isinstance(current, dict):
                current = current.get(key)
                if current is None:
                    return []
            else:
                return []
        if current is None or current == {}:
            return []
        return current if isinstance(current, list) else [current]

    def _get_next_url(self, data: dict, config: SourceConfig, current_url: str = "") -> str | None:
        """Extract and resolve the next page URL from the API response."""
        if not config.fetch.pagination:
            return None

        if config.fetch.pagination.value == "cursor":
            # LinkedEvents style: {"meta": {"next": "https://..."}}
            for path in ["meta.next", "next", "paging.next"]:
                raw = self._extract_path(data, path)
                candidate: str | None = None
                if isinstance(raw, str) and raw:
                    candidate = raw
                elif isinstance(raw, list) and raw and isinstance(raw[0], str) and raw[0]:
                    candidate = raw[0]
                if candidate:
                    return urljoin(current_url, candidate) if current_url else candidate

        return None

"""API fetcher for structured JSON endpoints (LinkedEvents, etc.)."""

from __future__ import annotations

import json
import httpx
import structlog
from events.config import user_agent
from events.models import SourceConfig
from .base import FetchResult
from .gate import RobotsDisallowed, RobotsUnreachable, gate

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
            return FetchResult(content="", url=config.url, error="No API config provided")

        api = config.api
        url = f"{api.base_url.rstrip('/')}/{api.endpoint.lstrip('/')}"
        all_items: list[dict] = []

        try:
            async with httpx.AsyncClient(timeout=self.timeout, follow_redirects=True) as client:
                params = {**api.params}
                pages_fetched = 0

                while pages_fetched < config.fetch.max_pages:
                    # Configured API endpoints, not crawled pages: no robots.txt check.
                    resp = await gate.get(
                        client, url, check_robots=False, params=params,
                        headers={"User-Agent": user_agent()},
                    )
                    resp.raise_for_status()
                    data = resp.json()

                    # Extract items from response using dot-notation path
                    items = self._extract_path(data, api.response_path)
                    if not items:
                        break
                    all_items.extend(items)
                    pages_fetched += 1

                    # Handle pagination
                    if config.fetch.pagination and config.fetch.pagination.value == "page_param":
                        # Simple page number increment
                        params["page"] = str(pages_fetched)
                        continue

                    next_url = self._get_next_url(data, config)
                    if not next_url:
                        break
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

        except (RobotsDisallowed, RobotsUnreachable) as e:
            logger.warning("api_fetch_refused", source=config.id, error=str(e))
            return FetchResult(content="", url=config.url, error=str(e))

        except Exception as e:
            error = f"{type(e).__name__}: {e}"
            logger.error("api_fetch_error", source=config.id, error=error)
            return FetchResult(content="", url=config.url, error=error)

    def _extract_path(self, data: dict | list, path: str) -> list[dict]:
        """Navigate a dot-separated path into a JSON structure.

        Examples:
            "data" → data["data"]
            "data.results" → data["data"]["results"]
            "." → data (if it's already a list)
        """
        if path == ".":
            return data if isinstance(data, list) else [data]

        current = data
        for key in path.split("."):
            if isinstance(current, dict):
                current = current.get(key, [])
            else:
                return []
        return current if isinstance(current, list) else [current]

    def _get_next_url(self, data: dict, config: SourceConfig) -> str | None:
        """Extract the next page URL from the API response."""
        if not config.fetch.pagination:
            return None

        if config.fetch.pagination.value == "cursor":
            # LinkedEvents style: {"meta": {"next": "https://..."}}
            for path in ["meta.next", "next", "paging.next"]:
                url = self._extract_path(data, path)
                if url and isinstance(url, str):
                    return url
                if url and isinstance(url, list) and url:
                    return url[0] if isinstance(url[0], str) else None

        return None

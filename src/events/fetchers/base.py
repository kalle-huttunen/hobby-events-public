"""Base fetcher protocol and shared utilities."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Protocol

from events.models import SourceConfig


@dataclass
class FetchResult:
    """Raw content fetched from a source."""
    content: str  # HTML, JSON string, or iCal text
    content_type: str = "text/html"  # MIME type hint
    url: str = ""
    pages: list[str] = field(default_factory=list)  # If paginated, all page contents
    status_code: int = 200
    error: str | None = None

    @property
    def ok(self) -> bool:
        return self.error is None and self.status_code < 400


class Fetcher(Protocol):
    """Protocol for all fetchers."""

    async def fetch(self, config: SourceConfig) -> FetchResult: ...

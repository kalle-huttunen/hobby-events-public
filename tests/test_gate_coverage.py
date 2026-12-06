"""Every HTTP request in src/events goes through the request gate."""

from __future__ import annotations

import re
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from events.discovery.classifier import EventPageClassifier
from events.discovery.models import SeedSource, URLCandidate
from events.discovery.prober import SiteProber

SRC = Path(__file__).resolve().parent.parent / "src" / "events"
DIRECT_CALL = re.compile(r"\bclient\.(get|head|post|request)\(")

PAGE = "<html><head><title>Club</title></head><body><h1>12.1.2027 Training</h1></body></html>"


def test_no_direct_http_calls_outside_the_gate():
    gate_file = SRC / "fetchers" / "gate.py"
    offenders = [
        f"{path.relative_to(SRC)}:{n}"
        for path in sorted(SRC.rglob("*.py"))
        if path != gate_file
        for n, line in enumerate(path.read_text().splitlines(), start=1)
        if DIRECT_CALL.search(line)
    ]
    assert offenders == []


class DisallowAll:
    """Site whose robots.txt disallows everything; logs every request path."""

    def __init__(self) -> None:
        self.seen: list[str] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.seen.append(request.url.path)
        if request.url.path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\nDisallow: /")
        return httpx.Response(200, text=PAGE)


def _client_class(site: DisallowAll):
    original = httpx.AsyncClient

    class MockedClient(original):
        def __init__(self, **kwargs):
            kwargs.pop("timeout", None)
            kwargs.pop("follow_redirects", None)
            super().__init__(transport=httpx.MockTransport(site), follow_redirects=True, **kwargs)

    return MockedClient


@pytest.mark.asyncio
async def test_prober_reports_a_disallowed_site_as_unreachable():
    site = DisallowAll()
    with patch("events.discovery.prober.httpx.AsyncClient", _client_class(site)):
        result = await SiteProber().probe("https://club.example/events")
    assert result.reachable is False
    assert site.seen == ["/robots.txt"]


@pytest.mark.asyncio
async def test_classifier_does_not_fetch_a_disallowed_site():
    site = DisallowAll()
    llm = MagicMock()
    llm.messages.create = AsyncMock(side_effect=AssertionError("LLM must not be called"))
    with (
        patch("events.discovery.classifier.AsyncAnthropic", return_value=llm),
        patch("events.discovery.classifier.httpx.AsyncClient", _client_class(site)),
    ):
        classifier = EventPageClassifier()
        result = await classifier.classify(
            URLCandidate(url="https://club.example/", seed_source=SeedSource.MANUAL)
        )
    assert result.has_events is False
    assert site.seen == ["/robots.txt"]
    llm.messages.create.assert_not_called()

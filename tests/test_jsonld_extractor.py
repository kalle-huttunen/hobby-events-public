"""Tests for the JSON-LD extractor."""

from __future__ import annotations

import json
import pytest
import pytest_asyncio

from events.extractors.jsonld import JsonLdExtractor
from events.fetchers.base import FetchResult
from events.models import SourceConfig


def _config(source_id="test-jsonld", city="Helsinki"):
    return SourceConfig(
        id=source_id,
        name="Test",
        url="https://example.com/events",
        fetch={"method": "http"},
        extract={"method": "jsonld"},
        location={"default_city": city},
    )


def _html_with_jsonld(*json_objects: dict) -> str:
    scripts = "\n".join(
        f'<script type="application/ld+json">{json.dumps(obj)}</script>'
        for obj in json_objects
    )
    return f"<html><head>{scripts}</head><body></body></html>"


def _fetch(html: str) -> FetchResult:
    return FetchResult(content=html, content_type="text/html", url="https://example.com/events")


@pytest.fixture
def extractor():
    return JsonLdExtractor()


@pytest.mark.asyncio
async def test_single_event(extractor):
    html = _html_with_jsonld({
        "@type": "Event",
        "name": "Summer Concert",
        "startDate": "2026-07-15T18:00:00",
        "endDate": "2026-07-15T21:00:00",
        "location": {
            "name": "Central Park",
            "address": {"streetAddress": "Mannerheimintie 1", "addressLocality": "Helsinki"},
        },
        "description": "A great summer concert.",
        "offers": {"price": "25", "priceCurrency": "EUR"},
    })
    events = await extractor.extract(_fetch(html), _config())
    assert len(events) == 1
    e = events[0]
    assert e.title == "Summer Concert"
    assert e.start_date == "2026-07-15"
    assert e.start_time == "18:00"
    assert e.end_time == "21:00"
    assert e.location_name == "Central Park"
    assert e.address == "Mannerheimintie 1"
    assert e.city == "Helsinki"
    assert e.price == "25EUR"
    assert e.raw_data["_extract_method"] == "jsonld"


@pytest.mark.asyncio
async def test_graph_wrapper(extractor):
    html = _html_with_jsonld({
        "@context": "https://schema.org",
        "@graph": [
            {"@type": "WebPage", "name": "Events"},
            {"@type": "Event", "name": "Workshop A", "startDate": "2026-06-01"},
            {"@type": "Event", "name": "Workshop B", "startDate": "2026-06-02"},
        ],
    })
    events = await extractor.extract(_fetch(html), _config())
    assert len(events) == 2
    assert events[0].title == "Workshop A"
    assert events[1].title == "Workshop B"


@pytest.mark.asyncio
async def test_no_events(extractor):
    html = _html_with_jsonld(
        {"@type": "Organization", "name": "Test Org"},
        {"@type": "BreadcrumbList", "itemListElement": []},
    )
    events = await extractor.extract(_fetch(html), _config())
    assert len(events) == 0


@pytest.mark.asyncio
async def test_no_jsonld_scripts(extractor):
    events = await extractor.extract(
        _fetch("<html><body><p>No JSON-LD here</p></body></html>"),
        _config(),
    )
    assert len(events) == 0


@pytest.mark.asyncio
async def test_malformed_json(extractor):
    html = '<html><head><script type="application/ld+json">{broken json</script></head><body></body></html>'
    events = await extractor.extract(_fetch(html), _config())
    assert len(events) == 0


@pytest.mark.asyncio
async def test_event_array(extractor):
    html = _html_with_jsonld([
        {"@type": "Event", "name": "Event 1", "startDate": "2026-08-01"},
        {"@type": "Event", "name": "Event 2", "startDate": "2026-08-02"},
    ])
    events = await extractor.extract(_fetch(html), _config())
    assert len(events) == 2


@pytest.mark.asyncio
async def test_missing_title_skipped(extractor):
    html = _html_with_jsonld(
        {"@type": "Event", "name": "", "startDate": "2026-06-01"},
        {"@type": "Event", "name": "Valid", "startDate": "2026-06-02"},
    )
    events = await extractor.extract(_fetch(html), _config())
    assert len(events) == 1
    assert events[0].title == "Valid"


@pytest.mark.asyncio
async def test_location_as_string(extractor):
    html = _html_with_jsonld({
        "@type": "Event",
        "name": "Quick Event",
        "startDate": "2026-09-01",
        "location": "City Hall",
    })
    events = await extractor.extract(_fetch(html), _config())
    assert len(events) == 1
    assert events[0].location_name == "City Hall"


@pytest.mark.asyncio
async def test_default_city_fallback(extractor):
    html = _html_with_jsonld({
        "@type": "Event",
        "name": "No City Event",
        "startDate": "2026-10-01",
    })
    events = await extractor.extract(_fetch(html), _config(city="Turku"))
    assert events[0].city == "Turku"


@pytest.mark.asyncio
async def test_date_only_no_time(extractor):
    html = _html_with_jsonld({
        "@type": "Event",
        "name": "All Day Event",
        "startDate": "2026-06-15",
    })
    events = await extractor.extract(_fetch(html), _config())
    assert events[0].start_date == "2026-06-15"
    assert events[0].start_time is None


@pytest.mark.asyncio
async def test_offers_as_list(extractor):
    html = _html_with_jsonld({
        "@type": "Event",
        "name": "Multi-price",
        "startDate": "2026-07-01",
        "offers": [
            {"price": "15", "priceCurrency": "EUR"},
            {"price": "25", "priceCurrency": "EUR"},
        ],
    })
    events = await extractor.extract(_fetch(html), _config())
    assert events[0].price == "15EUR"


@pytest.mark.asyncio
async def test_failed_fetch(extractor):
    result = FetchResult(content="", url="https://x.com", error="Connection refused")
    events = await extractor.extract(result, _config())
    assert len(events) == 0

"""Tests for the smart extractor (cost funnel cascade)."""

from __future__ import annotations

import json
from unittest.mock import AsyncMock

import pytest

from events.extractors.smart import SmartExtractor
from events.extractors.quality import QualityGate
from events.fetchers.base import FetchResult
from events.models import RawEvent, SourceConfig, ExtractMethod


def _config(template=None):
    extract = {"method": "smart"}
    if template:
        extract["template"] = template
    return SourceConfig(
        id="test-smart",
        name="Test",
        url="https://example.com/events",
        fetch={"method": "http"},
        extract=extract,
        location={"default_city": "Helsinki"},
    )


def _event(title="Test Event", date="15.6.2026", method="test"):
    return RawEvent(
        title=title,
        start_date=date,
        city="Helsinki",
        source_url="https://example.com",
        raw_data={"_extract_method": method},
    )


def _fetch(html: str) -> FetchResult:
    return FetchResult(content=html, content_type="text/html", url="https://example.com/events")


def _jsonld_html():
    """HTML with valid Schema.org Event JSON-LD."""
    event = {
        "@type": "Event",
        "name": "JSON-LD Concert",
        "startDate": "2026-08-01T19:00",
        "location": {"name": "Arena"},
    }
    return f'<html><head><script type="application/ld+json">{json.dumps(event)}</script></head><body></body></html>'


def _plain_html():
    """HTML with event-like content but no structured data."""
    return """<html><body>
    <article><h2>Summer Fest</h2><span>15.6.2026</span></article>
    <article><h2>Winter Gala</h2><span>20.12.2026</span></article>
    </body></html>"""


def _empty_html():
    """HTML with no structured event data but has dates (triggers LLM fallback)."""
    return "<html><body><p>Welcome to our site. Updated 15.6.2026. Check back for events on 20.7.2026.</p></body></html>"


def _truly_empty_html():
    """HTML with no event content and no dates at all."""
    return "<html><body><p>Welcome to our site.</p></body></html>"


@pytest.fixture
def quality_gate():
    return QualityGate(min_events=1, min_score=0.0)


@pytest.fixture
def mock_llm():
    llm = AsyncMock()
    llm.extract = AsyncMock(return_value=[_event("LLM Event", method="llm")])
    return llm


@pytest.fixture
def mock_jsonld():
    from events.extractors.jsonld import JsonLdExtractor
    return JsonLdExtractor()


@pytest.fixture
def mock_css_template():
    from events.extractors.css_template import CssTemplateExtractor
    return CssTemplateExtractor()


def _make_smart(quality_gate, jsonld=None, css=None, llm=None):
    extractors = {}
    if jsonld:
        extractors[ExtractMethod.JSONLD] = jsonld
    if css:
        extractors[ExtractMethod.CSS_TEMPLATE] = css
    if llm:
        extractors[ExtractMethod.LLM] = llm
    return SmartExtractor(extractors=extractors, quality_gate=quality_gate)


@pytest.mark.asyncio
async def test_jsonld_wins_when_available(quality_gate, mock_jsonld, mock_llm):
    smart = _make_smart(quality_gate, jsonld=mock_jsonld, llm=mock_llm)
    events = await smart.extract(_fetch(_jsonld_html()), _config())

    assert len(events) == 1
    assert events[0].title == "JSON-LD Concert"
    assert events[0].raw_data["_extract_method"] == "jsonld"
    mock_llm.extract.assert_not_called()


@pytest.mark.asyncio
async def test_auto_css_when_no_jsonld(quality_gate, mock_jsonld, mock_llm):
    smart = _make_smart(quality_gate, jsonld=mock_jsonld, llm=mock_llm)
    events = await smart.extract(_fetch(_plain_html()), _config())

    # Should find events via auto-CSS (article containers with dates)
    assert len(events) >= 1
    assert events[0].raw_data["_extract_method"] == "auto_css"
    mock_llm.extract.assert_not_called()


@pytest.mark.asyncio
async def test_llm_fallback_when_nothing_works(quality_gate, mock_jsonld, mock_llm):
    smart = _make_smart(quality_gate, jsonld=mock_jsonld, llm=mock_llm)
    events = await smart.extract(_fetch(_empty_html()), _config())

    assert len(events) == 1
    assert events[0].title == "LLM Event"
    mock_llm.extract.assert_called_once()


@pytest.mark.asyncio
async def test_css_template_used_when_configured(quality_gate, mock_jsonld, mock_css_template, mock_llm):
    smart = _make_smart(quality_gate, jsonld=mock_jsonld, css=mock_css_template, llm=mock_llm)

    html = """<html><body>
    <div class="ev"><h3>Templated Event</h3><span class="d">1.5.2026</span></div>
    <div class="ev"><h3>Another One</h3><span class="d">2.5.2026</span></div>
    </body></html>"""

    template = {"container": ".ev", "fields": {"title": "h3", "start_date": ".d"}}
    events = await smart.extract(_fetch(html), _config(template=template))

    assert len(events) == 2
    assert events[0].title == "Templated Event"
    assert events[0].raw_data["_extract_method"] == "css_template"
    mock_llm.extract.assert_not_called()


@pytest.mark.asyncio
async def test_failed_fetch_returns_empty(quality_gate, mock_llm):
    smart = _make_smart(quality_gate, llm=mock_llm)
    result = FetchResult(content="", url="https://x.com", error="Timeout")
    events = await smart.extract(result, _config())
    assert len(events) == 0


@pytest.mark.asyncio
async def test_no_extractors_returns_empty(quality_gate):
    smart = SmartExtractor(extractors={}, quality_gate=quality_gate)
    events = await smart.extract(_fetch(_jsonld_html()), _config())
    assert len(events) == 0


@pytest.mark.asyncio
async def test_llm_events_get_tagged(quality_gate, mock_llm):
    """LLM fallback should tag events with _extract_method=llm."""
    # Make LLM return event without tag
    mock_llm.extract = AsyncMock(return_value=[
        RawEvent(title="Untagged", start_date="1.1.2026", city="Helsinki", source_url="https://x.com"),
    ])
    smart = _make_smart(quality_gate, llm=mock_llm)
    events = await smart.extract(_fetch(_empty_html()), _config())
    assert events[0].raw_data["_extract_method"] == "llm"


@pytest.mark.asyncio
async def test_skip_llm_when_no_dates(quality_gate, mock_llm):
    """If page has no date patterns at all, skip LLM to save money."""
    smart = _make_smart(quality_gate, llm=mock_llm)
    events = await smart.extract(_fetch(_truly_empty_html()), _config())
    assert len(events) == 0
    mock_llm.extract.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("date_text", [
    "15/06/2026",
    "15. kesäkuuta 2026",
    "15. juuni 2026",
    "15. okt. 2026",
    "15 June 2026",
])
async def test_llm_fallback_triggers_on_slash_and_month_name_dates(quality_gate, mock_llm, date_text):
    """Pages with slash or month-name dates must reach the LLM fallback instead of returning empty."""
    html = f"<html><body><div class='content'><p>Kesäleiri järjestetään {date_text} klo 18.</p></div></body></html>"
    smart = _make_smart(quality_gate, llm=mock_llm)
    events = await smart.extract(_fetch(html), _config())
    assert len(events) == 1
    mock_llm.extract.assert_called_once()


@pytest.mark.asyncio
async def test_skip_llm_on_plain_fractions_without_year(quality_gate, mock_llm):
    """Support hours like 24/7 must not trigger LLM fallback on an undated page."""
    html = "<html><body><p>Palvelemme 24/7 ympäri vuoden.</p></body></html>"
    smart = _make_smart(quality_gate, llm=mock_llm)
    events = await smart.extract(_fetch(html), _config())
    assert events == []
    mock_llm.extract.assert_not_called()


def test_clean_html_scopes_slash_and_month_name_dates():
    """clean_html keeps event blocks whose dates use slashes or month names."""
    from events.extractors.html_clean import clean_html

    filler = "<div><p>" + ("Seuran yleistä esittelytekstiä. " * 60) + "</p></div>"
    cards = (
        "<article><h2>Turnaus</h2><p>15/06/2026 klo 10 " + ("ottelu " * 25) + "</p></article>"
        "<article><h2>Kesäleiri</h2><p>15. kesäkuuta 2026 " + ("leiri " * 25) + "</p></article>"
        "<article><h2>Laager</h2><p>15. juuni 2026 " + ("trenn " * 25) + "</p></article>"
    )
    cleaned = clean_html(f"<html><body>{filler}{cards}</body></html>")
    assert "Turnaus" in cleaned
    assert "Kesäleiri" in cleaned
    assert "Laager" in cleaned
    assert "Seuran yleistä esittelytekstiä" not in cleaned

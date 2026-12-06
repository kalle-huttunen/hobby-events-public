"""Tests for the CSS template extractor."""

from __future__ import annotations

import pytest

from events.extractors.css_template import CssTemplateExtractor
from events.fetchers.base import FetchResult
from events.models import SourceConfig


def _config(template=None, css_selector=None):
    extract = {"method": "css_template"}
    if template:
        extract["template"] = template
    if css_selector:
        extract["css_selector"] = css_selector
    return SourceConfig(
        id="test-css",
        name="Test",
        url="https://example.com/events",
        fetch={"method": "http"},
        extract=extract,
        location={"default_city": "Tampere"},
    )


def _fetch(html: str) -> FetchResult:
    return FetchResult(content=html, content_type="text/html", url="https://example.com/events")


SAMPLE_HTML = """
<html><body>
<div class="events">
  <article class="event-card">
    <h2>Summer Camp</h2>
    <span class="date">15.6.2026</span>
    <span class="location">Olympic Stadium</span>
    <span class="price">25€</span>
    <a href="/events/summer-camp">Details</a>
  </article>
  <article class="event-card">
    <h2>Winter Gala</h2>
    <span class="date">20.12.2026</span>
    <span class="location">City Hall</span>
    <a href="/events/winter-gala">Details</a>
  </article>
</div>
</body></html>
"""


@pytest.fixture
def extractor():
    return CssTemplateExtractor()


@pytest.mark.asyncio
async def test_basic_extraction(extractor):
    template = {
        "container": "article.event-card",
        "fields": {
            "title": "h2",
            "start_date": ".date",
            "location_name": ".location",
            "price": ".price",
            "source_url": "a[href]",
        },
    }
    events = await extractor.extract(_fetch(SAMPLE_HTML), _config(template))
    assert len(events) == 2

    e1 = events[0]
    assert e1.title == "Summer Camp"
    assert e1.start_date == "15.6.2026"
    assert e1.location_name == "Olympic Stadium"
    assert e1.price == "25€"
    assert e1.source_url == "https://example.com/events/summer-camp"
    assert e1.city == "Tampere"
    assert e1.raw_data["_extract_method"] == "css_template"

    e2 = events[1]
    assert e2.title == "Winter Gala"
    assert e2.price is None  # Not present in second card


@pytest.mark.asyncio
async def test_no_template_returns_empty(extractor):
    events = await extractor.extract(_fetch(SAMPLE_HTML), _config(template=None))
    assert len(events) == 0


@pytest.mark.asyncio
async def test_no_matching_containers(extractor):
    template = {"container": ".nonexistent-class", "fields": {"title": "h2"}}
    events = await extractor.extract(_fetch(SAMPLE_HTML), _config(template))
    assert len(events) == 0


@pytest.mark.asyncio
async def test_date_from_regex_fallback(extractor):
    html = """
    <html><body>
    <div class="event">
      <h3>Open Day</h3>
      <p>Join us on 5.4.2026 at the studio</p>
    </div>
    </body></html>
    """
    template = {"container": ".event", "fields": {"title": "h3"}}
    events = await extractor.extract(_fetch(html), _config(template))
    assert len(events) == 1
    assert events[0].start_date == "5.4.2026"


@pytest.mark.asyncio
async def test_custom_date_regex(extractor):
    html = """
    <html><body>
    <div class="ev"><span>Event on 2026/07/15</span><h4>Meetup</h4></div>
    </body></html>
    """
    template = {
        "container": ".ev",
        "fields": {"title": "h4"},
        "date_regex": r"\d{4}/\d{2}/\d{2}",
    }
    events = await extractor.extract(_fetch(html), _config(template))
    assert len(events) == 1
    assert events[0].start_date == "2026/07/15"


@pytest.mark.asyncio
async def test_time_datetime_attribute(extractor):
    html = """
    <html><body>
    <div class="event">
      <h2>Workshop</h2>
      <time datetime="2026-05-10T14:00">10.5. klo 14:00</time>
    </div>
    </body></html>
    """
    template = {
        "container": ".event",
        "fields": {"title": "h2", "start_date": "time[datetime]"},
    }
    events = await extractor.extract(_fetch(html), _config(template))
    assert len(events) == 1
    assert events[0].start_date == "2026-05-10T14:00"


@pytest.mark.asyncio
async def test_image_extraction(extractor):
    html = """
    <html><body>
    <div class="card">
      <img src="/img/event.jpg" alt="Event">
      <h3>Photo Event</h3>
      <span>10.8.2026</span>
    </div>
    </body></html>
    """
    template = {
        "container": ".card",
        "fields": {"title": "h3", "image_url": "img[src]"},
    }
    events = await extractor.extract(_fetch(html), _config(template))
    assert len(events) == 1
    assert events[0].image_url == "https://example.com/img/event.jpg"


@pytest.mark.asyncio
async def test_css_selector_scoping(extractor):
    html = """
    <html><body>
    <aside><article class="event-card"><h2>Sidebar Event</h2><span>1.1.2026</span></article></aside>
    <main>
      <article class="event-card"><h2>Main Event</h2><span>2.2.2026</span></article>
    </main>
    </body></html>
    """
    template = {"container": "article.event-card", "fields": {"title": "h2"}}
    events = await extractor.extract(
        _fetch(html), _config(template, css_selector="main")
    )
    assert len(events) == 1
    assert events[0].title == "Main Event"


@pytest.mark.asyncio
async def test_skip_no_title_no_date(extractor):
    html = """
    <html><body>
    <div class="item"><p>Just some text</p></div>
    <div class="item"><h3>Real Event</h3><span>5.5.2026</span></div>
    </body></html>
    """
    template = {"container": ".item", "fields": {"title": "h3"}}
    events = await extractor.extract(_fetch(html), _config(template))
    assert len(events) == 1
    assert events[0].title == "Real Event"


@pytest.mark.asyncio
async def test_failed_fetch(extractor):
    result = FetchResult(content="", url="https://x.com", error="Timeout")
    events = await extractor.extract(result, _config(template={"container": "div"}))
    assert len(events) == 0

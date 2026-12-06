"""Tests for the REST API.

The search tests run against a real PostgreSQL + PostGIS database and are
skipped unless EVENTS_TEST_DATABASE_URL names one (see tests/test_db.py).
"""

from __future__ import annotations

import os

import httpx
import pytest
import pytest_asyncio

from events import api
from events.db import EventDatabase
from events.models import RawEvent, SourceConfig
from events.pipeline.normalize import normalize_event

TEST_DSN = os.environ.get("EVENTS_TEST_DATABASE_URL")
postgres = pytest.mark.skipif(not TEST_DSN, reason="EVENTS_TEST_DATABASE_URL not set")


def _event(title: str, city: str, country: str | None):
    config = SourceConfig(
        id=f"src-{title.split()[0].lower()}", name="Test", url="https://src.example/",
        fetch={"method": "http"}, extract={"method": "llm"},
        location={"default_city": city, "country": country, "geocode": False},
    )
    event = normalize_event(RawEvent(title=title, start_date="2027-06-15"), config)
    assert event is not None
    return event


@pytest_asyncio.fixture
async def search_db():
    db = EventDatabase(dsn=TEST_DSN)
    await db.connect()
    async with db._pool.acquire() as conn:
        await conn.execute("DROP TABLE IF EXISTS events CASCADE")
    await db.init_schema()
    await db.upsert_batch([
        _event("Kesäleiri lapsille", "Kuopio", None),          # Finland, the default
        _event("Tai poksi treening algajatele", "Tartu", "estonia"),
        _event("Basketbola nometne bērniem", "Rīga", "latvia"),  # no country config
    ])
    api._db = db
    try:
        yield db
    finally:
        api._db = None
        await db.close()


async def _search(q: str) -> list[str]:
    transport = httpx.ASGITransport(app=api.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.get("/api/v1/events", params={"q": q, "from_date": "2027-01-01"})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["count"] == len(body["events"])
    return sorted(e["title"] for e in body["events"])


@postgres
@pytest.mark.asyncio
async def test_estonian_event_is_found_by_a_word_finnish_search_drops(search_db):
    # "tai" (Thai, as in Tai poks) is a stop word ("or") in the Finnish
    # configuration, so a Finnish-only search dropped it and found nothing.
    assert await _search("tai") == ["Tai poksi treening algajatele"]


@postgres
@pytest.mark.asyncio
async def test_finnish_event_is_found_by_an_inflected_form(search_db):
    assert await _search("kesäleirille") == ["Kesäleiri lapsille"]


@postgres
@pytest.mark.asyncio
async def test_event_of_a_country_without_configuration_is_found_as_written(search_db):
    assert await _search("nometne") == ["Basketbola nometne bērniem"]

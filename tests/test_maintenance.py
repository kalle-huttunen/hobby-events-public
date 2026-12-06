"""Tests for source health monitoring and maintenance."""

from __future__ import annotations

import os
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import httpx
import pytest
import yaml

from events.adapter import AdapterRegistry
from events.db import EventDatabase
from events.maintenance import HealthChecker, categorize_error


class TestCategorizeError:
    def test_timeout(self):
        assert categorize_error("TimeoutError: read timed out") == "timeout"
        assert categorize_error("httpx.ReadTimeout: timed out") == "timeout"
        assert categorize_error("ConnectTimeout after 10s") == "timeout"

    def test_dns(self):
        assert categorize_error("getaddrinfo failed: Name or service not known") == "dns"
        assert categorize_error("DNS lookup failed for example.fi") == "dns"
        assert categorize_error("Could not resolve host") == "dns"

    def test_ssl(self):
        assert categorize_error("SSLError: certificate verify failed") == "ssl"
        assert categorize_error("SSL: CERTIFICATE_VERIFY_FAILED") == "ssl"
        assert categorize_error("TLS handshake error") == "ssl"

    def test_http_404(self):
        assert categorize_error("HTTP 404 Not Found") == "http_404"
        assert categorize_error("Status 404") == "http_404"

    def test_http_403(self):
        assert categorize_error("403 Forbidden") == "http_403"

    def test_http_5xx(self):
        assert categorize_error("502 Bad Gateway") == "http_5xx"
        assert categorize_error("500 Internal Server Error") == "http_5xx"
        assert categorize_error("503 Service Unavailable") == "http_5xx"

    def test_connection(self):
        assert categorize_error("ConnectionRefusedError: [Errno 111]") == "connection"
        assert categorize_error("Connection reset by peer") == "connection"

    def test_parse(self):
        assert categorize_error("JSONDecodeError: Expecting value") == "parse"
        assert categorize_error("lxml.etree.XMLSyntaxError") == "parse"
        assert categorize_error("Failed to extract events from HTML") == "parse"

    def test_unknown(self):
        assert categorize_error("Something completely unexpected") == "unknown"
        assert categorize_error("") == "unknown"


class TestGenerateReport:
    def test_generates_report_with_categories(self):
        checker = HealthChecker.__new__(HealthChecker)
        stats = {
            "healthy": 10,
            "failing": 3,
            "stale": 2,
            "chronic_failures": 1,
            "total_sources": 15,
            "summary": [
                {
                    "source_id": "broken-dns",
                    "consecutive_failures": 5,
                    "success_pct": 0,
                    "last_errors": ["getaddrinfo failed: Name or service not known"],
                },
                {
                    "source_id": "ssl-expired",
                    "consecutive_failures": 3,
                    "success_pct": 30,
                    "last_errors": ["SSLError: certificate verify failed"],
                },
                {
                    "source_id": "healthy-source",
                    "consecutive_failures": 0,
                    "success_pct": 100,
                    "last_errors": [],
                },
            ],
            "chronic": [],
        }

        report = checker.generate_report(stats)

        assert report["total_sources"] == 15
        assert report["healthy"] == 10
        assert report["failing"] == 3
        assert "dns" in report["by_error_category"]
        assert "ssl" in report["by_error_category"]
        assert len(report["by_error_category"]["dns"]) == 1
        assert report["by_error_category"]["dns"][0]["source_id"] == "broken-dns"
        assert len(report["recommended_actions"]) >= 2

    def test_empty_summary_produces_empty_report(self):
        checker = HealthChecker.__new__(HealthChecker)
        stats = {
            "healthy": 0, "failing": 0, "stale": 0,
            "chronic_failures": 0, "total_sources": 0,
            "summary": [], "chronic": [],
        }

        report = checker.generate_report(stats)

        assert report["by_error_category"] == {}
        assert report["recommended_actions"] == []


class TestCheckUrls:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("scheme", ["webcal", "webcals"])
    async def test_webcal_source_is_checked_over_https(self, tmp_path, scheme):
        # IcalFetcher fetches webcal:// and webcals:// over https, so the URL
        # check must too; httpx refuses the raw scheme and the source would be
        # reported unreachable although the pipeline fetches it fine.
        from unittest.mock import patch

        import httpx

        (tmp_path / "cal.yaml").write_text(
            f"id: cal\nname: Cal\nurl: {scheme}://club.example/cal.ics\n"
            "fetch: {method: ical}\nextract: {method: ical}\n"
        )
        seen: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(f"{request.method} {request.url}")
            return httpx.Response(404 if request.url.path == "/robots.txt" else 200)

        real_client = httpx.AsyncClient
        with patch(
            "events.maintenance.httpx.AsyncClient",
            lambda **kw: real_client(transport=httpx.MockTransport(handler), **kw),
        ):
            results = await HealthChecker(db=None, config_dir=str(tmp_path)).check_urls()

        assert [(r["reachable"], r["status_code"], r["error"]) for r in results] == [(True, 200, None)]
        assert results[0]["url"] == f"{scheme}://club.example/cal.ics"
        assert "HEAD https://club.example/cal.ics" in seen


# ---------------------------------------------------------------------------
# Silent sources: successful runs that bring no event
# ---------------------------------------------------------------------------

TEST_DSN = os.environ.get("EVENTS_TEST_DATABASE_URL")
postgres = pytest.mark.skipif(not TEST_DSN, reason="EVENTS_TEST_DATABASE_URL not set")


def _write_source(dir_, sid: str, extract: str = "ical", enabled: bool = True, url: str | None = None):
    fetch = {"ical": "ical", "llm": "http", "smart": "http", "json_map": "api"}[extract]
    (dir_ / f"{sid}.yaml").write_text(yaml.dump({
        "id": sid, "name": sid, "url": url or f"https://{sid}.example/tapahtumat/?ical=1",
        "fetch": {"method": fetch}, "extract": {"method": extract},
        "location": {"default_city": "Kuopio", "geocode": False}, "enabled": enabled,
    }))


class _SilentDb:
    def __init__(self, rows):
        self.rows = rows
        self.days = None

    async def get_silent_sources(self, days):
        self.days = days
        return self.rows


@pytest.mark.asyncio
async def test_silent_sources_keep_enabled_ones_and_skip_unchanged_hashed_pages(tmp_path):
    now = datetime.now(UTC)
    long_ago = now - timedelta(days=60)
    for sid, extract in [("empty-feed", "ical"), ("quiet-page", "llm"), ("unchanged-page", "smart")]:
        _write_source(tmp_path, sid, extract)
    _write_source(tmp_path, "switched-off", "ical", enabled=False)
    rows = [
        # An iCal feed that answered nothing for 60 days.
        {"source_id": "empty-feed", "last_events_at": None, "recent_runs": 30, "page_last_changed": None},
        # A page that changed 40 days ago and has given nothing since.
        {"source_id": "quiet-page", "last_events_at": long_ago, "recent_runs": 8,
         "page_last_changed": now - timedelta(days=40)},
        # An unchanged page: its last extraction (after the change) found events.
        {"source_id": "unchanged-page", "last_events_at": long_ago + timedelta(seconds=5),
         "recent_runs": 8, "page_last_changed": long_ago},
        {"source_id": "switched-off", "last_events_at": None, "recent_runs": 30, "page_last_changed": None},
        {"source_id": "deleted-config", "last_events_at": None, "recent_runs": 30, "page_last_changed": None},
    ]
    db = _SilentDb(rows)
    silent = await HealthChecker(db, config_dir=str(tmp_path), silent_days=21).get_silent_sources()

    assert db.days == 21
    assert [r["source_id"] for r in silent] == ["empty-feed", "quiet-page"]


def test_report_lists_silent_sources():
    checker = HealthChecker.__new__(HealthChecker)
    stats = {
        "healthy": 1, "failing": 0, "stale": 0, "chronic_failures": 0, "total_sources": 1,
        "summary": [], "chronic": [], "silent_days": 30,
        "silent": [{"source_id": "empty-feed", "last_events_at": None, "recent_runs": 30}],
    }
    report = checker.generate_report(stats)
    assert report["silent_days"] == 30
    assert report["silent_sources"] == [
        {"source_id": "empty-feed", "last_events_at": None, "recent_runs": 30},
    ]


@postgres
@pytest.mark.asyncio
async def test_source_that_keeps_answering_an_empty_feed_is_reported_silent(tmp_path):
    # An Events Calendar feed answers an empty 200 body when nothing is upcoming,
    # and a broken month-view URL answers the same. Each run succeeds with no
    # events, so no failure count ever notices. After 30 days of that the source
    # must show up in the health check, and stay enabled.
    empty, busy, fresh = "silent-empty-feed", "silent-busy-feed", "silent-new-feed"
    for sid in (empty, busy, fresh):
        _write_source(tmp_path, sid, "ical")
    db = EventDatabase(dsn=TEST_DSN)
    await db.connect()
    try:
        await db.init_schema()
        async with db._pool.acquire() as conn:
            await conn.execute(
                "DELETE FROM source_runs WHERE source_id = ANY($1::text[])", [empty, busy, fresh],
            )

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/robots.txt":
                return httpx.Response(404)
            return httpx.Response(200, text="", headers={"content-type": "text/html"})

        real_client = httpx.AsyncClient
        registry = AdapterRegistry(config_dir=tmp_path, db=db)
        registry.load_configs()
        with patch(
            "events.fetchers.ical.httpx.AsyncClient",
            lambda **kw: real_client(transport=httpx.MockTransport(handler), **kw),
        ):
            for _ in range(5):
                result = await registry.run_source(empty)
                assert result.errors == [] and result.raw_count == 0
            await registry.run_source(fresh)

        async with db._pool.acquire() as conn:
            # Spread the five empty runs over the last 40 days, nine days apart.
            await conn.execute(
                """
                UPDATE source_runs r SET started_at = NOW() - make_interval(days => (40 - 9 * n.k)::int)
                FROM (SELECT id, ROW_NUMBER() OVER (ORDER BY id) - 1 AS k
                      FROM source_runs WHERE source_id = $1) n
                WHERE r.id = n.id
                """,
                empty,
            )
        # A feed that brought events 10 days ago and nothing since is not silent.
        await db.record_run(busy, 0.1, 12, 12, 0, 12, 0, [], True)
        await db.record_run(busy, 0.1, 0, 0, 0, 0, 0, [], True)
        async with db._pool.acquire() as conn:
            await conn.execute(
                "UPDATE source_runs SET started_at = NOW() - interval '40 days' "
                "WHERE source_id = $1 AND raw_count = 0", busy,
            )
            await conn.execute(
                "UPDATE source_runs SET started_at = NOW() - interval '10 days' "
                "WHERE source_id = $1 AND raw_count > 0", busy,
            )

        checker = HealthChecker(db, config_dir=str(tmp_path))
        silent = [r for r in await checker.get_silent_sources() if r["source_id"].startswith("silent-")]
        assert [(r["source_id"], r["last_events_at"]) for r in silent] == [(empty, None)]
        # Runs 40, 31, 22, 13 and 4 days ago: three fall in the 30-day window.
        assert silent[0]["recent_runs"] == 3

        # A source that has run for under 30 days is not judged yet, and the
        # silent one is not switched off.
        assert await checker.disable_chronic_failures() == []
        assert yaml.safe_load((tmp_path / f"{empty}.yaml").read_text())["enabled"] is True
    finally:
        await db.close()

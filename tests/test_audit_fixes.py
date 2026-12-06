"""Regression tests for security, correctness, and operational audit fixes."""

from __future__ import annotations

from datetime import UTC, datetime

import httpx
import pytest
import yaml

from events.api import _parse_date, _row_to_event
from events.config_generator import generate_config_yaml
from events.extractors.html_clean import DATE_RE
from events.extractors.ical import _too_dense
from events.extractors.jsonld import JsonLdExtractor
from events.extractors.llm import LlmExtractor
from events.extractors.quality import QualityGate
from events.extractors.smart import SmartExtractor
from events.fetchers.base import FetchResult
from events.fetchers.gate import (
    FetchGate,
    ResponseTooLargeError,
    UnsafeUrlError,
    validate_public_url,
)
from events.fetchers.ical import IcalFetcher
from events.models import EventCategory, ExtractMethod, RawEvent, SourceConfig
from events.outreach.mailer import _extract_source_id
from events.pipeline.normalize import normalize_event


def _source(country: str = "finland") -> SourceConfig:
    return SourceConfig(
        id="audit-src",
        name="Audit Source",
        url="https://club.example/events",
        fetch={"method": "http"},
        extract={"method": "smart"},
        location={"default_city": "Helsinki", "country": country, "geocode": False},
    )


class TestModelsAndSecurity:
    def test_source_config_rejects_path_traversal_id(self):
        with pytest.raises(ValueError):
            SourceConfig(
                id="../countries/finland",
                name="Bad",
                url="https://club.example/events",
                fetch={"method": "http"},
                extract={"method": "smart"},
            )

    def test_source_config_rejects_file_scheme(self):
        with pytest.raises(ValueError):
            SourceConfig(
                id="bad-scheme",
                name="Bad",
                url="file:///etc/passwd",
                fetch={"method": "http"},
                extract={"method": "smart"},
            )

    @pytest.mark.parametrize("url", [
        "http://127.0.0.1/admin",
        "http://169.254.169.254/latest/meta-data/",
        "http://10.0.0.1/internal",
        "http://100.64.0.1/cgnat",
        "http://[::1/malformed",
        "http://localhost:8000/api/v1/health",
        "file:///etc/passwd",
    ])
    def test_validate_public_url_blocks_ssrf(self, url):
        with pytest.raises(UnsafeUrlError):
            validate_public_url(url)

    @pytest.mark.asyncio
    async def test_gate_handles_real_gzip_response_without_double_decompression(self, monkeypatch):
        import gzip
        import threading
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        monkeypatch.setenv("EVENTS_ALLOW_PRIVATE_URLS", "1")
        payload = b"<html><body><p>Gzip Event 15.7.2026</p></body></html>"
        compressed = gzip.compress(payload)

        class GzHandler(BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Encoding", "gzip")
                self.send_header("Content-Length", str(len(compressed)))
                self.end_headers()
                self.wfile.write(compressed)

            def log_message(self, *_args):
                pass

        srv = ThreadingHTTPServer(("127.0.0.1", 0), GzHandler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            async with httpx.AsyncClient(timeout=5.0) as client:
                resp = await FetchGate(min_delay=0.0, retries=0).get(
                    client, f"http://127.0.0.1:{srv.server_port}/events", check_robots=False
                )
            assert resp.status_code == 200
            assert "Gzip Event 15.7.2026" in resp.text
        finally:
            srv.shutdown()
            srv.server_close()

    @pytest.mark.asyncio
    async def test_gate_enforces_response_byte_cap(self):
        big = b"x" * (16 * 1024 * 1024)
        client = httpx.AsyncClient(transport=httpx.MockTransport(lambda req: httpx.Response(200, content=big)))
        async with client:
            with pytest.raises(ResponseTooLargeError):
                await FetchGate(min_delay=0.0, retries=0).get(client, "https://club.example/big", check_robots=False)

    def test_outreach_subject_rejects_path_traversal_source_id(self):
        assert _extract_source_id("Re: [Outreach:../countries/finland] Hi") is None
        assert _extract_source_id("Re: [Outreach:valid-source-1] Hi") == "valid-source-1"

    def test_config_generator_sanitizes_comments_and_defaults_disabled(self):
        yml = generate_config_yaml(
            "https://www.club.example/events",
            {
                "source_name": "Club\nenabled: true",
                "fetch_method": "api",
                "extract_method": "json_map",
                "api_url": "/wp-json/wp/v2/events?per_page=25&status=publish",
                "notes": "line1\u2028evil_key: injected",
            },
        )
        parsed = yaml.safe_load(yml)
        assert parsed["enabled"] is False
        assert "evil_key" not in parsed
        assert parsed["api"]["params"] == {"per_page": "25", "status": "publish"}


class TestNormalizationFixes:
    def test_ends_at_is_none_when_no_end_provided(self):
        raw = RawEvent(title="Evening Class", start_date="2026-07-15", start_time="18:00")
        ev = normalize_event(raw, _source())
        assert ev is not None
        assert ev.starts_at == datetime(2026, 7, 15, 18, 0)
        assert ev.ends_at is None
        assert ev.timezone == "Europe/Helsinki"

    def test_estonian_o_tilde_keywords_match(self):
        raw = RawEvent(title="Võrkpall ja rattasõit", start_date="15. juuni 2026")
        ev = normalize_event(raw, _source(country="estonia"))
        assert ev is not None
        assert ev.starts_at == datetime(2026, 6, 15, 0, 0)
        assert EventCategory.SPORTS in ev.categories

    def test_finnish_and_estonian_month_names_parse(self):
        fi = normalize_event(RawEvent(title="Kurssi", start_date="15. kesäkuuta 2026"), _source("finland"))
        ee = normalize_event(RawEvent(title="Koolitus", start_date="15. märts 2026"), _source("estonia"))
        same_range = normalize_event(RawEvent(title="Leiri", start_date="15.-17.6.2026"), _source("finland"))
        loc_range = normalize_event(RawEvent(title="Leiri", start_date="15. - 17. kesäkuuta 2027"), _source("finland"))
        timed_tail = normalize_event(RawEvent(title="Ilta", start_date="15.6.2026 klo 18.00 alkaen"), _source("finland"))
        assert fi is not None and fi.starts_at == datetime(2026, 6, 15, 0, 0)
        assert ee is not None and ee.starts_at == datetime(2026, 3, 15, 0, 0)
        assert same_range is not None and same_range.starts_at == datetime(2026, 6, 15, 0, 0)
        assert loc_range is not None and loc_range.starts_at == datetime(2027, 6, 15, 0, 0)
        assert timed_tail is not None and (timed_tail.starts_at, timed_tail.is_all_day) == (
            datetime(2026, 6, 15, 18, 0),
            False,
        )

    def test_price_ranges_and_child_free_notes(self):
        from events.pipeline.normalize import _parse_price

        assert _parse_price("15 €, lapset maksuton") == ("15 €, lapset maksuton", 1500, False)
        assert _parse_price("25-40 €") == ("25-40 €", 2500, False)
        assert _parse_price("Free entry")[2] is True

    def test_blank_title_rejected_and_bad_time_kept(self):
        assert normalize_event(RawEvent(title="   ", start_date="2026-07-15"), _source()) is None
        ev = normalize_event(RawEvent(title="Workshop", start_date="2026-07-15", start_time="TBD"), _source())
        assert ev is not None
        assert ev.starts_at == datetime(2026, 7, 15, 0, 0)
        assert ev.is_all_day is True


class TestExtractorFixes:
    def test_yearless_date_regex_matches_dates_and_ignores_versions(self):
        assert DATE_RE.search("15.6. klo 18") is not None
        assert DATE_RE.search("<p>15.6.</p>") is not None
        assert DATE_RE.search("v1.2.3 release") is None

    @pytest.mark.asyncio
    async def test_smart_auto_css_passes_default_quality_gate(self):
        html = """
        <html><body>
          <div class="event-card"><h3>Summer Camp</h3><span>15.6.2026</span></div>
          <div class="event-card"><h3>Autumn Camp</h3><span>20.9.2026</span></div>
        </body></html>
        """
        smart = SmartExtractor(extractors={}, quality_gate=QualityGate())
        events = await smart.extract(FetchResult(content=html, url="https://club.example/events"), _source())
        assert len(events) == 2

    def test_quality_gate_rejects_undated_and_noisy_batches(self):
        gate = QualityGate(min_score=0.0)
        assert not gate.check([RawEvent(title="Undated Event")]).passed
        noisy = [RawEvent(title="Valid Event", start_date="2026-07-15")] + [RawEvent(title="") for _ in range(5)]
        assert not gate.check(noisy).passed

    @pytest.mark.asyncio
    async def test_jsonld_price_zero_and_non_event_exclusion(self):
        html = """
        <html><head><script type="application/ld+json">
        [
          {"@type": "EventVenue", "name": "Hall"},
          {"@type": "ItemList", "itemListElement": [
            {"@type": "ListItem", "item": {
              "@type": "Event",
              "name": "Free Concert",
              "startDate": "2026-07-15T18:00:00+03:00",
              "offers": {"price": 0, "priceCurrency": "EUR"}
            }}
          ]}
        ]
        </script></head></html>
        """
        events = await JsonLdExtractor().extract(FetchResult(content=html, url="https://club.example/events"), _source())
        assert len(events) == 1
        assert events[0].title == "Free Concert"
        assert events[0].price == "0EUR"
        assert JsonLdExtractor._split_datetime("Tuesday 15 July 2026") == ("Tuesday 15 July 2026", None)

    def test_llm_parser_handles_single_line_fence_and_trailing_prose(self):
        assert LlmExtractor._parse_json_response("```[]```") == []
        assert LlmExtractor._parse_json_response("[]\nNo future events found.") == []
        assert LlmExtractor._parse_json_response('{"title": "A", "categories": ["sports"]}') == [
            {"title": "A", "categories": ["sports"]}
        ]

    def test_ical_too_dense_not_bypassed_by_bysetpos(self):
        from icalendar import Calendar

        ics = (
            "BEGIN:VCALENDAR\nVERSION:2.0\nBEGIN:VEVENT\nUID:dos@example\n"
            "DTSTART:20260701T000000Z\nSUMMARY:Dense\n"
            "RRULE:FREQ=DAILY;BYHOUR=0,1,2,3,4,5,6,7,8,9;BYMINUTE=0,1,2,3,4,5,6,7,8,9,"
            "10,11,12,13,14,15,16,17,18,19,20,21,22,23,24,25,26,27,28,29,30,31,32,33,34,35,36,37,38,39,40;BYSETPOS=1\n"
            "END:VEVENT\nEND:VCALENDAR\n"
        )
        cal = Calendar.from_ical(ics)
        assert _too_dense(list(cal.walk("VEVENT"))) is not None

    @pytest.mark.asyncio
    async def test_ical_fetcher_accepts_utf8_bom(self, monkeypatch):
        bom_ics = "\ufeffBEGIN:VCALENDAR\nVERSION:2.0\nEND:VCALENDAR\n"
        cfg = SourceConfig(
            id="bom-ics", name="BOM", url="https://club.example/cal.ics",
            fetch={"method": "ical"}, extract={"method": "ical"},
        )
        real_client = httpx.AsyncClient
        monkeypatch.setattr(
            "events.fetchers.ical.httpx.AsyncClient",
            lambda **kw: real_client(
                transport=httpx.MockTransport(
                    lambda req: httpx.Response(404 if req.url.path == "/robots.txt" else 200, text=bom_ics)
                ),
                **kw,
            ),
        )
        res = await IcalFetcher().fetch(cfg)
        assert res.ok
        assert res.content.startswith("BEGIN:VCALENDAR")


class TestApiFixes:
    def test_parse_date_end_of_day_and_offset_conversion(self):
        from zoneinfo import ZoneInfo

        expected_eod = datetime(2026, 6, 2, 0, 0, tzinfo=ZoneInfo("Europe/Helsinki")).astimezone(UTC)
        assert _parse_date("2026-06-01", end_of_day=True) == expected_eod
        assert _parse_date("2026-06-01T10:00:00+03:00") == datetime(2026, 6, 1, 7, 0, tzinfo=UTC)

    @pytest.mark.asyncio
    async def test_upcoming_events_restored_in_country_timezone_on_utc_host(self, monkeypatch):
        from events.db import EventDatabase

        monkeypatch.setenv("TZ", "UTC")

        class _Pool:
            def acquire(self):
                class _Ctx:
                    async def __aenter__(self):
                        return self

                    async def __aexit__(self, *args):
                        pass

                    async def fetch(self, _sql):
                        # 15:00 UTC == 18:00 Europe/Helsinki summer time
                        return [{
                            "title": "Iltatreeni",
                            "starts_at": datetime(2026, 7, 15, 15, 0, tzinfo=UTC),
                            "is_all_day": False,
                            "city": "Helsinki",
                            "source_id": "fi-club",
                            "source_url": "https://club.example/e",
                            "timezone": "Europe/Helsinki",
                            "country": "finland",
                        }]

                return _Ctx()

        db = EventDatabase()
        db._pool = _Pool()
        loaded = await db.get_upcoming_events()
        assert len(loaded) == 1
        assert loaded[0].starts_at == datetime(2026, 7, 15, 18, 0)

    @pytest.mark.asyncio
    async def test_json_map_integer_euros_vs_cents(self):
        import json

        from events.extractors.json_map import JsonMapExtractor

        euro_cfg = SourceConfig(
            id="euro-api",
            name="Euro API",
            url="https://api.example/events",
            fetch={"method": "api"},
            extract={"method": "json_map"},
            api={
                "base_url": "https://api.example",
                "endpoint": "/events",
                "response_path": ".",
                "field_map": {"title": "title", "start_date": "date", "price": "price", "source_url": "url"},
            },
        )
        cents_cfg = euro_cfg.model_copy(
            update={"api": euro_cfg.api.model_copy(update={"price_in_cents": True})}
        )
        payload = json.dumps([{"title": "Workshop", "date": "2026-07-15", "price": 25, "url": "/ev/1"}])
        fr = FetchResult(content=payload, content_type="application/json", url=euro_cfg.url)
        ev_eur = (await JsonMapExtractor().extract(fr, euro_cfg))[0]
        ev_cnt = (await JsonMapExtractor().extract(fr, cents_cfg))[0]
        assert ev_eur.price == "25.00€"
        assert ev_eur.source_url == "https://api.example/ev/1"
        assert ev_cnt.price == "0.25€"

    def test_row_to_event_handles_null_booleans_and_categories(self):
        ev = _row_to_event({
            "title": "Test",
            "starts_at": datetime(2026, 6, 1, 10, 0, tzinfo=UTC),
            "city": "Helsinki",
            "is_all_day": None,
            "is_free": None,
            "categories": None,
            "source_id": "s",
            "source_url": "https://club.example/e",
        })
        assert ev.is_all_day is False
        assert ev.is_free is False
        assert ev.categories == []
        assert ExtractMethod.SMART == "smart"

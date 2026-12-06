"""Tests for extractors — json_map, ical."""

from __future__ import annotations

import json
import time
from datetime import date, timedelta

import pytest
from structlog.testing import capture_logs

from events.models import SourceConfig, RawEvent
from events.fetchers.base import FetchResult
from events.extractors.json_map import JsonMapExtractor
from events.extractors.ical import MAX_OCCURRENCES, RECURRENCE_WINDOW_DAYS, IcalExtractor


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

@pytest.fixture
def api_config() -> SourceConfig:
    return SourceConfig(
        id="test-api",
        name="Test API",
        url="https://api.example.com/events",
        fetch={"method": "api"},
        extract={"method": "json_map"},
        api={
            "base_url": "https://api.example.com",
            "endpoint": "/events",
            "params": {},
            "response_path": "data",
            "field_map": {
                "title": "name.fi|name.en",
                "description": "description.fi",
                "start_date": "start_time",
                "end_date": "end_time",
                "location_name": "location.name.fi",
                "address": "location.street_address.fi",
                "city": "location.address_locality.fi",
                "image_url": "images.0.url",
                "source_url": "@id",
            },
        },
        location={"default_city": "Helsinki", "geocode": False},
        tags=["culture"],
    )


@pytest.fixture
def ical_config() -> SourceConfig:
    return SourceConfig(
        id="test-ical",
        name="Test iCal",
        url="https://example.com/calendar.ics",
        fetch={"method": "ical"},
        extract={"method": "ical"},
        location={"default_city": "Kuopio", "geocode": False},
        tags=["sports"],
    )


SAMPLE_LINKEDEVENTS_ITEM = {
    "@id": "https://api.hel.fi/linkedevents/v1/event/hel:123/",
    "name": {"fi": "Kesäkonsertti", "en": "Summer Concert"},
    "description": {"fi": "Hieno konsertti puistossa."},
    "start_time": "2026-07-15T18:00:00Z",
    "end_time": "2026-07-15T21:00:00Z",
    "location": {
        "name": {"fi": "Esplanadin puisto"},
        "street_address": {"fi": "Pohjoisesplanadi 1"},
        "address_locality": {"fi": "Helsinki"},
    },
    "images": [{"url": "https://img.example.com/photo.jpg"}],
}

SAMPLE_ICAL = """\
BEGIN:VCALENDAR
VERSION:2.0
BEGIN:VEVENT
DTSTART:20260715T180000Z
DTEND:20260715T210000Z
SUMMARY:Judoleiri
DESCRIPTION:Kesän judoleiri\\nKaikille avoin
LOCATION:Judosali
ORGANIZER:Judoliitto
END:VEVENT
BEGIN:VEVENT
DTSTART;VALUE=DATE:20260801
SUMMARY:Päivän mittainen tapahtuma
LOCATION:Kaupungintalo
END:VEVENT
END:VCALENDAR
"""


# ---------------------------------------------------------------------------
# JsonMapExtractor
# ---------------------------------------------------------------------------

class TestJsonMapExtractor:
    @pytest.mark.asyncio
    async def test_basic_extraction(self, api_config):
        fetch_result = FetchResult(
            content=json.dumps([SAMPLE_LINKEDEVENTS_ITEM]),
            content_type="application/json",
            url="https://api.example.com/events",
        )
        extractor = JsonMapExtractor()
        events = await extractor.extract(fetch_result, api_config)

        assert len(events) == 1
        event = events[0]
        assert event.title == "Kesäkonsertti"
        assert event.description == "Hieno konsertti puistossa."
        # A UTC time keeps its zone for normalization (21:00 Finnish summer time).
        assert event.start_date == "2026-07-15T18:00:00Z"
        assert event.start_time == "18:00"
        assert event.end_date == "2026-07-15T21:00:00Z"
        assert event.end_time == "21:00"
        assert event.location_name == "Esplanadin puisto"
        assert event.address == "Pohjoisesplanadi 1"
        assert event.city == "Helsinki"
        assert event.image_url == "https://img.example.com/photo.jpg"

    @pytest.mark.asyncio
    async def test_fallback_chain(self, api_config):
        """name.fi|name.en should fall back to English when Finnish is missing."""
        item = {**SAMPLE_LINKEDEVENTS_ITEM, "name": {"en": "Only English"}}
        fetch_result = FetchResult(
            content=json.dumps([item]),
            content_type="application/json",
            url="https://api.example.com/events",
        )
        extractor = JsonMapExtractor()
        events = await extractor.extract(fetch_result, api_config)

        assert len(events) == 1
        assert events[0].title == "Only English"

    @pytest.mark.asyncio
    async def test_default_city_applied(self, api_config):
        """When location.address_locality is missing, default_city is used."""
        item = {**SAMPLE_LINKEDEVENTS_ITEM}
        item["location"] = {"name": {"fi": "Somewhere"}}
        fetch_result = FetchResult(
            content=json.dumps([item]),
            content_type="application/json",
            url="https://api.example.com/events",
        )
        extractor = JsonMapExtractor()
        events = await extractor.extract(fetch_result, api_config)

        assert events[0].city == "Helsinki"

    @pytest.mark.asyncio
    async def test_error_result_returns_empty(self, api_config):
        fetch_result = FetchResult(
            content="", url="https://api.example.com", error="timeout"
        )
        extractor = JsonMapExtractor()
        events = await extractor.extract(fetch_result, api_config)
        assert events == []

    @pytest.mark.asyncio
    async def test_invalid_json_returns_empty(self, api_config):
        fetch_result = FetchResult(
            content="not json", content_type="application/json",
            url="https://api.example.com",
        )
        extractor = JsonMapExtractor()
        events = await extractor.extract(fetch_result, api_config)
        assert events == []

    @pytest.mark.asyncio
    async def test_multiple_items(self, api_config):
        items = [SAMPLE_LINKEDEVENTS_ITEM, {**SAMPLE_LINKEDEVENTS_ITEM, "name": {"fi": "Toinen"}}]
        fetch_result = FetchResult(
            content=json.dumps(items),
            content_type="application/json",
            url="https://api.example.com/events",
        )
        extractor = JsonMapExtractor()
        events = await extractor.extract(fetch_result, api_config)
        assert len(events) == 2
        assert events[1].title == "Toinen"

    @pytest.mark.asyncio
    async def test_datetime_split(self, api_config):
        """An ISO datetime with an offset keeps it in the date; the time is its HH:MM."""
        item = {**SAMPLE_LINKEDEVENTS_ITEM, "start_time": "2026-07-15T09:30:00+03:00"}
        fetch_result = FetchResult(
            content=json.dumps([item]),
            content_type="application/json",
            url="https://api.example.com/events",
        )
        extractor = JsonMapExtractor()
        events = await extractor.extract(fetch_result, api_config)
        assert events[0].start_date == "2026-07-15T09:30:00+03:00"
        assert events[0].start_time == "09:30"


# ---------------------------------------------------------------------------
# IcalExtractor
# ---------------------------------------------------------------------------

class TestIcalExtractor:
    @pytest.mark.asyncio
    async def test_basic_extraction(self, ical_config):
        fetch_result = FetchResult(
            content=SAMPLE_ICAL,
            content_type="text/calendar",
            url="https://example.com/calendar.ics",
        )
        extractor = IcalExtractor()
        events = await extractor.extract(fetch_result, ical_config)

        assert len(events) == 2

        # First event — has time
        ev1 = events[0]
        assert ev1.title == "Judoleiri"
        assert ev1.start_date == "2026-07-15"
        assert ev1.start_time == "21:00"  # 18:00 UTC in Finnish summer time
        assert ev1.location_name == "Judosali"
        assert ev1.city == "Kuopio"

    @pytest.mark.asyncio
    async def test_description_unescape(self, ical_config):
        fetch_result = FetchResult(
            content=SAMPLE_ICAL,
            content_type="text/calendar",
            url="https://example.com/calendar.ics",
        )
        extractor = IcalExtractor()
        events = await extractor.extract(fetch_result, ical_config)
        assert "Kesän judoleiri\nKaikille avoin" == events[0].description

    @pytest.mark.asyncio
    async def test_all_day_event(self, ical_config):
        """DATE-only DTSTART should yield a date but no time."""
        fetch_result = FetchResult(
            content=SAMPLE_ICAL,
            content_type="text/calendar",
            url="https://example.com/calendar.ics",
        )
        extractor = IcalExtractor()
        events = await extractor.extract(fetch_result, ical_config)

        all_day = events[1]
        assert all_day.title == "Päivän mittainen tapahtuma"
        assert all_day.start_date == "2026-08-01"
        assert all_day.start_time is None

    @pytest.mark.asyncio
    async def test_error_result_returns_empty(self, ical_config):
        fetch_result = FetchResult(
            content="", url="https://example.com", error="404"
        )
        extractor = IcalExtractor()
        events = await extractor.extract(fetch_result, ical_config)
        assert events == []

    @pytest.mark.asyncio
    async def test_invalid_ical_returns_empty(self, ical_config):
        fetch_result = FetchResult(
            content="<html>Not an ical</html>",
            content_type="text/calendar",
            url="https://example.com/calendar.ics",
        )
        extractor = IcalExtractor()
        events = await extractor.extract(fetch_result, ical_config)
        assert events == []


# ---------------------------------------------------------------------------
# IcalExtractor: recurring events (RRULE, RDATE, EXDATE, RECURRENCE-ID)
# ---------------------------------------------------------------------------

TODAY = date(2026, 12, 1)


def _calendar(*vevents: str) -> str:
    return "BEGIN:VCALENDAR\nVERSION:2.0\n" + "".join(vevents) + "END:VCALENDAR\n"


# A Tuesday class from 3.11.2026 on, 18:00-19:30 Helsinki time, without an end.
WEEKLY_CLASS = """\
BEGIN:VEVENT
UID:alkeis@example.com
DTSTART;TZID=Europe/Helsinki:20261103T180000
DTEND;TZID=Europe/Helsinki:20261103T193000
RRULE:FREQ=WEEKLY
SUMMARY:Alkeiskurssi
LOCATION:Sali 1
END:VEVENT
"""


async def _extract(ics: str, config: SourceConfig, today: date = TODAY) -> list[RawEvent]:
    fetch_result = FetchResult(content=ics, content_type="text/calendar", url=config.url)
    return await IcalExtractor(today=today).extract(fetch_result, config)


class TestIcalRecurrence:
    @pytest.mark.asyncio
    async def test_weekly_series_gives_one_event_per_occurrence_in_the_window(self, ical_config):
        events = await _extract(_calendar(WEEKLY_CLASS), ical_config)

        # Tuesdays from today (1.12.2026) for RECURRENCE_WINDOW_DAYS days;
        # the November occurrences are before the window.
        expected = [TODAY + timedelta(weeks=k) for k in range(13)]
        assert expected[-1] < TODAY + timedelta(days=RECURRENCE_WINDOW_DAYS) <= expected[-1] + timedelta(weeks=1)
        assert [e.start_date for e in events] == [d.isoformat() for d in expected]
        assert {(e.start_time, e.end_time) for e in events} == {("18:00", "19:30")}
        assert [e.end_date for e in events] == [e.start_date for e in events]
        assert {(e.title, e.location_name, e.city) for e in events} == {("Alkeiskurssi", "Sali 1", "Kuopio")}

    @pytest.mark.asyncio
    async def test_occurrence_keeps_local_time_across_daylight_saving(self, ical_config):
        # Summer time starts 28.3.2027: the class stays at 18:00 Helsinki time.
        events = await _extract(_calendar(WEEKLY_CLASS), ical_config, today=date(2027, 3, 16))
        by_date = {e.start_date: e.start_time for e in events}
        assert by_date["2027-03-23"] == "18:00"
        assert by_date["2027-03-30"] == "18:00"

    @pytest.mark.asyncio
    async def test_exdate_leaves_its_occurrence_out(self, ical_config):
        series = WEEKLY_CLASS.replace(
            "RRULE:FREQ=WEEKLY\n",
            "RRULE:FREQ=WEEKLY\nEXDATE;TZID=Europe/Helsinki:20261208T180000,20261222T180000\n",
        )
        events = await _extract(_calendar(series), ical_config)
        dates = [e.start_date for e in events]
        assert dates[:4] == ["2026-12-01", "2026-12-15", "2026-12-29", "2027-01-05"]
        assert len(events) == 11

    @pytest.mark.asyncio
    async def test_recurrence_id_moves_and_changes_one_occurrence(self, ical_config):
        moved = """\
BEGIN:VEVENT
UID:alkeis@example.com
RECURRENCE-ID;TZID=Europe/Helsinki:20261208T180000
DTSTART;TZID=Europe/Helsinki:20261209T170000
DTEND;TZID=Europe/Helsinki:20261209T180000
SUMMARY:Alkeiskurssi (siirretty)
LOCATION:Sali 2
END:VEVENT
"""
        events = await _extract(_calendar(WEEKLY_CLASS, moved), ical_config)
        first = [(e.start_date, e.start_time, e.end_time, e.title, e.location_name) for e in events[:3]]
        assert first == [
            ("2026-12-01", "18:00", "19:30", "Alkeiskurssi", "Sali 1"),
            ("2026-12-09", "17:00", "18:00", "Alkeiskurssi (siirretty)", "Sali 2"),
            ("2026-12-15", "18:00", "19:30", "Alkeiskurssi", "Sali 1"),
        ]
        assert len(events) == 13

    @pytest.mark.asyncio
    async def test_cancelled_occurrence_is_left_out(self, ical_config):
        # Google Calendar writes a deleted occurrence as an override with STATUS:CANCELLED.
        cancelled = """\
BEGIN:VEVENT
UID:alkeis@example.com
RECURRENCE-ID;TZID=Europe/Helsinki:20261215T180000
DTSTART;TZID=Europe/Helsinki:20261215T180000
DTEND;TZID=Europe/Helsinki:20261215T193000
STATUS:CANCELLED
SUMMARY:Alkeiskurssi
END:VEVENT
"""
        events = await _extract(_calendar(WEEKLY_CLASS, cancelled), ical_config)
        dates = [e.start_date for e in events]
        assert "2026-12-15" not in dates
        assert dates[:3] == ["2026-12-01", "2026-12-08", "2026-12-22"]

    @pytest.mark.asyncio
    async def test_all_day_series_stays_all_day(self, ical_config):
        series = """\
BEGIN:VEVENT
UID:leiri@example.com
DTSTART;VALUE=DATE:20261205
DTEND;VALUE=DATE:20261207
RRULE:FREQ=MONTHLY;COUNT=3
SUMMARY:Viikonloppuleiri
END:VEVENT
"""
        events = await _extract(_calendar(series), ical_config)
        assert [(e.start_date, e.end_date, e.start_time, e.end_time) for e in events] == [
            ("2026-12-05", "2026-12-07", None, None),
            ("2027-01-05", "2027-01-07", None, None),
            ("2027-02-05", "2027-02-07", None, None),
        ]

    @pytest.mark.asyncio
    async def test_rdate_adds_an_occurrence(self, ical_config):
        series = WEEKLY_CLASS.replace(
            "RRULE:FREQ=WEEKLY\n",
            "RRULE:FREQ=WEEKLY\nRDATE;TZID=Europe/Helsinki:20261203T120000\n",
        )
        events = await _extract(_calendar(series), ical_config)
        assert len(events) == 14
        assert sorted((e.start_date, e.start_time, e.end_time) for e in events)[:3] == [
            ("2026-12-01", "18:00", "19:30"),
            ("2026-12-03", "12:00", "13:30"),
            ("2026-12-08", "18:00", "19:30"),
        ]

    @pytest.mark.asyncio
    async def test_daily_series_without_end_is_bounded_by_the_window(self, ical_config):
        series = """\
BEGIN:VEVENT
UID:aamu@example.com
DTSTART:20200101T050000Z
DTEND:20200101T060000Z
RRULE:FREQ=DAILY
SUMMARY:Aamutreeni
END:VEVENT
"""
        events = await _extract(_calendar(series), ical_config)
        assert len(events) == RECURRENCE_WINDOW_DAYS
        assert events[0].start_date == TODAY.isoformat()
        last = TODAY + timedelta(days=RECURRENCE_WINDOW_DAYS - 1)
        assert events[-1].start_date == last.isoformat()
        assert {e.start_time for e in events} == {"07:00"}  # 05:00 UTC in Finnish winter time

    @pytest.mark.asyncio
    async def test_series_that_ended_before_today_gives_no_event(self, ical_config):
        series = WEEKLY_CLASS.replace("RRULE:FREQ=WEEKLY", "RRULE:FREQ=WEEKLY;UNTIL=20261124T160000Z")
        assert await _extract(_calendar(series), ical_config) == []

    @pytest.mark.asyncio
    async def test_single_events_are_kept_as_before_beside_a_series(self, ical_config):
        # SAMPLE_ICAL's two events are in July and August 2026, before today.
        ics = SAMPLE_ICAL.replace("END:VCALENDAR\n", WEEKLY_CLASS + "END:VCALENDAR\n")
        events = await _extract(ics, ical_config)
        assert [(e.title, e.start_date, e.start_time) for e in events[:2]] == [
            ("Judoleiri", "2026-07-15", "21:00"),
            ("Päivän mittainen tapahtuma", "2026-08-01", None),
        ]
        assert [e.title for e in events[2:]] == ["Alkeiskurssi"] * 13

    @pytest.mark.asyncio
    async def test_override_without_its_series_is_a_single_event(self, ical_config):
        # A feed may list single occurrences with RECURRENCE-ID and no RRULE
        # event (The Events Calendar pages, a trimmed export): each is kept as before.
        orphan = """\
BEGIN:VEVENT
UID:sarja@example.com
RECURRENCE-ID;TZID=Europe/Helsinki:20260310T180000
DTSTART;TZID=Europe/Helsinki:20260310T180000
DTEND;TZID=Europe/Helsinki:20260310T190000
SUMMARY:Kevätkurssi
END:VEVENT
"""
        events = await _extract(_calendar(orphan), ical_config)
        assert [(e.title, e.start_date, e.start_time, e.end_time) for e in events] == [
            ("Kevätkurssi", "2026-03-10", "18:00", "19:00"),
        ]

    @pytest.mark.asyncio
    async def test_broken_series_is_skipped_and_the_others_kept(self, ical_config):
        broken = WEEKLY_CLASS.replace("alkeis@", "rikki@").replace(
            "RRULE:FREQ=WEEKLY", "RRULE:FREQ=WEEKLY;UNTIL=huomenna",
        ).replace("Alkeiskurssi", "Rikki")
        with capture_logs() as logs:
            events = await _extract(_calendar(broken, WEEKLY_CLASS), ical_config)
        assert {e.title for e in events} == {"Alkeiskurssi"}
        assert len(events) == 13
        assert [e["event"] for e in logs if e["log_level"] == "warning"] == ["ical_series_error"]

    @pytest.mark.asyncio
    async def test_series_with_interval_zero_is_skipped(self, ical_config):
        # dateutil never returns on INTERVAL=0: without the check this test hangs.
        broken = WEEKLY_CLASS.replace("alkeis@", "nolla@").replace(
            "RRULE:FREQ=WEEKLY", "RRULE:FREQ=WEEKLY;INTERVAL=0",
        ).replace("Alkeiskurssi", "Nolla")
        with capture_logs() as logs:
            events = await _extract(_calendar(broken, WEEKLY_CLASS), ical_config)
        assert {e.title for e in events} == {"Alkeiskurssi"}
        assert [e["event"] for e in logs if e["log_level"] == "warning"] == ["ical_series_error"]

    @pytest.mark.asyncio
    async def test_window_starts_on_the_current_day_by_default(self, ical_config):
        fetch_result = FetchResult(content=_calendar(WEEKLY_CLASS), url=ical_config.url)
        events = await IcalExtractor().extract(fetch_result, ical_config)
        today = date.today()
        assert events
        assert all(today.isoformat() <= e.start_date for e in events)
        assert all(e.start_date < (today + timedelta(days=RECURRENCE_WINDOW_DAYS)).isoformat() for e in events)


# ---------------------------------------------------------------------------
# IcalExtractor: dense series are skipped whole
# ---------------------------------------------------------------------------

def _series(uid: str, rule: str, title: str, first: str = "20261103") -> str:
    return WEEKLY_CLASS.replace("20261103T", f"{first}T").replace("alkeis@", f"{uid}@").replace(
        "RRULE:FREQ=WEEKLY", f"RRULE:{rule}",
    ).replace("Alkeiskurssi", title)


_TWELVE = ",".join(str(h) for h in range(6, 18))
_THIRTY = ",".join(str(m) for m in range(0, 60, 2))


class TestIcalDenseSeries:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("rule", [
        "FREQ=HOURLY",
        "FREQ=MINUTELY",
        "FREQ=SECONDLY;COUNT=100000",
        "FREQ=SECONDLY",
        f"FREQ=DAILY;BYHOUR={_TWELVE};BYMINUTE={_THIRTY};BYSECOND={_THIRTY}",
    ], ids=["hourly", "minutely", "secondly-count", "secondly", "daily-10800-times"])
    async def test_dense_series_is_skipped_quickly_and_the_feed_kept(self, ical_config, rule):
        # Starting tomorrow, so every occurrence is in the window. Without the
        # check these flood the run (HOURLY gives about 2,150 events, MINUTELY
        # 128,000, SECONDLY;COUNT=100000 all of its 100,000) or do not finish.
        dense = _series("tiheä", rule, "Tiheä", first="20261202")
        started = time.monotonic()
        with capture_logs() as logs:
            events = await _extract(_calendar(dense, WEEKLY_CLASS), ical_config)
        assert time.monotonic() - started < 2
        assert {e.title for e in events} == {"Alkeiskurssi"}
        assert len(events) == 13
        skipped = [e for e in logs if e["event"] == "ical_series_skipped"]
        assert [(e["source"], e["uid"]) for e in skipped] == [("test-ical", "tiheä@example.com")]

    @pytest.mark.asyncio
    async def test_series_with_more_occurrences_than_the_limit_is_skipped(self, ical_config):
        # Five times a day every day gives 450 in the window, more than MAX_OCCURRENCES;
        # the rule alone does not show it, so the expansion is counted.
        assert 4 * RECURRENCE_WINDOW_DAYS <= MAX_OCCURRENCES < 5 * RECURRENCE_WINDOW_DAYS
        dense = _series("viisi", "FREQ=DAILY;BYHOUR=7,10,13,16,19", "Viisi")
        with capture_logs() as logs:
            events = await _extract(_calendar(dense, WEEKLY_CLASS), ical_config)
        assert {e.title for e in events} == {"Alkeiskurssi"}
        assert [e["uid"] for e in logs if e["event"] == "ical_series_skipped"] == ["viisi@example.com"]

    @pytest.mark.asyncio
    async def test_daily_class_and_class_four_times_a_day_still_expand(self, ical_config):
        daily = _series("päivä", "FREQ=DAILY", "Päivittäin")
        four = _series("neljä", "FREQ=DAILY;BYHOUR=7,12,17,20", "Neljästi")
        with capture_logs() as logs:
            events = await _extract(_calendar(daily, four), ical_config)
        assert [e["event"] for e in logs if e["log_level"] == "warning"] == []
        assert sum(e.title == "Päivittäin" for e in events) == RECURRENCE_WINDOW_DAYS
        four_times = [e for e in events if e.title == "Neljästi"]
        assert len(four_times) == 4 * RECURRENCE_WINDOW_DAYS
        assert {e.start_time for e in four_times} == {"07:00", "12:00", "17:00", "20:00"}



class TestIcalNeverMatchingRule:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("rule", [
        "FREQ=DAILY;BYMONTH=2;BYMONTHDAY=30",
        "FREQ=WEEKLY;BYMONTH=4;BYMONTHDAY=31",
        "FREQ=DAILY;BYMONTH=2;BYMONTHDAY=30;COUNT=3",
        "FREQ=DAILY;BYMONTH=2;BYMONTHDAY=30;UNTIL=99991231T000000Z",
        "FREQ=WEEKLY;BYDAY=MO;BYSETPOS=2",
    ], ids=["feb-30-daily", "apr-31-weekly", "with-count", "until-9999", "setpos-out-of-range"])
    @pytest.mark.parametrize("dtstart", [
        "DTSTART;TZID=Europe/Helsinki:20261103T180000",
        "DTSTART:20261103T160000Z",
        "DTSTART:20261103T180000",
        "DTSTART;VALUE=DATE:20261103",
    ], ids=["tzid", "utc", "floating", "all-day"])
    async def test_rule_that_never_matches_returns_quickly_and_the_feed_is_kept(
        self, ical_config, rule, dtstart,
    ):
        # The date library scans such a rule to the year 9999 (2.4 s for a daily
        # one) unless the expansion stops at the end of the window.
        if "VALUE=DATE" in dtstart:
            rule = rule.replace("99991231T000000Z", "99991231")
        never = (
            f"BEGIN:VEVENT\nUID:ei-koskaan@example.com\n{dtstart}\nRRULE:{rule}\n"
            "SUMMARY:Ei koskaan\nEND:VEVENT\n"
        )
        started = time.monotonic()
        events = await _extract(_calendar(never, WEEKLY_CLASS), ical_config)
        assert time.monotonic() - started < 0.5
        assert {e.title for e in events} == {"Alkeiskurssi"}
        assert len(events) == 13

    @pytest.mark.asyncio
    async def test_never_matching_rule_still_gives_its_dtstart_in_the_window(self, ical_config):
        # As the library gave before: DTSTART is the first occurrence of a series.
        never = (
            "BEGIN:VEVENT\nUID:ei-koskaan@example.com\nDTSTART;TZID=Europe/Helsinki:20261203T180000\n"
            "RRULE:FREQ=DAILY;BYMONTH=2;BYMONTHDAY=30\nSUMMARY:Ei koskaan\nEND:VEVENT\n"
        )
        events = await _extract(_calendar(never), ical_config)
        assert [(e.title, e.start_date, e.start_time) for e in events] == [("Ei koskaan", "2026-12-03", "18:00")]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("first", "expected"), [
        ("20240229", ["2028-02-29"]),  # every four years from a leap year: 2028
        ("20250228", []),  # every four years from 2025: never a leap year
    ])
    async def test_rare_rule_is_kept_and_its_interval_respected(self, ical_config, first, expected):
        rare = (
            f"BEGIN:VEVENT\nUID:karkaus@example.com\nDTSTART;VALUE=DATE:{first}\n"
            "RRULE:FREQ=YEARLY;INTERVAL=4;BYMONTH=2;BYMONTHDAY=29\nSUMMARY:Karkauspäivä\nEND:VEVENT\n"
        )
        events = await _extract(_calendar(rare), ical_config, today=date(2028, 1, 15))
        assert [e.start_date for e in events] == expected

# ---------------------------------------------------------------------------
# IcalExtractor: times in a zone are written in the source country's zone
# ---------------------------------------------------------------------------

def _single(start: str, end: str | None = None, uid: str = "yksi@example.com") -> str:
    dtend = f"DTEND{end}\n" if end else ""
    return f"BEGIN:VEVENT\nUID:{uid}\nDTSTART{start}\n{dtend}SUMMARY:Ottelu\nEND:VEVENT\n"


def _when(events: list[RawEvent]) -> list[tuple]:
    return [(e.start_date, e.start_time, e.end_date, e.end_time) for e in events]


class TestIcalTimeZones:
    @pytest.mark.asyncio
    async def test_utc_single_event_is_written_in_finnish_time(self, ical_config):
        # Google Calendar writes its single events in UTC.
        events = await _extract(_calendar(_single(":20261201T060000Z", ":20261201T073000Z")), ical_config)
        assert _when(events) == [("2026-12-01", "08:00", "2026-12-01", "09:30")]

    @pytest.mark.asyncio
    async def test_utc_series_follows_finnish_time_across_daylight_saving(self, ical_config):
        # 16:00 UTC is 18:00 in Finnish winter time and 19:00 from 28.3.2027 on.
        series = (
            "BEGIN:VEVENT\nUID:utc@example.com\nDTSTART:20270316T160000Z\n"
            "DTEND:20270316T170000Z\nRRULE:FREQ=WEEKLY\nSUMMARY:Treeni\nEND:VEVENT\n"
        )
        events = await _extract(_calendar(series), ical_config, today=date(2027, 3, 16))
        by_date = {e.start_date: (e.start_time, e.end_time) for e in events}
        assert by_date["2027-03-23"] == ("18:00", "19:00")
        assert by_date["2027-03-30"] == ("19:00", "20:00")

    @pytest.mark.asyncio
    async def test_time_in_another_zone_is_converted(self, ical_config):
        ics = _calendar(_single(";TZID=Europe/Stockholm:20261210T180000", ";TZID=Europe/Stockholm:20261210T200000"))
        events = await _extract(ics, ical_config)
        assert _when(events) == [("2026-12-10", "19:00", "2026-12-10", "21:00")]

    @pytest.mark.asyncio
    async def test_conversion_across_midnight_moves_the_date(self, ical_config):
        single = _single(":20261210T230000Z", ":20261211T000000Z")
        series = (
            "BEGIN:VEVENT\nUID:yo@example.com\nDTSTART:20261201T223000Z\n"
            "DTEND:20261201T233000Z\nRRULE:FREQ=WEEKLY;COUNT=2\nSUMMARY:Yötreeni\nEND:VEVENT\n"
        )
        events = await _extract(_calendar(single, series), ical_config)
        assert _when(events) == [
            ("2026-12-11", "01:00", "2026-12-11", "02:00"),
            ("2026-12-02", "00:30", "2026-12-02", "01:30"),
            ("2026-12-09", "00:30", "2026-12-09", "01:30"),
        ]

    @pytest.mark.asyncio
    async def test_floating_time_stays_as_written(self, ical_config):
        events = await _extract(_calendar(_single(":20261210T180000", ":20261210T200000")), ical_config)
        assert _when(events) == [("2026-12-10", "18:00", "2026-12-10", "20:00")]

    @pytest.mark.asyncio
    async def test_all_day_event_stays_as_written(self, ical_config):
        events = await _extract(_calendar(_single(";VALUE=DATE:20261210", ";VALUE=DATE:20261211")), ical_config)
        assert _when(events) == [("2026-12-10", None, "2026-12-11", None)]

    @pytest.mark.asyncio
    async def test_zone_comes_from_the_source_country(self, ical_config, monkeypatch):
        from events import country

        estonia = country.load_country("estonia").model_copy(update={"timezone": "America/New_York"})
        monkeypatch.setitem(country._cache, "estonia", estonia)
        config = ical_config.model_copy(update={"location": ical_config.location.model_copy(update={"country": "estonia"})})
        events = await _extract(_calendar(_single(":20261210T230000Z")), config)
        assert _when(events) == [("2026-12-10", "18:00", None, None)]

    @pytest.mark.asyncio
    async def test_occurrence_that_started_yesterday_is_not_given(self, ical_config):
        # The window gives occurrences that start today or later; one that
        # started yesterday and ends today was given by yesterday's run.
        night = (
            "BEGIN:VEVENT\nUID:yo@example.com\nDTSTART;TZID=Europe/Helsinki:20261130T230000\n"
            "DTEND;TZID=Europe/Helsinki:20261201T010000\nRRULE:FREQ=WEEKLY;COUNT=2\n"
            "SUMMARY:Yöuinti\nEND:VEVENT\n"
        )
        camp = (
            "BEGIN:VEVENT\nUID:leiri@example.com\nDTSTART;VALUE=DATE:20261130\n"
            "DTEND;VALUE=DATE:20261202\nRRULE:FREQ=WEEKLY;COUNT=2\nSUMMARY:Leiri\nEND:VEVENT\n"
        )
        events = await _extract(_calendar(night, camp), ical_config)
        assert [(e.title, e.start_date) for e in events] == [("Yöuinti", "2026-12-07"), ("Leiri", "2026-12-07")]


# ---------------------------------------------------------------------------
# IcalExtractor: cancelled events are left out
# ---------------------------------------------------------------------------

class TestIcalCancelled:
    @pytest.mark.asyncio
    async def test_cancelled_single_event_is_left_out(self, ical_config):
        cancelled = _single(";TZID=Europe/Helsinki:20261210T180000", uid="peruttu@example.com").replace(
            "SUMMARY:Ottelu", "STATUS:CANCELLED\nSUMMARY:Peruttu ottelu",
        )
        kept = _single(";TZID=Europe/Helsinki:20261211T180000")
        events = await _extract(_calendar(cancelled, kept), ical_config)
        assert [(e.title, e.start_date) for e in events] == [("Ottelu", "2026-12-11")]

    @pytest.mark.asyncio
    async def test_cancelled_override_without_its_series_is_left_out(self, ical_config):
        orphan = """\
BEGIN:VEVENT
UID:sarja@example.com
RECURRENCE-ID;TZID=Europe/Helsinki:20261215T180000
DTSTART;TZID=Europe/Helsinki:20261215T180000
STATUS:CANCELLED
SUMMARY:Kevätkurssi
END:VEVENT
"""
        assert await _extract(_calendar(orphan), ical_config) == []

    @pytest.mark.asyncio
    async def test_series_with_cancelled_master_gives_nothing(self, ical_config):
        # The override keeps no STATUS of its own; the whole series is cancelled.
        master = WEEKLY_CLASS.replace("RRULE:FREQ=WEEKLY\n", "RRULE:FREQ=WEEKLY\nSTATUS:CANCELLED\n")
        override = """\
BEGIN:VEVENT
UID:alkeis@example.com
RECURRENCE-ID;TZID=Europe/Helsinki:20261208T180000
DTSTART;TZID=Europe/Helsinki:20261209T170000
DTEND;TZID=Europe/Helsinki:20261209T180000
SUMMARY:Alkeiskurssi (siirretty)
END:VEVENT
"""
        events = await _extract(_calendar(master, override, _single(":20261211T160000Z")), ical_config)
        assert [e.title for e in events] == ["Ottelu"]


class TestIcalOccurrenceEnd:
    @pytest.mark.asyncio
    async def test_occurrence_without_dtend_has_no_end_like_a_single_event(self, ical_config):
        timed = WEEKLY_CLASS.replace("DTEND;TZID=Europe/Helsinki:20261103T193000\n", "").replace(
            "RRULE:FREQ=WEEKLY", "RRULE:FREQ=WEEKLY;COUNT=6",
        )
        all_day = (
            "BEGIN:VEVENT\nUID:paiva@example.com\nDTSTART;VALUE=DATE:20261205\n"
            "RRULE:FREQ=WEEKLY;COUNT=1\nSUMMARY:Päivä\nEND:VEVENT\n"
        )
        single = _single(";TZID=Europe/Helsinki:20261210T180000")
        events = await _extract(_calendar(timed, all_day, single), ical_config)
        assert [(e.title, *w) for e, w in zip(events, _when(events))] == [
            ("Alkeiskurssi", "2026-12-01", "18:00", None, None),
            ("Alkeiskurssi", "2026-12-08", "18:00", None, None),
            ("Päivä", "2026-12-05", None, None, None),
            ("Ottelu", "2026-12-10", "18:00", None, None),
        ]

    @pytest.mark.asyncio
    async def test_end_follows_the_component_the_occurrence_comes_from(self, ical_config):
        # The series has no DTEND, one moved occurrence has; the other way round too.
        no_end = WEEKLY_CLASS.replace("DTEND;TZID=Europe/Helsinki:20261103T193000\n", "")
        moved_with_end = """\
BEGIN:VEVENT
UID:alkeis@example.com
RECURRENCE-ID;TZID=Europe/Helsinki:20261208T180000
DTSTART;TZID=Europe/Helsinki:20261209T170000
DTEND;TZID=Europe/Helsinki:20261209T180000
SUMMARY:Alkeiskurssi
END:VEVENT
"""
        moved_without_end = """\
BEGIN:VEVENT
UID:alkeis@example.com
RECURRENCE-ID;TZID=Europe/Helsinki:20261215T180000
DTSTART;TZID=Europe/Helsinki:20261216T170000
SUMMARY:Alkeiskurssi
END:VEVENT
"""
        events = await _extract(_calendar(no_end, moved_with_end), ical_config)
        assert _when(events)[:3] == [
            ("2026-12-01", "18:00", None, None),
            ("2026-12-09", "17:00", "2026-12-09", "18:00"),
            ("2026-12-15", "18:00", None, None),
        ]
        events = await _extract(_calendar(WEEKLY_CLASS, moved_without_end), ical_config)
        assert _when(events)[1:4] == [
            ("2026-12-08", "18:00", "2026-12-08", "19:30"),
            ("2026-12-16", "17:00", None, None),
            ("2026-12-22", "18:00", "2026-12-22", "19:30"),
        ]


class TestIcalWindowEdges:
    @pytest.mark.asyncio
    async def test_exdate_in_another_zone_than_dtstart(self, ical_config):
        # 16:00 UTC and 17:00 Stockholm are both the 18:00 Helsinki occurrence.
        series = WEEKLY_CLASS.replace(
            "RRULE:FREQ=WEEKLY\n",
            "RRULE:FREQ=WEEKLY\nEXDATE:20261208T160000Z\nEXDATE;TZID=Europe/Stockholm:20261215T170000\n",
        )
        events = await _extract(_calendar(series), ical_config)
        assert [e.start_date for e in events[:3]] == ["2026-12-01", "2026-12-22", "2026-12-29"]
        assert len(events) == 11

    @pytest.mark.asyncio
    async def test_last_day_of_the_window_is_in_and_the_day_after_is_not(self, ical_config):
        last = TODAY + timedelta(days=RECURRENCE_WINDOW_DAYS - 1)
        assert last == date(2027, 2, 28)
        late = (
            "BEGIN:VEVENT\nUID:myoha@example.com\nDTSTART;TZID=Europe/Helsinki:20270228T233000\n"
            "RRULE:FREQ=DAILY;COUNT=2\nSUMMARY:Myöhä\nEND:VEVENT\n"
        )
        # 22:30 UTC on 28.2. is 00:30 on 1.3. in Finland: the day after the window.
        utc = (
            "BEGIN:VEVENT\nUID:utc@example.com\nDTSTART:20270227T223000Z\n"
            "RRULE:FREQ=DAILY;COUNT=2\nSUMMARY:UTC\nEND:VEVENT\n"
        )
        events = await _extract(_calendar(late, utc), ical_config)
        assert [(e.title, e.start_date, e.start_time) for e in events] == [
            ("Myöhä", "2027-02-28", "23:30"),
            ("UTC", "2027-02-28", "00:30"),
        ]

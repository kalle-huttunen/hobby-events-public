"""Tests for AdapterRegistry: run recording, page-hash handling and concurrent runs."""

from __future__ import annotations

import asyncio
import hashlib
from datetime import date, datetime
from unittest.mock import AsyncMock

import pytest
import yaml

from events.adapter import AdapterRegistry
from events.extractors.html_clean import clean_html
from events.extractors.ical import IcalExtractor
from events.fetchers.base import FetchResult
from events.maintenance import HealthChecker
from events.models import ExtractMethod, FetchMethod, RawEvent, SourceConfig

PAGE = "<html><body><p>Kesäleiri 15.7.2026</p></body></html>"


def make_config(sid: str, method: str = "llm", fetch: str = "http", enabled: bool = True) -> SourceConfig:
    return SourceConfig(
        id=sid,
        name=f"Source {sid}",
        url=f"https://{sid}.example/events",
        fetch={"method": fetch},
        extract={"method": method},
        location={"default_city": "Kuopio", "geocode": False},
        enabled=enabled,
    )


def raw_event(title: str = "Kesäleiri", day: str = "2026-07-15") -> RawEvent:
    return RawEvent(title=title, start_date=day, source_url="https://x.example/e")


class FakeDb:
    """Records every call the registry makes; stores page hashes in a dict."""

    def __init__(
        self,
        hashes: dict[str, str] | None = None,
        upsert_fails_for: set[str] | None = None,
        record_run_fails_for: set[str] | None = None,
        clear_fails: bool = False,
    ):
        self.hashes = dict(hashes or {})
        self.upsert_fails_for = upsert_fails_for or set()
        self.record_run_fails_for = record_run_fails_for or set()
        self.clear_fails = clear_fails
        self.calls: dict[str, list] = {}

    def _rec(self, name: str, *args, **kwargs) -> None:
        self.calls.setdefault(name, []).append((args, kwargs))

    def count(self, name: str) -> int:
        return len(self.calls.get(name, []))

    async def get_dedup_keys(self):
        self._rec("get_dedup_keys")
        return set()

    async def get_timed_dedup_keys(self):
        self._rec("get_timed_dedup_keys")
        return set()

    async def get_geocode_cache(self):
        self._rec("get_geocode_cache")
        return {}

    async def save_geocode(self, *args):
        self._rec("save_geocode", *args)

    async def get_page_hash(self, source_id):
        self._rec("get_page_hash", source_id)
        return self.hashes.get(source_id)

    async def update_page_hash(self, source_id, content_hash, changed):
        self._rec("update_page_hash", source_id, content_hash, changed)
        self.hashes[source_id] = content_hash

    async def clear_page_hash(self, source_id):
        self._rec("clear_page_hash", source_id)
        if self.clear_fails:
            raise RuntimeError("clear failed too")
        self.hashes[source_id] = ""

    async def upsert_batch(self, events):
        self._rec("upsert_batch", events)
        if {e.source_id for e in events} & self.upsert_fails_for:
            raise RuntimeError("database went away")
        return len(events), 0

    async def update_embedding(self, *args):
        self._rec("update_embedding", *args)

    async def find_similar_events(self, **kwargs):
        self._rec("find_similar_events", **kwargs)
        return []

    async def record_run(self, **kwargs):
        if kwargs["source_id"] in self.record_run_fails_for:
            raise RuntimeError("source_runs insert failed")
        self._rec("record_run", **kwargs)

    def runs(self) -> list[dict]:
        return [kw for _, kw in self.calls.get("record_run", [])]


class FakeFetcher:
    """Returns PAGE, or a configured error / exception / gate per source id."""

    def __init__(self, errors=None, raises=None, gates=None):
        self.errors = errors or {}
        self.raises = raises or set()
        self.gates: dict[str, asyncio.Event] = gates or {}
        self.calls: list[str] = []
        self.inside = 0
        self.peak = 0
        self.on_enter = None

    async def fetch(self, config):
        self.calls.append(config.id)
        self.inside += 1
        self.peak = max(self.peak, self.inside)
        try:
            if self.on_enter:
                self.on_enter(self)
            if config.id in self.gates:
                await asyncio.wait_for(self.gates[config.id].wait(), timeout=1.0)
            if config.id in self.raises:
                raise RuntimeError(f"fetcher exploded for {config.id}")
            if config.id in self.errors:
                return FetchResult(content="", url=config.url, error=self.errors[config.id])
            return FetchResult(content=PAGE, url=config.url)
        finally:
            self.inside -= 1


class FakeExtractor:
    def __init__(self, events=None, raises=None):
        self.events = events or {}
        self.raises = raises or set()
        self.calls: list[str] = []

    async def extract(self, fetch_result, config):
        self.calls.append(config.id)
        if config.id in self.raises:
            raise RuntimeError(f"extraction exploded for {config.id}")
        return list(self.events.get(config.id, [raw_event()]))


def make_registry(configs, db=None, fetcher=None, extractor=None) -> AdapterRegistry:
    reg = AdapterRegistry(config_dir="/nonexistent", db=db)
    fetcher = fetcher or FakeFetcher()
    extractor = extractor or FakeExtractor()
    reg._fetchers = {m: fetcher for m in FetchMethod}
    reg._extractors = {m: extractor for m in ExtractMethod}
    for c in configs:
        reg.add_source(c)
    return reg


def page_hash(config: SourceConfig) -> str:
    return hashlib.md5(clean_html(PAGE, css_selector=config.extract.css_selector).encode()).hexdigest()


# ---------------------------------------------------------------------------
# run_source: counts, recording, page hash
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_run_source_counts_for_two_valid_events():
    extractor = FakeExtractor(events={"a": [raw_event("Leiri"), raw_event("Kurssi", "2026-08-01")]})
    reg = make_registry([make_config("a")], extractor=extractor)
    result = await reg.run_source("a")
    assert (result.raw_count, result.normalized_count, result.new_count) == (2, 2, 2)
    assert result.errors == []


@pytest.mark.asyncio
async def test_failed_fetch_is_recorded_as_a_failed_run():
    db = FakeDb()
    reg = make_registry([make_config("a")], db=db, fetcher=FakeFetcher(errors={"a": "404 Not Found"}))
    result = await reg.run_source("a")
    runs = db.runs()
    assert len(runs) == 1
    assert runs[0]["success"] is False
    assert "Fetch failed: 404 Not Found" in runs[0]["errors"]
    assert result.errors == ["Fetch failed: 404 Not Found"]


@pytest.mark.asyncio
async def test_extraction_error_is_recorded_and_page_is_retried_next_run():
    db = FakeDb()
    config = make_config("a")
    reg = make_registry([config], db=db, extractor=FakeExtractor(raises={"a"}))
    result = await reg.run_source("a")
    assert result.errors and "extraction exploded" in result.errors[0]
    runs = db.runs()
    assert len(runs) == 1 and runs[0]["success"] is False
    assert db.calls["update_page_hash"] == [(("a", page_hash(config), True), {})]
    assert db.calls["clear_page_hash"] == [(("a",), {})]
    assert db.hashes["a"] == ""


@pytest.mark.asyncio
async def test_hash_stays_after_successful_extraction():
    db = FakeDb()
    config = make_config("a")
    reg = make_registry([config], db=db)
    await reg.run_source("a")
    assert db.calls["update_page_hash"] == [(("a", page_hash(config), True), {})]
    assert db.count("clear_page_hash") == 0
    assert db.hashes["a"] == page_hash(config)


@pytest.mark.asyncio
async def test_unchanged_page_skips_extraction_and_is_recorded_as_success():
    config = make_config("a")
    db = FakeDb(hashes={"a": page_hash(config)})
    extractor = FakeExtractor()
    reg = make_registry([config], db=db, extractor=extractor)
    result = await reg.run_source("a")
    assert extractor.calls == []
    runs = db.runs()
    assert len(runs) == 1
    assert runs[0]["success"] is True and runs[0]["raw_count"] == 0
    assert result.errors == []


@pytest.mark.asyncio
async def test_hash_is_not_cleared_for_non_llm_methods():
    db = FakeDb()
    reg = make_registry([make_config("a", method="ical", fetch="ical")], db=db,
                        extractor=FakeExtractor(raises={"a"}))
    result = await reg.run_source("a")
    assert result.errors
    assert db.count("clear_page_hash") == 0
    assert db.runs()[0]["success"] is False


@pytest.mark.asyncio
async def test_processing_error_stays_inside_the_source():
    db = FakeDb(upsert_fails_for={"a"})
    reg = make_registry([make_config("a"), make_config("b")], db=db,
                        extractor=FakeExtractor(events={"b": [raw_event("Toinen")]}))
    results = await reg.run_many(["a", "b"])
    assert results[0].errors and "database went away" in results[0].errors[0]
    assert results[1].errors == [] and results[1].new_count == 1
    assert [r["source_id"] for r in db.runs()] == ["a", "b"]
    assert [r["success"] for r in db.runs()] == [False, True]


@pytest.mark.asyncio
async def test_storage_error_clears_the_hash_so_the_next_run_extracts_again():
    config = make_config("a")
    db = FakeDb(upsert_fails_for={"a"})
    extractor = FakeExtractor()
    reg = make_registry([config], db=db, extractor=extractor)
    result = await reg.run_source("a")
    assert "database went away" in result.errors[0]
    assert db.calls["clear_page_hash"] == [(("a",), {})]
    assert db.hashes["a"] == ""

    db.upsert_fails_for = set()
    second = await reg.run_source("a")
    assert extractor.calls == ["a", "a"]   # not skipped as unchanged
    assert second.errors == [] and second.raw_count == 1


@pytest.mark.asyncio
async def test_failed_storage_leaves_the_events_unregistered_for_later_sources():
    db = FakeDb(upsert_fails_for={"a"})
    reg = make_registry([make_config("a"), make_config("b")], db=db)
    first, second = await reg.run_many(["a", "b"], concurrency=1)
    assert "database went away" in first.errors[0]
    # b holds the same event: a stored nothing, so b must store it
    assert second.errors == []
    assert second.new_count == 1 and second.duplicate_count == 0
    stored = [args[0] for args, _ in db.calls["upsert_batch"]]
    assert [e.source_id for batch in stored for e in batch] == ["a", "b"]


@pytest.mark.asyncio
async def test_same_event_twice_in_one_source_is_still_a_duplicate():
    extractor = FakeExtractor(events={"a": [raw_event(), raw_event()]})
    db = FakeDb()
    reg = make_registry([make_config("a")], db=db, extractor=extractor)
    result = await reg.run_source("a")
    assert result.new_count == 1 and result.duplicate_count == 1
    assert len(db.calls["upsert_batch"][0][0][0]) == 1


@pytest.mark.asyncio
async def test_storage_error_keeps_the_hash_for_non_llm_methods():
    db = FakeDb(upsert_fails_for={"a"})
    reg = make_registry([make_config("a", method="ical", fetch="ical")], db=db)
    result = await reg.run_source("a")
    assert result.errors
    assert db.count("clear_page_hash") == 0


@pytest.mark.asyncio
async def test_failing_hash_clear_after_a_storage_error_is_logged_not_raised():
    db = FakeDb(upsert_fails_for={"a"}, clear_fails=True)
    reg = make_registry([make_config("a"), make_config("b")], db=db,
                        extractor=FakeExtractor(events={"b": [raw_event("Toinen")]}))
    results = await reg.run_many(["a", "b"])
    assert db.count("clear_page_hash") == 1
    assert "database went away" in results[0].errors[0]
    assert results[1].errors == [] and results[1].new_count == 1
    assert [r["source_id"] for r in db.runs()] == ["a", "b"]


@pytest.mark.asyncio
async def test_failing_record_run_does_not_stop_the_batch():
    db = FakeDb(record_run_fails_for={"a"})
    reg = make_registry([make_config(s) for s in "abc"], db=db,
                        extractor=FakeExtractor(events={"b": [raw_event("Toinen")],
                                                        "c": [raw_event("Kolmas")]}))
    results = await reg.run_many(["a", "b", "c"], concurrency=3)
    assert [r.source_id for r in results] == ["a", "b", "c"]
    assert any("source_runs insert failed" in e for e in results[0].errors)
    assert results[1].errors == [] and results[2].errors == []
    assert [r["source_id"] for r in db.runs()] == ["b", "c"]
    assert [r["success"] for r in db.runs()] == [True, True]


@pytest.mark.asyncio
async def test_run_source_flushes_the_geocode_cache():
    reg = make_registry([make_config("a")])
    reg._geocoder.flush_cache = AsyncMock()
    await reg.run_source("a")
    reg._geocoder.flush_cache.assert_awaited_once()


@pytest.mark.asyncio
async def test_run_source_flushes_the_geocode_cache_when_processing_raises():
    reg = make_registry([make_config("a")])
    reg._geocoder.flush_cache = AsyncMock()
    reg._process = AsyncMock(side_effect=RuntimeError("process exploded"))
    with pytest.raises(RuntimeError, match="process exploded"):
        await reg.run_source("a")
    reg._geocoder.flush_cache.assert_awaited_once()


# ---------------------------------------------------------------------------
# run_many: order, concurrency, batches
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_results_keep_the_order_of_the_ids():
    reg = make_registry([make_config("a"), make_config("b", enabled=False), make_config("c")])
    results = await reg.run_many(["c", "unknown", "b", "a"], concurrency=2)
    assert [r.source_id for r in results] == ["c", "unknown", "b", "a"]
    assert results[1].errors == ["Unknown source: unknown"]
    assert results[2].errors == ["Source is disabled"]
    assert results[0].errors == [] and results[3].errors == []


@pytest.mark.asyncio
async def test_sources_overlap_up_to_the_limit():
    ids = [f"s{i}" for i in range(6)]
    release = asyncio.Event()

    def on_enter(fetcher):
        if fetcher.inside >= 3:
            release.set()

    fetcher = FakeFetcher(gates={sid: release for sid in ids})
    fetcher.on_enter = on_enter
    reg = make_registry([make_config(s) for s in ids], fetcher=fetcher)
    results = await reg.run_many(ids, concurrency=3)
    assert fetcher.peak == 3
    assert all(r.errors == [] for r in results)


@pytest.mark.asyncio
async def test_one_failing_source_does_not_stop_the_others():
    db = FakeDb()
    reg = make_registry([make_config(s) for s in "abc"], db=db, fetcher=FakeFetcher(raises={"b"}))
    results = await reg.run_many(["a", "b", "c"], concurrency=3)
    assert results[1].errors and "fetcher exploded" in results[1].errors[0]
    assert results[0].new_count == 1 and results[2].errors == []
    assert [r["success"] for r in db.runs()] == [True, False, True]


@pytest.mark.asyncio
async def test_earlier_source_keeps_a_shared_event_even_if_it_finishes_last():
    a_may_finish = asyncio.Event()
    fetcher = FakeFetcher(gates={"a": a_may_finish})
    finished: list[str] = []
    original_fetch = fetcher.fetch

    async def fetch(config):
        result = await original_fetch(config)
        finished.append(config.id)
        if config.id == "b":
            a_may_finish.set()
        return result

    fetcher.fetch = fetch
    reg = make_registry([make_config("a"), make_config("b")], fetcher=fetcher)
    results = await reg.run_many(["a", "b"], concurrency=2)
    assert finished == ["b", "a"]
    assert results[0].new_count == 1
    assert results[1].duplicate_count == 1


@pytest.mark.asyncio
async def test_caches_are_loaded_once_for_a_batch():
    db = FakeDb()
    reg = make_registry([make_config(s) for s in "abcd"], db=db)
    await reg.run_many(list("abcd"), concurrency=2)
    assert db.count("get_dedup_keys") == 1
    assert db.count("get_geocode_cache") == 1


@pytest.mark.asyncio
async def test_later_batch_does_not_start_before_earlier_is_processed():
    fetcher = FakeFetcher()
    reg = make_registry([make_config(s) for s in ["s1", "s2", "s3", "s4"]], fetcher=fetcher)
    seen_at_process: dict[str, list[str]] = {}
    original_process = reg._process

    async def spy(config, outcome):
        seen_at_process[config.id] = list(fetcher.calls)
        return await original_process(config, outcome)

    reg._process = spy
    await reg.run_many(["s1", "s2", "s3", "s4"], concurrency=2)
    assert "s3" not in seen_at_process["s1"]
    assert "s4" not in seen_at_process["s2"]
    assert set(seen_at_process["s3"]) == {"s1", "s2", "s3", "s4"}


# ---------------------------------------------------------------------------
# Auto-disable
# ---------------------------------------------------------------------------

class _SummaryDb:
    def __init__(self, rows):
        self.rows = rows

    async def get_health_summary(self):
        return self.rows


@pytest.mark.asyncio
async def test_auto_disable_skips_infrastructure_failures(tmp_path):
    last_errors = {
        "llm-key": "llm_error: authentication",
        "slow": "Fetch failed: ReadTimeout",
        "limited": "Fetch failed: HTTPStatusError: Client error '429 Too Many Requests'",
        "gone": "Fetch failed: HTTPStatusError: Client error '404 Not Found'",
        "refused": "Fetch failed: robots_disallowed: https://refused.example/events",
    }
    for sid in last_errors:
        (tmp_path / f"{sid}.yaml").write_text(yaml.dump({"id": sid, "enabled": True}))
    rows = [
        {"source_id": sid, "consecutive_failures": 3, "last_errors": [err]}
        for sid, err in last_errors.items()
    ]
    checker = HealthChecker(_SummaryDb(rows), config_dir=str(tmp_path))
    disabled = await checker.disable_chronic_failures()

    def enabled(sid):
        return yaml.safe_load((tmp_path / f"{sid}.yaml").read_text())["enabled"]

    assert sorted(disabled) == ["gone", "refused"]
    assert [enabled(s) for s in ["llm-key", "slow", "limited"]] == [True, True, True]
    assert [enabled(s) for s in ["gone", "refused"]] == [False, False]


@pytest.mark.asyncio
async def test_unreadable_llm_answer_fails_the_run_and_clears_the_hash(tmp_path):
    # The hash is written before extraction; an unreadable answer must clear it,
    # so the next run extracts the page again, and three such runs in a row
    # switch the source off (it is not an API fault).
    from events.extractors.llm import LlmError

    class Unreadable:
        async def extract(self, fetch_result, config):
            raise LlmError("llm_error: unreadable answer: Expecting value")

    db = FakeDb()
    config = make_config("a")
    reg = make_registry([config], db=db, extractor=Unreadable())
    result = await reg.run_source("a")
    assert result.errors == ["llm_error: unreadable answer: Expecting value"]
    assert db.runs()[0]["success"] is False
    assert db.calls["clear_page_hash"] == [(("a",), {})]
    assert db.hashes["a"] == ""

    (tmp_path / "a.yaml").write_text(yaml.dump({"id": "a", "enabled": True}))
    rows = [{"source_id": "a", "consecutive_failures": 3, "last_errors": result.errors}]
    assert await HealthChecker(_SummaryDb(rows), config_dir=str(tmp_path)).disable_chronic_failures() == ["a"]


# ---------------------------------------------------------------------------
# Recurring iCal events through normalize and dedup
# ---------------------------------------------------------------------------

def _weekly_feed(title: str, first_day: str) -> str:
    return (
        "BEGIN:VCALENDAR\nVERSION:2.0\nBEGIN:VEVENT\nUID:sarja@example.com\n"
        f"DTSTART;TZID=Europe/Helsinki:{first_day}T180000\n"
        f"DTEND;TZID=Europe/Helsinki:{first_day}T193000\n"
        f"RRULE:FREQ=WEEKLY\nSUMMARY:{title}\nEND:VEVENT\nEND:VCALENDAR\n"
    )


class FeedFetcher:
    def __init__(self, feeds: dict[str, str]):
        self.feeds = feeds

    async def fetch(self, config):
        return FetchResult(content=self.feeds[config.id], url=config.url)


def ical_config(sid: str, city: str) -> SourceConfig:
    return SourceConfig(
        id=sid, name=f"Source {sid}", url=f"https://{sid}.example/cal.ics",
        fetch={"method": "ical"}, extract={"method": "ical"},
        location={"default_city": city, "geocode": False},
    )


@pytest.mark.asyncio
async def test_occurrences_of_a_series_are_stored_as_separate_events():
    tuesdays = _weekly_feed("Alkeiskurssi", "20261103")
    feeds = {
        "gym": tuesdays,
        "gym-somero": tuesdays,  # the same class in another city
        "gym-wednesday": _weekly_feed("Alkeiskurssi", "20261104"),  # same city, other day
        "gym-copy": tuesdays,  # same title, city and days: one event by the dedup rule
    }
    configs = [
        ical_config("gym", "Kuopio"), ical_config("gym-somero", "Somero"),
        ical_config("gym-wednesday", "Kuopio"), ical_config("gym-copy", "Kuopio"),
    ]
    db = FakeDb()
    reg = make_registry(
        configs, db=db, fetcher=FeedFetcher(feeds),
        extractor=IcalExtractor(today=date(2026, 12, 1)),
    )
    results = await reg.run_many(list(feeds), concurrency=1)

    assert [(r.raw_count, r.new_count, r.duplicate_count) for r in results] == [
        (13, 13, 0), (13, 13, 0), (13, 13, 0), (13, 0, 13),
    ]
    stored = [e for args, _ in db.calls["upsert_batch"] for e in args[0]]
    gym = [e for e in stored if e.source_id == "gym"]
    assert len({e.dedup_key for e in gym}) == 13
    assert [e.starts_at.date().isoformat() for e in gym[:2]] == ["2026-12-01", "2026-12-08"]
    assert all(e.starts_at.strftime("%H:%M") == "18:00" and not e.is_all_day for e in gym)


def _two_sessions_feed(title: str, day: str) -> str:
    sessions = "".join(
        f"BEGIN:VEVENT\nUID:{hour}@example.com\nDTSTART;TZID=Europe/Helsinki:{day}T{hour}0000\n"
        f"SUMMARY:{title}\nEND:VEVENT\n"
        for hour in ("10", "18")
    )
    return f"BEGIN:VCALENDAR\nVERSION:2.0\n{sessions}END:VCALENDAR\n"


class StoredKeysDb(FakeDb):
    def __init__(self, keys: set[str], timed_keys: set[str]):
        super().__init__()
        self.keys, self.timed_keys = keys, timed_keys

    async def get_dedup_keys(self):
        self._rec("get_dedup_keys")
        return set(self.keys)

    async def get_timed_dedup_keys(self):
        self._rec("get_timed_dedup_keys")
        return set(self.timed_keys)


@pytest.mark.asyncio
async def test_two_sessions_on_one_day_are_stored_as_two_events():
    feeds = {"gym": _two_sessions_feed("Kuntonyrkkeily", "20261210")}
    db = FakeDb()
    reg = make_registry(
        [ical_config("gym", "Kuopio")], db=db, fetcher=FeedFetcher(feeds),
        extractor=IcalExtractor(today=date(2026, 12, 1)),
    )
    [result] = await reg.run_many(["gym"], concurrency=1)
    assert (result.new_count, result.duplicate_count) == (2, 0)
    stored = [e for args, _ in db.calls["upsert_batch"] for e in args[0]]
    assert sorted(e.starts_at.strftime("%H:%M") for e in stored) == ["10:00", "18:00"]


@pytest.mark.asyncio
async def test_old_form_stored_key_holds_back_both_sessions_until_the_recompute():
    from events.models import legacy_dedup_key

    old = legacy_dedup_key("Kuntonyrkkeily", datetime(2026, 12, 10, 18, 0), "Kuopio")
    feeds = {"gym": _two_sessions_feed("Kuntonyrkkeily", "20261210")}
    db = StoredKeysDb({old}, {old})
    reg = make_registry(
        [ical_config("gym", "Kuopio")], db=db, fetcher=FeedFetcher(feeds),
        extractor=IcalExtractor(today=date(2026, 12, 1)),
    )
    [result] = await reg.run_many(["gym"], concurrency=1)
    assert (result.new_count, result.duplicate_count) == (0, 2)
    assert db.count("upsert_batch") == 0

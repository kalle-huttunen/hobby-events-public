"""Tests for EventDatabase.

The tests marked ``postgres`` run against a real PostgreSQL + PostGIS database
and are skipped unless EVENTS_TEST_DATABASE_URL names one. Point it at a
throwaway database: the tests drop and recreate the ``events`` table.
"""

from __future__ import annotations

import os
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

import pytest
import pytest_asyncio

from events.db import EventDatabase
from events.models import NormalizedEvent

TEST_DSN = os.environ.get("EVENTS_TEST_DATABASE_URL")
postgres = pytest.mark.skipif(not TEST_DSN, reason="EVENTS_TEST_DATABASE_URL not set")


def make_event(title: str, price_cents: int | None = None) -> NormalizedEvent:
    return NormalizedEvent(
        title=title,
        starts_at=datetime(2026, 7, 15, 10, tzinfo=UTC),
        city="Kuopio",
        price_cents=price_cents,
        source_id="test-source",
        source_url="https://test.example/e",
    )


class FakeConn:
    """Fails the store of the n-th event; records transactions and where each store ran."""

    def __init__(self, fail_on: int):
        self.fail_on = fail_on
        self.stores = 0
        self.in_transaction = False
        self.stored_in_transaction: list[bool] = []
        self.transaction_exits: list[type | None] = []

    def transaction(self):
        conn = self

        @asynccontextmanager
        async def tx():
            conn.in_transaction = True
            try:
                yield
            except BaseException as e:
                conn.transaction_exits.append(type(e))
                raise
            else:
                conn.transaction_exits.append(None)
            finally:
                conn.in_transaction = False

        return tx()

    async def fetchval(self, *_args):
        self.stores += 1
        self.stored_in_transaction.append(self.in_transaction)
        if self.stores == self.fail_on:
            raise RuntimeError("value out of range")
        return True


class FakePool:
    def __init__(self, conn: FakeConn):
        self.conn = conn
        self.acquired = 0

    @asynccontextmanager
    async def acquire(self):
        self.acquired += 1
        yield self.conn


@pytest.mark.asyncio
async def test_upsert_batch_stores_the_whole_batch_in_one_transaction():
    conn = FakeConn(fail_on=2)
    db = EventDatabase()
    db._pool = FakePool(conn)
    with pytest.raises(RuntimeError):
        await db.upsert_batch([make_event("A"), make_event("B"), make_event("C")])
    # One connection, every store inside the transaction, and the transaction
    # left with the error, so it rolls back the store of the first event.
    assert db._pool.acquired == 1
    assert conn.stored_in_transaction == [True, True]
    assert conn.transaction_exits == [RuntimeError]


@pytest_asyncio.fixture
async def real_db():
    db = EventDatabase(dsn=TEST_DSN)
    await db.connect()
    async with db._pool.acquire() as conn:
        await conn.execute("DROP TABLE IF EXISTS events CASCADE")
    await db.init_schema()
    try:
        yield db
    finally:
        await db.close()


async def _titles(db: EventDatabase) -> list[str]:
    async with db._pool.acquire() as conn:
        rows = await conn.fetch("SELECT title FROM events ORDER BY title")
    return [r["title"] for r in rows]


@postgres
@pytest.mark.asyncio
async def test_failed_batch_stores_nothing(real_db):
    # price_cents above the int4 range makes the store of the second event fail
    batch = [make_event("Kesäleiri"), make_event("Syysleiri", price_cents=2**40)]
    with pytest.raises(Exception, match="out of int32 range"):
        await real_db.upsert_batch(batch)
    assert await _titles(real_db) == []


@postgres
@pytest.mark.asyncio
async def test_successful_batch_stores_every_event(real_db):
    await real_db.upsert_batch([make_event("Kesäleiri"), make_event("Syysleiri")])
    assert await _titles(real_db) == ["Kesäleiri", "Syysleiri"]


@postgres
@pytest.mark.asyncio
async def test_batch_counts_a_stored_event_again_as_updated(real_db):
    assert await real_db.upsert_batch([make_event("Kesäleiri")]) == (1, 0)
    assert await real_db.upsert_batch([make_event("Kesäleiri"), make_event("Syysleiri")]) == (1, 1)


# The events table and FTS index as init_schema made them before 2026-11-30.
_OLD_EVENTS_SQL = """
CREATE TABLE events (
    id BIGSERIAL PRIMARY KEY, dedup_key VARCHAR(32) UNIQUE NOT NULL,
    title TEXT NOT NULL, description TEXT, starts_at TIMESTAMPTZ NOT NULL,
    ends_at TIMESTAMPTZ, is_all_day BOOLEAN DEFAULT FALSE,
    location_name TEXT, address TEXT, city TEXT NOT NULL,
    latitude DOUBLE PRECISION, longitude DOUBLE PRECISION, geom GEOMETRY(Point, 4326),
    price_text TEXT, price_cents INTEGER, is_free BOOLEAN DEFAULT FALSE,
    registration_url TEXT, categories TEXT[] DEFAULT '{}', age_group TEXT,
    organizer TEXT, image_url TEXT,
    source_id TEXT NOT NULL, source_url TEXT NOT NULL, source_event_id TEXT,
    created_at TIMESTAMPTZ DEFAULT NOW(), updated_at TIMESTAMPTZ DEFAULT NOW()
);
CREATE INDEX idx_events_fts ON events
    USING GIN (to_tsvector('finnish', COALESCE(title, '') || ' ' || COALESCE(description, '')));
INSERT INTO events (dedup_key, title, starts_at, city, source_id, source_url) VALUES
    ('k1', 'Kesäleiri', '2026-07-15', 'Kuopio', 'fi-source', 'https://fi.example/'),
    ('k2', 'Suvelaager', '2026-07-15', 'Tartu', 'ee-source', 'https://ee.example/'),
    ('k3', 'Syysleiri', '2026-09-15', 'Oulu', 'removed-source', 'https://gone.example/');
"""


async def _fts_state(db: EventDatabase) -> tuple[dict, bool, set]:
    async with db._pool.acquire() as conn:
        rows = await conn.fetch("SELECT source_id, fts_config::text AS cfg FROM events")
        nullable = await conn.fetchval(
            "SELECT is_nullable = 'YES' FROM information_schema.columns"
            " WHERE table_name = 'events' AND column_name = 'fts_config'"
        )
        indexes = {r["indexname"] for r in await conn.fetch(
            "SELECT indexname FROM pg_indexes WHERE tablename = 'events' AND indexname LIKE 'idx_events_fts%'"
        )}
    return {r["source_id"]: r["cfg"] for r in rows}, nullable, indexes


@postgres
@pytest.mark.asyncio
async def test_init_schema_migrates_an_existing_events_table():
    # init-db on a database from before the fts_config column: every row gets
    # its source's configuration (the default country's when the source is
    # gone), the column becomes NOT NULL and the Finnish-only index is
    # replaced. A second run changes nothing.
    db = EventDatabase(dsn=TEST_DSN)
    await db.connect()
    try:
        async with db._pool.acquire() as conn:
            await conn.execute("DROP TABLE IF EXISTS events CASCADE")
            await conn.execute(_OLD_EVENTS_SQL)
        by_source = {"fi-source": "finnish", "ee-source": "simple"}
        await db.init_schema(fts_by_source=by_source)
        expected = (
            {"fi-source": "finnish", "ee-source": "simple", "removed-source": "finnish"},
            False,
            {"idx_events_fts_lang"},
        )
        assert await _fts_state(db) == expected
        await db.init_schema(fts_by_source={"fi-source": "simple"})
        assert await _fts_state(db) == expected
    finally:
        await db.close()


@postgres
@pytest.mark.asyncio
async def test_fresh_schema_matches_a_migrated_one(real_db):
    await real_db.upsert_batch([make_event("Kesäleiri")])
    assert await _fts_state(real_db) == ({"test-source": "simple"}, False, {"idx_events_fts_lang"})


@postgres
@pytest.mark.asyncio
async def test_search_condition_uses_the_fts_index(real_db):
    # The query must repeat the index expression exactly, or Postgres scans
    # the table. Seq scans are switched off so the small table cannot hide it.
    from events.db import fts_condition

    await real_db.upsert_batch([make_event("Kesäleiri")])
    async with real_db._pool.acquire() as conn, conn.transaction():
        await conn.execute("SET LOCAL enable_seqscan = off")
        plan = "\n".join(r[0] for r in await conn.fetch(
            f"EXPLAIN SELECT id FROM events WHERE {fts_condition(1, [2, 3])}",
            "kesäleirille", "finnish", "simple",
        ))
    assert plan.count("Bitmap Index Scan on idx_events_fts_lang") == 2, plan


@postgres
@pytest.mark.asyncio
async def test_timed_dedup_keys_leave_out_all_day_events(real_db):
    timed = NormalizedEvent(
        title="Alkeiskurssi", starts_at=datetime(2026, 12, 1, 18), city="Kuopio",
        source_id="s", source_url="https://s.example/",
    )
    all_day = NormalizedEvent(
        title="Kesäleiri", starts_at=datetime(2026, 7, 15), is_all_day=True, city="Kuopio",
        source_id="s", source_url="https://s.example/",
    )
    await real_db.upsert_batch([timed, all_day])
    assert await real_db.get_dedup_keys() == {timed.dedup_key, all_day.dedup_key}
    assert await real_db.get_timed_dedup_keys() == {timed.dedup_key}


# ---------------------------------------------------------------------------
# events recompute-dedup-keys: stored keys to the form with the start time
# ---------------------------------------------------------------------------

HELSINKI = ZoneInfo("Europe/Helsinki")


def _stored_row(row_id: int, title: str, wall: datetime, all_day: bool, city: str, key: str) -> dict:
    # A row as asyncpg reads it: starts_at in UTC, written by a process in Finnish time.
    return {
        "id": row_id, "dedup_key": key, "title": title,
        "starts_at": wall.replace(tzinfo=HELSINKI).astimezone(UTC),
        "is_all_day": all_day, "city": city,
    }


def _old_form_rows() -> list[dict]:
    """Rows as the pipeline stored them before 2026-12-02: one per title, day and
    city (the old key was unique), several titles, times, days, cities and
    all-day events."""
    from events.models import legacy_dedup_key

    rows = []
    for title in ("Alkeiskurssi", "alkeiskurssi jatko", "Kesäleiri"):
        for day in (1, 2, 31):
            for city in ("Kuopio", "Somero"):
                all_day = day == 31
                wall = datetime(2026, 12, day) if all_day else datetime(2026, 12, day, 10 + day, 30)
                key = legacy_dedup_key(title, wall, city)
                rows.append(_stored_row(len(rows) + 1, title, wall, all_day, city, key))
    return rows


def test_recompute_of_rows_with_distinct_old_keys_never_collides():
    # Rows that differed under the old key differ under the new one.
    from events.db import plan_dedup_key_recompute

    rows = _old_form_rows()
    plan = plan_dedup_key_recompute(rows, HELSINKI)
    timed = [r for r in rows if not r["is_all_day"]]
    assert (plan.rows, len(plan.changes), plan.collisions, plan.unreproducible) == (
        len(rows), len(timed), [], [],
    )
    new_keys = list(plan.changes.values()) + [r["dedup_key"] for r in rows if r["is_all_day"]]
    assert len(set(new_keys)) == len(rows)


def test_recompute_computes_the_key_the_model_computes():
    from events.db import plan_dedup_key_recompute

    rows = _old_form_rows()
    plan = plan_dedup_key_recompute(rows, HELSINKI)
    for row in rows:
        wall = row["starts_at"].astimezone(HELSINKI).replace(tzinfo=None)
        model = NormalizedEvent(
            title=row["title"], starts_at=wall, is_all_day=row["is_all_day"], city=row["city"],
            source_id="s", source_url="https://s.example/",
        )
        assert plan.changes.get(row["id"], row["dedup_key"]) == model.dedup_key


def test_recompute_plan_finds_a_collision_and_a_key_of_neither_form():
    from events.db import plan_dedup_key_recompute
    from events.models import dedup_key_for, legacy_dedup_key

    wall = datetime(2026, 12, 1, 18)
    rows = [
        _stored_row(1, "Alkeiskurssi", wall, False, "Kuopio", legacy_dedup_key("Alkeiskurssi", wall, "Kuopio")),
        # the same event already under the new key: row 1 would get its key
        _stored_row(2, "Alkeiskurssi", wall, False, "Kuopio", dedup_key_for("Alkeiskurssi", wall, False, "Kuopio")),
        _stored_row(3, "Muu", wall, False, "Kuopio", "k3"),
    ]
    plan = plan_dedup_key_recompute(rows, HELSINKI)
    assert (plan.collisions, plan.unreproducible, plan.refused) == ([1, 2], [3], True)


def test_recompute_plan_lists_the_colliding_rows_with_the_form_of_their_keys():
    from events.db import plan_dedup_key_recompute
    from events.models import dedup_key_for, legacy_dedup_key

    wall = datetime(2026, 12, 1, 18)
    new_key = dedup_key_for("Alkeiskurssi", wall, False, "Kuopio")
    rows = [
        _stored_row(1, "Alkeiskurssi", wall, False, "Kuopio", new_key),
        # the same event written again under the old key, by a pipeline on old code
        _stored_row(2, "alkeiskurssi", wall, False, "Kuopio", legacy_dedup_key("Alkeiskurssi", wall, "Kuopio")),
        _stored_row(3, "Muu", wall, False, "Kuopio", "k3"),
    ]
    plan = plan_dedup_key_recompute(rows, HELSINKI)
    assert [(r.id, r.title, r.form, r.key, r.wall) for r in plan.collision_rows] == [
        (1, "Alkeiskurssi", "new", new_key, wall), (2, "alkeiskurssi", "old", new_key, wall),
    ]
    assert plan.collision_rows[0].stored == datetime(2026, 12, 1, 16, tzinfo=UTC)
    assert plan.old_form_duplicates == [2]


async def _keys_by_title(db: EventDatabase) -> dict[str, str]:
    async with db._pool.acquire() as conn:
        rows = await conn.fetch("SELECT title, dedup_key FROM events")
    return {r["title"]: r["dedup_key"] for r in rows}


def _naive(title: str, wall: datetime, all_day: bool = False, source: str = "s") -> NormalizedEvent:
    return NormalizedEvent(
        title=title, starts_at=wall, is_all_day=all_day, city="Kuopio",
        source_id=source, source_url=f"https://{source}.example/",
    )


async def _store_with_old_keys(db: EventDatabase, events: list[NormalizedEvent]) -> None:
    """Store the events as the pipeline did before 2026-12-02, with the old key."""
    from events.models import legacy_dedup_key

    await db.upsert_batch(events)
    async with db._pool.acquire() as conn:
        for e in events:
            await conn.execute(
                "UPDATE events SET dedup_key = $1 WHERE dedup_key = $2",
                legacy_dedup_key(e.title, e.starts_at, e.city), e.dedup_key,
            )


_STORED = [
    _naive("Alkeiskurssi", datetime(2026, 12, 1, 18)),
    _naive("Kuntonyrkkeily", datetime(2026, 12, 1, 0, 30)),  # just after midnight
    _naive("Kesäleiri", datetime(2026, 7, 15), all_day=True),
    _naive("Iltajooga", datetime(2026, 12, 1, 22, 30)),  # late: its date shifts three hours east
]


@postgres
@pytest.mark.asyncio
async def test_recompute_dry_run_counts_and_writes_nothing(real_db, helsinki_process):
    await _store_with_old_keys(real_db, _STORED)
    before = await _keys_by_title(real_db)
    result = await real_db.recompute_dedup_keys(apply=False, zone=HELSINKI)
    assert (result.rows, len(result.changes), result.collisions, result.unreproducible) == (4, 3, [], [])
    assert result.applied is False
    assert await _keys_by_title(real_db) == before


@postgres
@pytest.mark.asyncio
async def test_recompute_writes_the_model_key_and_a_second_run_changes_nothing(real_db, helsinki_process):
    await _store_with_old_keys(real_db, _STORED)
    all_day_key = (await _keys_by_title(real_db))["Kesäleiri"]
    result = await real_db.recompute_dedup_keys(apply=True, zone=HELSINKI, batch_size=1)
    assert (len(result.changes), result.zone_checked, result.applied) == (3, True, True)
    assert await _keys_by_title(real_db) == {e.title: e.dedup_key for e in _STORED}
    assert (await _keys_by_title(real_db))["Kesäleiri"] == all_day_key

    again = await real_db.recompute_dedup_keys(apply=True, zone=HELSINKI)
    assert (again.rows, again.changes, again.collisions, again.unreproducible) == (4, {}, [], [])

    # The pipeline after the recompute: the stored event is known, its second session is not.
    from events.pipeline.dedup import Deduplicator

    dedup = Deduplicator()
    dedup.load_existing_keys(await real_db.get_dedup_keys(), await real_db.get_timed_dedup_keys())
    assert dedup.check_sync(_naive("Alkeiskurssi", datetime(2026, 12, 1, 18), source="b")).is_duplicate
    assert not dedup.check_sync(_naive("Alkeiskurssi", datetime(2026, 12, 1, 10))).is_duplicate


@postgres
@pytest.mark.asyncio
async def test_recompute_refuses_a_collision_and_changes_nothing(real_db, helsinki_process):
    # Row 1 has the old key; row 2 is the same event already under the new key.
    # The old form cannot give this, so the database is not what the command
    # expects: it stops.
    await _store_with_old_keys(real_db, [_naive("Alkeiskurssi", datetime(2026, 12, 1, 18))])
    await real_db.upsert_batch([_naive("Alkeiskurssi", datetime(2026, 12, 1, 18), source="b")])
    before = await _keys_by_title(real_db)
    async with real_db._pool.acquire() as conn:
        before_rows = await conn.fetch("SELECT id, dedup_key FROM events ORDER BY id")
    result = await real_db.recompute_dedup_keys(apply=True, zone=HELSINKI, confirm_zone=True)
    assert (len(result.collisions), result.applied) == (2, False)
    assert sorted(r.form for r in result.collision_rows) == ["new", "old"]
    assert result.old_form_duplicates == [r.id for r in result.collision_rows if r.form == "old"]
    async with real_db._pool.acquire() as conn:
        assert await conn.fetch("SELECT id, dedup_key FROM events ORDER BY id") == before_rows
    assert await _keys_by_title(real_db) == before


@postgres
@pytest.mark.asyncio
async def test_recompute_refuses_when_its_time_zone_is_not_the_pipelines(real_db, helsinki_process):
    # Stored in Finnish time, read in UTC: the all-day event's midnight falls on
    # the day before, and so does 00:30, so their keys are of neither form, and
    # every timed key would be computed three hours off. The command stops instead.
    await _store_with_old_keys(real_db, _STORED)
    before = await _keys_by_title(real_db)
    result = await real_db.recompute_dedup_keys(apply=True, zone=ZoneInfo("UTC"))
    assert result.applied is False
    assert len(result.unreproducible) == 2  # the all-day event and the one at 00:30
    assert await _keys_by_title(real_db) == before


_MIDDAY = [
    _naive("Alkeiskurssi", datetime(2026, 12, 1, 12)),
    _naive("Kuntonyrkkeily", datetime(2026, 12, 2, 13, 30)),
    _naive("Jooga", datetime(2026, 7, 15, 11)),
]


@postgres
@pytest.mark.asyncio
async def test_recompute_refuses_midday_rows_in_another_zone_without_confirmation(real_db, helsinki_process):
    # The reviewer's case: every key reproduces in UTC (12:00 reads as 10:00 on
    # the same day), so only the confirmation lets the command write.
    await _store_with_old_keys(real_db, _MIDDAY)
    before = await _keys_by_title(real_db)
    result = await real_db.recompute_dedup_keys(apply=True, zone=ZoneInfo("UTC"))
    assert (result.unreproducible, result.zone_checked, result.zone_unverified) == ([], False, True)
    assert (result.refused, result.applied) == (True, False)
    assert await _keys_by_title(real_db) == before


@postgres
@pytest.mark.asyncio
async def test_recompute_of_midday_rows_in_the_right_zone_needs_the_confirmation_too(real_db, helsinki_process):
    await _store_with_old_keys(real_db, _MIDDAY)
    refused = await real_db.recompute_dedup_keys(apply=True, zone=HELSINKI)
    assert (refused.zone_unverified, refused.applied) == (True, False)
    confirmed = await real_db.recompute_dedup_keys(apply=True, zone=HELSINKI, confirm_zone=True)
    assert confirmed.applied is True
    assert await _keys_by_title(real_db) == {e.title: e.dedup_key for e in _MIDDAY}


@postgres
@pytest.mark.asyncio
async def test_recompute_reads_the_given_zone_whatever_the_process_zone(real_db, helsinki_process, monkeypatch):
    # Written by the pipeline in Finnish time, recomputed by a process in New
    # York time with --timezone Europe/Helsinki: the keys are the pipeline's.
    import time as time_module

    await _store_with_old_keys(real_db, _STORED)
    monkeypatch.setenv("TZ", "America/New_York")
    time_module.tzset()
    result = await real_db.recompute_dedup_keys(apply=True, zone=HELSINKI)
    assert (result.unreproducible, result.zone_checked, result.applied) == ([], True, True)
    assert await _keys_by_title(real_db) == {e.title: e.dedup_key for e in _STORED}
    sample = next(s for s in result.samples if s.title == "Alkeiskurssi")
    assert (sample.stored, sample.wall) == (datetime(2026, 12, 1, 16, tzinfo=UTC), datetime(2026, 12, 1, 18))


# ---------------------------------------------------------------------------
# Dedup Stage 3 (embedding): only a stored event of the same day, and of the
# same minute unless one of the two is all-day, can be the same event
# ---------------------------------------------------------------------------

_CLASS_TEXT = (
    "Kesän leiri lapsille ja nuorille: judoa, uintia ja retkiä Kuopion "
    "Väinölänniemellä koko päivän. Ilmoittautuminen seuran sivuilla."
)


def _described(title: str, wall: datetime, all_day: bool = False, source: str = "s") -> NormalizedEvent:
    return NormalizedEvent(
        title=title, description=_CLASS_TEXT, starts_at=wall, is_all_day=all_day,
        city="Kuopio", source_id=source, source_url=f"https://{source}.example/",
    )


async def _store_with_embeddings(db: EventDatabase, events: list[NormalizedEvent]) -> None:
    """Store the events and their embeddings as the registry does (adapter.py, step 6b)."""
    from events.pipeline.dedup import Embedder

    await db.upsert_batch(events)
    embedder = Embedder()
    for e in events:
        await db.update_embedding(e.dedup_key, await embedder.embed(f"{e.title} {e.description or ''}"))


async def _later_run(db: EventDatabase):
    """A deduplicator as a later run (or a later source) starts it: stored keys
    loaded, no event of its own run in the fuzzy index, Stage 3 live."""
    from events.pipeline.dedup import Deduplicator, Embedder

    dedup = Deduplicator(db=db, embedder=Embedder())
    dedup.load_existing_keys(await db.get_dedup_keys(), await db.get_timed_dedup_keys())
    return dedup


@postgres
@pytest.mark.asyncio
async def test_embedding_stage_stores_a_second_session_of_the_day_from_a_later_run(real_db):
    await _store_with_embeddings(real_db, [_described("Jooga", datetime(2026, 12, 1, 10))])
    dedup = await _later_run(real_db)
    result = await dedup.check(_described("Jooga", datetime(2026, 12, 1, 18), source="other"))
    assert result.is_duplicate is False, result


@postgres
@pytest.mark.asyncio
async def test_embedding_stage_stores_the_occurrence_a_week_later(real_db):
    await _store_with_embeddings(real_db, [_described("Jooga", datetime(2026, 12, 1, 18))])
    dedup = await _later_run(real_db)
    result = await dedup.check(_described("Jooga", datetime(2026, 12, 8, 18)))
    assert result.is_duplicate is False, result


@postgres
@pytest.mark.asyncio
async def test_embedding_stage_catches_one_event_under_two_titles_at_the_same_minute(real_db):
    # Jaccard 0.25 and different keys: only Stage 3 can see these are one event.
    await _store_with_embeddings(real_db, [_described("Kesäleiri Kuopio 2026", datetime(2026, 7, 15, 10))])
    dedup = await _later_run(real_db)
    result = await dedup.check(_described("Lasten kesäleiri", datetime(2026, 7, 15, 10), source="city"))
    assert (result.is_duplicate, result.stage) == (True, "embedding")


@postgres
@pytest.mark.asyncio
@pytest.mark.parametrize("stored_all_day", [True, False])
async def test_embedding_stage_catches_a_timed_and_an_all_day_listing_of_one_day(real_db, stored_all_day):
    day, ten = datetime(2026, 7, 15), datetime(2026, 7, 15, 10)
    stored = _described("Kesäleiri Kuopio 2026", day if stored_all_day else ten, all_day=stored_all_day)
    await _store_with_embeddings(real_db, [stored])
    dedup = await _later_run(real_db)
    listing = _described(
        "Lasten kesäleiri", ten if stored_all_day else day, all_day=not stored_all_day, source="city",
    )
    result = await dedup.check(listing)
    assert (result.is_duplicate, result.stage) == (True, "embedding")


@postgres
@pytest.mark.asyncio
async def test_embedding_stage_asks_no_event_of_the_next_day_however_close(real_db):
    # An all-day event of 1 December and one at 00:30 on 2 December are on two days.
    await _store_with_embeddings(real_db, [_described("Kesäleiri", datetime(2026, 12, 1), all_day=True)])
    dedup = await _later_run(real_db)
    result = await dedup.check(_described("Lasten kesäleiri", datetime(2026, 12, 2, 0, 30), source="city"))
    assert result.is_duplicate is False, result


# ---------------------------------------------------------------------------
# events recompute-embeddings: stored vectors to the current Embedder's
# ---------------------------------------------------------------------------

def _legacy_embedding(text: str, dimensions: int = 256) -> list[float]:
    """A vector as the Embedder built it before ba9e7cc: buckets from str
    hash(), which changes in every process."""
    import numpy as np

    text = text.lower().strip()
    vec = np.zeros(dimensions)
    for i in range(len(text) - 2):
        vec[hash(text[i:i + 3]) % dimensions] += 1.0
    return (vec / np.linalg.norm(vec)).tolist()


async def _store_with_legacy_embeddings(db: EventDatabase, events: list[NormalizedEvent]) -> None:
    await db.upsert_batch(events)
    for e in events:
        await db.update_embedding(e.dedup_key, _legacy_embedding(f"{e.title} {e.description or ''}"))


async def _embeddings(db: EventDatabase) -> dict[str, str | None]:
    async with db._pool.acquire() as conn:
        rows = await conn.fetch("SELECT title, embedding::text AS vec FROM events")
    return {r["title"]: r["vec"] for r in rows}


async def _stored_three_ways(db: EventDatabase) -> None:
    """One row with the current vector, one with a pre-ba9e7cc vector, one without."""
    await _store_with_embeddings(db, [_described("Nykyinen", datetime(2026, 7, 15, 10))])
    await _store_with_legacy_embeddings(db, [_described("Vanha", datetime(2026, 7, 15, 11))])
    await db.upsert_batch([_described("Tyhjä", datetime(2026, 7, 15, 12))])


@postgres
@pytest.mark.asyncio
async def test_recompute_embeddings_dry_run_counts_and_writes_nothing(real_db):
    await _stored_three_ways(real_db)
    before = await _embeddings(real_db)
    result = await real_db.recompute_embeddings(apply=False, batch_size=2)
    assert (result.rows, result.changed, result.empty, result.applied) == (3, 2, 1, False)
    assert await _embeddings(real_db) == before


@postgres
@pytest.mark.asyncio
@pytest.mark.parametrize("batch_size", [1, 2, 1000])
async def test_recompute_embeddings_writes_the_current_vectors_and_a_second_run_changes_nothing(
    real_db, batch_size,
):
    await _stored_three_ways(real_db)
    current = (await _embeddings(real_db))["Nykyinen"]
    result = await real_db.recompute_embeddings(apply=True, batch_size=batch_size)
    assert (result.rows, result.changed, result.empty, result.applied) == (3, 2, 1, True)

    # Every row now has the vector the pipeline stores for its text.
    expected = await real_db.recompute_embeddings(apply=False, batch_size=batch_size)
    assert (expected.rows, expected.changed) == (3, 0)
    stored = await _embeddings(real_db)
    assert stored["Nykyinen"] == current
    assert stored["Vanha"] is not None and stored["Tyhjä"] is not None
    await _store_with_embeddings(real_db, [_described("Vanha", datetime(2026, 7, 15, 11))])
    assert (await _embeddings(real_db))["Vanha"] == stored["Vanha"]

    again = await real_db.recompute_embeddings(apply=True, batch_size=batch_size)
    assert (again.rows, again.changed, again.empty) == (3, 0, 0)


@postgres
@pytest.mark.asyncio
async def test_recomputed_embedding_lets_stage_3_catch_a_row_stored_before_the_fix(real_db):
    # The same event under two titles at the same minute: only Stage 3 sees it.
    await _store_with_legacy_embeddings(real_db, [_described("Kesäleiri Kuopio 2026", datetime(2026, 7, 15, 10))])
    listing = _described("Lasten kesäleiri", datetime(2026, 7, 15, 10), source="city")
    assert (await (await _later_run(real_db)).check(listing)).is_duplicate is False

    await real_db.recompute_embeddings(apply=True, batch_size=100)
    result = await (await _later_run(real_db)).check(listing)
    assert (result.is_duplicate, result.stage) == (True, "embedding")


# ---------------------------------------------------------------------------
# A start that carried a zone, through the database and back
# ---------------------------------------------------------------------------

@pytest.fixture
def helsinki_process(monkeypatch):
    """This process in Finnish time, as on a pipeline host in Finland (asyncpg
    writes a naive datetime as a time of the process's zone)."""
    import time as time_module

    monkeypatch.setenv("TZ", "Europe/Helsinki")
    time_module.tzset()
    yield
    monkeypatch.undo()
    time_module.tzset()


@postgres
@pytest.mark.asyncio
async def test_a_formerly_zoned_start_keeps_its_key_through_the_database(real_db, helsinki_process):
    from zoneinfo import ZoneInfo

    from events.models import RawEvent, SourceConfig, dedup_key_for
    from events.pipeline.normalize import normalize_event

    config = SourceConfig(
        id="s", name="S", url="https://s.example/", fetch={"method": "http"},
        extract={"method": "jsonld"}, location={"default_city": "Kuopio", "geocode": False},
    )
    raw = RawEvent(title="Ilta-avanto", start_date="2026-07-15T22:30:00Z", start_time="22:30")
    event = normalize_event(raw, config)
    await real_db.upsert_batch([event])
    async with real_db._pool.acquire() as conn:
        row = await conn.fetchrow("SELECT dedup_key, title, starts_at, is_all_day, city FROM events")
    wall = row["starts_at"].astimezone(ZoneInfo("Europe/Helsinki")).replace(tzinfo=None)
    assert wall == datetime(2026, 7, 16, 1, 30)
    assert dedup_key_for(row["title"], wall, row["is_all_day"], row["city"]) == row["dedup_key"]
    assert await real_db.get_dedup_keys() == {event.dedup_key}

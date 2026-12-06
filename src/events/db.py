"""Database operations — PostgreSQL + PostGIS storage for events."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import asyncpg
import structlog
from pydantic import BaseModel

from events.models import NormalizedEvent, dedup_key_for, legacy_dedup_key

logger = structlog.get_logger()


class DedupKeySample(BaseModel):
    """One stored row as the recompute reads it, for the operator to check the zone."""
    id: int
    title: str
    stored: datetime  # the instant in the database (UTC)
    wall: datetime  # the wall clock it reads in the given zone


class DedupKeyCollision(DedupKeySample):
    """A row that would share its key with another row."""
    key: str  # the key the rows would share
    form: str  # the form of the row's present key: "old", "new" or "neither"


class DedupKeyRecompute(BaseModel):
    """What `events recompute-dedup-keys` found in the events table, and whether it wrote."""
    rows: int = 0
    zone: str = ""  # the IANA zone the stored instants were read in
    changes: dict[int, str] = {}  # row id -> its key with the start time
    collisions: list[int] = []  # ids of rows that would share a key with another row
    collision_rows: list[DedupKeyCollision] = []  # those rows, grouped by the key they would share
    unreproducible: list[int] = []  # ids of rows whose key neither form gives from their columns
    # Some row's key would not come out of its columns if it were read three
    # hours east of `zone`, and some row's if read three hours west: a wrong
    # zone that far off would show as unreproducible keys, so `zone` is checked.
    zone_checked: bool = False
    zone_confirmed: bool = False  # the operator confirmed the zone (--confirm-timezone)
    samples: list[DedupKeySample] = []
    applied: bool = False

    @property
    def zone_unverified(self) -> bool:
        """Keys would be written in a zone the data cannot check and nobody confirmed."""
        return bool(self.changes) and not (self.zone_checked or self.zone_confirmed)

    @property
    def refused(self) -> bool:
        return bool(self.collisions or self.unreproducible or self.zone_unverified)

    @property
    def old_form_duplicates(self) -> list[int]:
        """Ids of old-form rows that collide only with one new-form row: the same
        title, day, minute and city twice, which a pipeline on the code from
        before 2026-12-02 writes after the recompute. The command does not
        delete them; the operator does (see docs/DEPLOYMENT.md)."""
        groups: dict[str, list[DedupKeyCollision]] = {}
        for row in self.collision_rows:
            groups.setdefault(row.key, []).append(row)
        return sorted(
            next(r.id for r in group if r.form == "old")
            for group in groups.values()
            if sorted(r.form for r in group) == ["new", "old"]
        )


def stored_wall_clock(starts_at: datetime, zone: ZoneInfo) -> datetime:
    """The naive local wall clock the pipeline normalized, read back in `zone`."""
    return starts_at.astimezone(zone).replace(tzinfo=None)


# How far off a zone the check in plan_dedup_key_recompute must be able to see.
ZONE_CHECK_HOURS = 3
SAMPLE_ROWS = 5


def _reproduces(stored: str, title: str, wall: datetime, all_day: bool, city: str) -> bool:
    return stored in (dedup_key_for(title, wall, all_day, city), legacy_dedup_key(title, wall, city))


def plan_dedup_key_recompute(
    rows: list[Mapping], zone: ZoneInfo, confirm_zone: bool = False,
) -> DedupKeyRecompute:
    """The key each stored row gets, computed from its own columns with the
    model's `dedup_key_for`, its start read in `zone`. A row whose key already
    has that form keeps it (an all-day row always does). A row whose key is the
    old form computed from its columns gets the new one. A row whose key is
    neither form is unreproducible: written another way, or read in another
    time zone than it was written in. Rows that differed under the old key
    differ under the new one, so a collision means the table is not what the
    command expects.

    A wrong zone shows only on a row whose key it changes: an old-form key has
    the date alone, so a midday row reads the same date in a zone hours off.
    The zone counts as checked when some row would not reproduce its key read
    `ZONE_CHECK_HOURS` east of `zone`, and some row read that far west (an
    all-day row, a row near midnight, a row already under the new key).
    Without that, keys are written only with `confirm_zone`."""
    result = DedupKeyRecompute(rows=len(rows), zone=zone.key, zone_confirmed=confirm_zone)
    by_key: dict[str, list[int]] = {}
    shift = timedelta(hours=ZONE_CHECK_HOURS)
    east = west = False
    read: dict[int, tuple[str, datetime, datetime, str]] = {}  # id -> title, stored, wall, form
    for row in rows:
        title, city, stored = row["title"], row["city"], row["dedup_key"]
        all_day = bool(row["is_all_day"])
        row_tz_name = row.get("timezone") if hasattr(row, "get") else None
        row_zone = ZoneInfo(row_tz_name) if row_tz_name else zone
        wall = stored_wall_clock(row["starts_at"], row_zone)
        key = dedup_key_for(title, wall, all_day, city)
        if stored == key:
            form = "new"
        elif stored == legacy_dedup_key(title, wall, city):
            result.changes[row["id"]] = key
            form = "old"
        else:
            result.unreproducible.append(row["id"])
            key, form = stored, "neither"
        reproduced = form != "neither"
        if reproduced:
            east = east or not _reproduces(stored, title, wall + shift, all_day, city)
            west = west or not _reproduces(stored, title, wall - shift, all_day, city)
        by_key.setdefault(key, []).append(row["id"])
        read[row["id"]] = (title, row["starts_at"], wall, form)
    result.collisions = sorted(i for ids in by_key.values() if len(ids) > 1 for i in ids)
    result.collision_rows = [
        DedupKeyCollision(id=i, title=read[i][0], stored=read[i][1], wall=read[i][2], form=read[i][3], key=key)
        for key, ids in by_key.items() if len(ids) > 1 for i in ids
    ]
    result.zone_checked = east and west
    # Rows that would change first: their keys are the ones the zone decides.
    sample_ids = sorted(read, key=lambda i: i not in result.changes)[:SAMPLE_ROWS]
    result.samples = [
        DedupKeySample(id=i, title=read[i][0], stored=read[i][1], wall=read[i][2]) for i in sample_ids
    ]
    return result


class EventDatabase:
    """
    PostgreSQL event storage with PostGIS for location queries.

    Uses asyncpg for async operations. Connection pooling is handled
    by asyncpg's built-in pool.
    """

    def __init__(self, dsn: str = "postgresql://localhost/hobby_events"):
        self.dsn = dsn
        self._pool = None

    async def connect(self):
        """Initialize connection pool (closing any previous pool first)."""
        if self._pool is not None:
            await self._pool.close()
            self._pool = None
        self._pool = await asyncpg.create_pool(self.dsn, min_size=2, max_size=10)
        logger.info("db_connected", dsn=self.dsn.split("@")[-1])  # Log without credentials

    async def close(self):
        if self._pool is not None:
            await self._pool.close()
            self._pool = None

    async def init_schema(self, fts_by_source: Mapping[str, str] | None = None):
        """Create tables if they don't exist and bring an existing database up to date.

        `fts_by_source` maps a source id to its country's text search
        configuration; it fills `fts_config` on rows stored before the column
        existed. Rows of a source not in it get the default country's.
        """
        async with self._pool.acquire() as conn:
            await conn.execute(SCHEMA_SQL)
            await self._backfill_fts_config(conn, fts_by_source or {})
            await conn.execute(FTS_INDEX_SQL)
            # pgvector is optional — try to enable it
            try:
                await conn.execute(PGVECTOR_SQL)
                logger.info("schema_initialized", pgvector=True)
            except (asyncpg.UndefinedObjectError, asyncpg.UndefinedFunctionError, asyncpg.FeatureNotSupportedError):
                logger.info("schema_initialized", pgvector=False)
            except Exception as e:
                logger.warning("pgvector_init_failed", error=str(e))
                logger.info("schema_initialized", pgvector=False)

    @staticmethod
    async def _backfill_fts_config(conn, fts_by_source: Mapping[str, str]) -> None:
        """Fill fts_config where it is NULL (rows from before the column), then
        make the column NOT NULL. A no-op on a database that has no such rows."""
        from events.country import fts_config

        is_not_null = await conn.fetchval(
            """
            SELECT attnotnull FROM pg_attribute
            WHERE attrelid = 'events'::regclass AND attname = 'fts_config'
            """
        )
        if is_not_null:
            return

        async with conn.transaction():
            if fts_by_source:
                await conn.execute(
                    """
                    UPDATE events e SET fts_config = m.cfg::regconfig
                    FROM unnest($1::text[], $2::text[]) AS m(source_id, cfg)
                    WHERE e.fts_config IS NULL AND e.source_id = m.source_id
                    """,
                    list(fts_by_source), list(fts_by_source.values()),
                )
            filled = await conn.execute(
                "UPDATE events SET fts_config = $1::regconfig WHERE fts_config IS NULL",
                fts_config(None),
            )
            await conn.execute("ALTER TABLE events ALTER COLUMN fts_config SET NOT NULL")
        if filled != "UPDATE 0":
            logger.info("fts_config_default_backfill", rows=filled.split()[-1])

    async def upsert_event(self, event: NormalizedEvent) -> bool:
        """
        Insert or update an event.

        Returns True if the event was newly inserted, False if updated.
        Uses dedup_key as the conflict resolution key.
        """
        async with self._pool.acquire() as conn:
            return await self._upsert(conn, event)

    @staticmethod
    def _aware(dt: datetime | None, tz_name: str | None) -> datetime | None:
        if dt is None or dt.tzinfo is not None or not tz_name:
            return dt
        return dt.replace(tzinfo=ZoneInfo(tz_name))

    @staticmethod
    async def _upsert(conn, event: NormalizedEvent) -> bool:
        starts_at = EventDatabase._aware(event.starts_at, event.timezone)
        ends_at = EventDatabase._aware(event.ends_at, event.timezone)
        # xmax is 0 only on a freshly inserted row version; the command tag
        # reads "INSERT 0 1" for an insert and for an update alike.
        return await conn.fetchval(
            """
            INSERT INTO events (
                dedup_key, title, description, starts_at, ends_at, is_all_day,
                location_name, address, city, latitude, longitude, geom,
                price_text, price_cents, is_free, registration_url,
                categories, age_group, organizer, image_url,
                source_id, source_url, source_event_id, fts_config, timezone,
                updated_at
            ) VALUES (
                $1, $2, $3, $4, $5, $6,
                $7, $8, $9, $10::float8, $11::float8,
                CASE WHEN $10 IS NOT NULL AND $11 IS NOT NULL
                     THEN ST_SetSRID(ST_MakePoint($11::float8, $10::float8), 4326)
                     ELSE NULL END,
                $12, $13::int4, $14, $15,
                $16::text[], $17, $18, $19,
                $20, $21, $22, $23::regconfig, $24,
                NOW()
            )
            ON CONFLICT (dedup_key) DO UPDATE SET
                title = EXCLUDED.title,
                description = COALESCE(EXCLUDED.description, events.description),
                starts_at = EXCLUDED.starts_at,
                ends_at = COALESCE(EXCLUDED.ends_at, events.ends_at),
                location_name = COALESCE(EXCLUDED.location_name, events.location_name),
                address = COALESCE(EXCLUDED.address, events.address),
                latitude = CASE WHEN EXCLUDED.geom IS NOT NULL THEN EXCLUDED.latitude ELSE events.latitude END,
                longitude = CASE WHEN EXCLUDED.geom IS NOT NULL THEN EXCLUDED.longitude ELSE events.longitude END,
                geom = COALESCE(EXCLUDED.geom, events.geom),
                price_text = COALESCE(EXCLUDED.price_text, events.price_text),
                price_cents = COALESCE(EXCLUDED.price_cents, events.price_cents),
                is_free = CASE
                    WHEN EXCLUDED.price_cents IS NOT NULL OR EXCLUDED.price_text IS NOT NULL
                    THEN EXCLUDED.is_free
                    ELSE EXCLUDED.is_free OR events.is_free
                END,
                registration_url = COALESCE(EXCLUDED.registration_url, events.registration_url),
                categories = CASE
                    WHEN cardinality(EXCLUDED.categories) > 0
                         AND NOT (EXCLUDED.categories = ARRAY['other']::text[]
                                  AND cardinality(events.categories) > 0
                                  AND events.categories <> ARRAY['other']::text[])
                    THEN EXCLUDED.categories
                    ELSE events.categories
                END,
                age_group = COALESCE(EXCLUDED.age_group, events.age_group),
                organizer = COALESCE(EXCLUDED.organizer, events.organizer),
                image_url = COALESCE(EXCLUDED.image_url, events.image_url),
                source_event_id = COALESCE(EXCLUDED.source_event_id, events.source_event_id),
                timezone = COALESCE(EXCLUDED.timezone, events.timezone),
                updated_at = NOW()
                -- fts_config stays with source_id: the row keeps the first source's country
            RETURNING (xmax = 0)
            """,
            event.dedup_key,
            event.title,
            event.description,
            starts_at,
            ends_at,
            event.is_all_day,
            event.location_name,
            event.address,
            event.city,
            event.latitude,
            event.longitude,
            event.price_text,
            event.price_cents,
            event.is_free,
            event.registration_url,
            [c.value for c in event.categories],
            event.age_group,
            event.organizer,
            event.image_url,
            event.source_id,
            event.source_url,
            event.source_event_id,
            event.fts_config,
            event.timezone,
        )

    async def upsert_batch(self, events: list[NormalizedEvent]) -> tuple[int, int]:
        """Upsert a batch of events in one transaction. Returns (inserted, updated) counts.

        A failure rolls the whole batch back, so a failed batch stores nothing.
        """
        inserted = updated = 0
        async with self._pool.acquire() as conn, conn.transaction():
            for event in events:
                if await self._upsert(conn, event):
                    inserted += 1
                else:
                    updated += 1
        return inserted, updated

    async def get_dedup_keys(self) -> set[str]:
        """Load all existing dedup keys for the deduplicator."""
        async with self._pool.acquire() as conn:
            rows = await conn.fetch("SELECT dedup_key FROM events")
            return {row["dedup_key"] for row in rows}

    async def recompute_dedup_keys(
        self, apply: bool, zone: ZoneInfo, confirm_zone: bool = False, batch_size: int = 5000,
    ) -> DedupKeyRecompute:
        """Give every stored row the key with the start time (2026-12-02), its
        start read in `zone`, in one transaction, updating `batch_size` rows per
        statement. Without `apply`, or when the plan refuses (a collision, an
        unreproducible key, a zone the data cannot check and `confirm_zone` not
        given), nothing is written. No other table stores a dedup key."""
        async with self._pool.acquire() as conn, conn.transaction():
            if apply:
                # Writers wait until the transaction ends; readers (the API) do not.
                await conn.execute("LOCK TABLE events IN SHARE ROW EXCLUSIVE MODE")
            rows = await conn.fetch(
                "SELECT id, dedup_key, title, starts_at, is_all_day, city, timezone FROM events ORDER BY id"
            )
            result = plan_dedup_key_recompute(rows, zone, confirm_zone)
            if apply and not result.refused:
                changes = list(result.changes.items())
                for start in range(0, len(changes), batch_size):
                    batch = changes[start:start + batch_size]
                    await conn.execute(
                        """
                        UPDATE events e SET dedup_key = m.key
                        FROM unnest($1::bigint[], $2::text[]) AS m(id, key)
                        WHERE e.id = m.id
                        """,
                        [row_id for row_id, _ in batch], [key for _, key in batch],
                    )
                result.applied = True
        return result

    async def get_timed_dedup_keys(self) -> set[str]:
        """The keys of stored events with a start time. Until the stored keys are
        recomputed, some have the form without the time (see Deduplicator._is_known)."""
        async with self._pool.acquire() as conn:
            rows = await conn.fetch("SELECT dedup_key FROM events WHERE is_all_day IS NOT TRUE")
            return {row["dedup_key"] for row in rows}

    async def get_upcoming_events(
        self,
        source_timezones: Mapping[str, ZoneInfo] | None = None,
        default_tz: ZoneInfo | None = None,
    ) -> list[NormalizedEvent]:
        """Load upcoming stored events in their local timezone for Stage 2 fuzzy dedup."""
        from events.country import country_timezone

        fallback_tz = default_tz or country_timezone(None)
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                """
                SELECT e.title, e.starts_at, e.is_all_day, e.city,
                       e.source_id, e.source_url, e.timezone, si.country
                FROM events e
                LEFT JOIN source_inventory si ON si.source_id = e.source_id
                WHERE e.starts_at >= NOW() - INTERVAL '1 day'
                """
            )
        events: list[NormalizedEvent] = []
        for row in rows:
            tz_zone: ZoneInfo | None = None
            if row["timezone"]:
                try:
                    tz_zone = ZoneInfo(row["timezone"])
                except Exception:
                    tz_zone = None
            if tz_zone is None and source_timezones and row["source_id"] in source_timezones:
                tz_zone = source_timezones[row["source_id"]]
            if tz_zone is None and row["country"]:
                try:
                    tz_zone = country_timezone(row["country"])
                except Exception:
                    tz_zone = None
            if tz_zone is None:
                tz_zone = fallback_tz

            starts = row["starts_at"]
            if starts.tzinfo is not None:
                starts = starts.astimezone(tz_zone).replace(tzinfo=None)
            events.append(
                NormalizedEvent(
                    title=row["title"],
                    starts_at=starts,
                    is_all_day=bool(row["is_all_day"]),
                    city=row["city"],
                    source_id=row["source_id"],
                    source_url=row["source_url"],
                    timezone=tz_zone.key,
                )
            )
        return events

    async def search_nearby(
        self,
        lat: float,
        lng: float,
        radius_km: float = 25.0,
        limit: int = 50,
        category: str | None = None,
        from_date: datetime | None = None,
    ) -> list[dict]:
        """Search for events near a location."""
        from_date = from_date or datetime.now(UTC)

        query = """
            SELECT *,
                   ST_Distance(geom::geography, ST_SetSRID(ST_MakePoint($2, $1), 4326)::geography) / 1000.0 AS distance_km
            FROM events
            WHERE starts_at >= $3
              AND geom IS NOT NULL
              AND ST_DWithin(
                  geom::geography,
                  ST_SetSRID(ST_MakePoint($2, $1), 4326)::geography,
                  $4 * 1000
              )
        """
        params = [lat, lng, from_date, radius_km]

        if category:
            query += " AND $5 = ANY(categories)"
            params.append(category)

        query += " ORDER BY starts_at ASC LIMIT $" + str(len(params) + 1)
        params.append(limit)

        async with self._pool.acquire() as conn:
            rows = await conn.fetch(query, *params)
            return [dict(row) for row in rows]

    # ------------------------------------------------------------------
    # Page change detection
    # ------------------------------------------------------------------

    async def get_page_hash(self, source_id: str) -> str | None:
        """Get the stored content hash for a source."""
        async with self._pool.acquire() as conn:
            return await conn.fetchval(
                "SELECT content_hash FROM page_hashes WHERE source_id = $1",
                source_id,
            )

    async def update_page_hash(self, source_id: str, content_hash: str, changed: bool):
        """Update the page hash. Sets last_changed only if content actually changed."""
        async with self._pool.acquire() as conn:
            if changed:
                await conn.execute(
                    """
                    INSERT INTO page_hashes (source_id, content_hash, last_changed, last_checked)
                    VALUES ($1, $2, NOW(), NOW())
                    ON CONFLICT (source_id) DO UPDATE SET
                        content_hash = $2, last_changed = NOW(), last_checked = NOW()
                    """,
                    source_id, content_hash,
                )
            else:
                await conn.execute(
                    """
                    INSERT INTO page_hashes (source_id, content_hash, last_checked)
                    VALUES ($1, $2, NOW())
                    ON CONFLICT (source_id) DO UPDATE SET last_checked = NOW()
                    """,
                    source_id, content_hash,
                )

    async def clear_page_hash(self, source_id: str):
        """Forget the stored hash so the next run extracts the page again.

        last_changed stays as it is, so the healing detector still sees when
        the page last moved.
        """
        async with self._pool.acquire() as conn:
            await conn.execute(
                """
                UPDATE page_hashes SET content_hash = '', last_checked = NOW()
                WHERE source_id = $1
                """,
                source_id,
            )

    # ------------------------------------------------------------------
    # Self-healing
    # ------------------------------------------------------------------

    async def get_page_hash_status(self, source_ids: list[str]) -> dict[str, dict]:
        """Get page hash info for multiple sources.

        Returns {source_id: {last_changed: datetime, last_checked: datetime}}.
        Sources without a page_hashes row are omitted.
        """
        if not source_ids:
            return {}
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                """
                SELECT source_id, last_changed, last_checked
                FROM page_hashes
                WHERE source_id = ANY($1::text[])
                """,
                source_ids,
            )
            return {
                row["source_id"]: {
                    "last_changed": row["last_changed"],
                    "last_checked": row["last_checked"],
                }
                for row in rows
            }

    async def record_heal_action(
        self,
        source_id: str,
        action: str,
        reason: str,
        events_before: int | None = None,
        events_after: int | None = None,
        config_diff: str | None = None,
        claude_output: str | None = None,
    ):
        """Log a healing action to the heal_log table."""
        async with self._pool.acquire() as conn:
            await conn.execute(
                """
                INSERT INTO heal_log (source_id, action, reason, events_before, events_after, config_diff, claude_output)
                VALUES ($1, $2, $3, $4, $5, $6, $7)
                """,
                source_id, action, reason, events_before, events_after, config_diff, claude_output,
            )

    # ------------------------------------------------------------------
    # Outreach
    # ------------------------------------------------------------------

    async def record_outreach(
        self,
        source_id: str,
        org_name: str | None = None,
        org_url: str | None = None,
        contact_email: str | None = None,
        platform: str | None = None,
        country_id: str | None = None,
        subject: str | None = None,
        body: str | None = None,
        language: str | None = None,
        status: str = "researched",
        research_notes: str | None = None,
    ) -> int:
        """Insert an outreach record. Returns the row id."""
        async with self._pool.acquire() as conn:
            return await conn.fetchval(
                """
                INSERT INTO outreach_log
                    (source_id, org_name, org_url, contact_email, platform,
                     country_id, subject, body, language, status, research_notes)
                VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11)
                RETURNING id
                """,
                source_id, org_name, org_url, contact_email, platform,
                country_id, subject, body, language, status, research_notes,
            )

    async def update_outreach(self, outreach_id: int, **fields):
        """Update an outreach record with arbitrary fields."""
        if not fields:
            return
        allowed = {
            "status", "subject", "body", "contact_email", "platform",
            "research_notes", "reply_summary", "api_url", "ical_url",
            "sent_at", "replied_at", "language",
        }
        parts = []
        values = []
        for key, val in fields.items():
            if key not in allowed:
                continue
            values.append(val)
            parts.append(f"{key} = ${len(values)}")
        if not parts:
            return
        values.append(outreach_id)
        sql = f"UPDATE outreach_log SET {', '.join(parts)} WHERE id = ${len(values)}"
        async with self._pool.acquire() as conn:
            await conn.execute(sql, *values)

    async def get_outreach(
        self,
        status: str | None = None,
        country_id: str | None = None,
        source_id: str | None = None,
        limit: int = 50,
    ) -> list[dict]:
        """Query outreach records with optional filters."""
        conditions = []
        params: list = []
        if status:
            params.append(status)
            conditions.append(f"status = ${len(params)}")
        if country_id:
            from events.country import resolve_country_id

            resolved = resolve_country_id(country_id) or country_id.strip().lower()
            params.append(resolved.lower())
            params.append(country_id.strip().lower())
            conditions.append(
                f"(LOWER(country_id) = ${len(params) - 1} OR LOWER(country_id) = ${len(params)})"
            )
        if source_id:
            params.append(source_id)
            conditions.append(f"source_id = ${len(params)}")
        where = ("WHERE " + " AND ".join(conditions)) if conditions else ""
        params.append(limit)
        sql = f"""
            SELECT * FROM outreach_log {where}
            ORDER BY created_at DESC LIMIT ${len(params)}
        """
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(sql, *params)
            return [dict(row) for row in rows]

    async def get_llm_sources_for_outreach(
        self,
        country_id: str | None = None,
        limit: int = 50,
    ) -> list[dict]:
        """Find LLM/smart sources not yet in outreach_log."""
        from events.country import resolve_country_id

        params: list = []
        country_filter = ""
        if country_id:
            resolved = resolve_country_id(country_id) or country_id.lower()
            params.append(resolved.lower())
            country_filter = f"AND LOWER(COALESCE(si.country, 'finland')) = ${len(params)}"
        params.append(limit)
        sql = f"""
            SELECT si.source_id, si.name, si.url, si.extract_method,
                   si.default_city, si.tags, si.country
            FROM source_inventory si
            WHERE si.enabled = TRUE
              AND si.extract_method IN ('llm', 'smart')
              AND NOT EXISTS (
                  SELECT 1 FROM outreach_log ol
                  WHERE ol.source_id = si.source_id
              )
              {country_filter}
            ORDER BY si.name
            LIMIT ${len(params)}
        """
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(sql, *params)
            return [dict(row) for row in rows]

    async def get_outreach_stats(self) -> dict[str, int]:
        """Get counts by outreach status."""
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT status, count(*) AS cnt FROM outreach_log GROUP BY status"
            )
            return {row["status"]: row["cnt"] for row in rows}

    # ------------------------------------------------------------------
    # Embedding dedup
    # ------------------------------------------------------------------

    async def find_similar_events(
        self,
        embedding: list[float],
        city: str,
        starts_at: datetime,
        is_all_day: bool,
        threshold: float = 0.85,
        limit: int = 5,
        tz: ZoneInfo | None = None,
    ) -> list[dict]:
        """Find stored events with similar embeddings that can be the same event:
        same city, start on the same local date, and either the same start minute
        or at least one of the two all-day (the rule of the dedup key).
        """
        if not embedding or not any(embedding):
            return []
        local = starts_at
        if local.tzinfo is not None:
            if tz is not None:
                local = local.astimezone(tz)
            day = datetime.combine(local.date(), datetime.min.time(), tzinfo=local.tzinfo)
            minute = local.replace(second=0, microsecond=0)
        elif tz is not None:
            day = datetime.combine(local.date(), datetime.min.time(), tzinfo=tz)
            minute = local.replace(second=0, microsecond=0, tzinfo=tz)
        else:
            day = datetime.combine(local.date(), datetime.min.time())
            minute = local.replace(second=0, microsecond=0)
        try:
            async with self._pool.acquire() as conn:
                rows = await conn.fetch(
                    """
                    SELECT dedup_key, title, source_id,
                           1 - (embedding <=> $1::vector) AS similarity
                    FROM events
                    WHERE LOWER(city) = LOWER($2)
                      AND starts_at >= $5 AND starts_at < $6
                      AND (COALESCE(is_all_day, FALSE) OR $7
                           OR (starts_at >= $8 AND starts_at < $9))
                      AND embedding IS NOT NULL
                      AND 1 - (embedding <=> $1::vector) >= $3
                    ORDER BY embedding <=> $1::vector
                    LIMIT $4
                    """,
                    str(embedding), city, threshold, limit,
                    day, day + timedelta(days=1), is_all_day,
                    minute, minute + timedelta(minutes=1),
                )
                return [dict(row) for row in rows]
        except (asyncpg.UndefinedObjectError, asyncpg.UndefinedFunctionError, asyncpg.UndefinedColumnError):
            return []  # pgvector not available
        except Exception as e:
            logger.warning("find_similar_events_error", error=str(e))
            return []

    async def update_embedding(self, dedup_key: str, embedding: list[float]):
        """Store an embedding for an event."""
        if not embedding or not any(embedding):
            return
        try:
            async with self._pool.acquire() as conn:
                await conn.execute(
                    "UPDATE events SET embedding = $1::vector WHERE dedup_key = $2",
                    str(embedding), dedup_key,
                )
        except (asyncpg.UndefinedObjectError, asyncpg.UndefinedFunctionError, asyncpg.UndefinedColumnError):
            pass  # pgvector not available
        except Exception as e:
            logger.warning("update_embedding_error", dedup_key=dedup_key, error=str(e))

    async def update_embeddings_batch(self, pairs: list[tuple[str, list[float]]]) -> None:
        """Store embeddings for multiple events in one statement."""
        valid = [(k, str(emb)) for k, emb in pairs if emb and any(emb)]
        if not valid:
            return
        try:
            async with self._pool.acquire() as conn:
                await conn.execute(
                    """
                    UPDATE events e SET embedding = m.emb::vector
                    FROM unnest($1::text[], $2::text[]) AS m(dedup_key, emb)
                    WHERE e.dedup_key = m.dedup_key
                    """,
                    [k for k, _ in valid],
                    [v for _, v in valid],
                )
        except (asyncpg.UndefinedObjectError, asyncpg.UndefinedFunctionError, asyncpg.UndefinedColumnError):
            pass  # pgvector not available
        except Exception as e:
            logger.warning("update_embeddings_batch_error", count=len(valid), error=str(e))

    # ------------------------------------------------------------------
    # Geocode cache
    # ------------------------------------------------------------------

    async def get_geocode_cache(self) -> dict[str, tuple[float, float] | None]:
        """Load all cached geocode results."""
        async with self._pool.acquire() as conn:
            rows = await conn.fetch("SELECT address_key, latitude, longitude FROM geocode_cache")
            cache: dict[str, tuple[float, float] | None] = {}
            for row in rows:
                if row["latitude"] is not None:
                    cache[row["address_key"]] = (row["latitude"], row["longitude"])
                else:
                    cache[row["address_key"]] = None
            return cache

    async def save_geocode(self, address_key: str, lat: float | None, lng: float | None):
        """Save a geocode result to persistent cache."""
        async with self._pool.acquire() as conn:
            await conn.execute(
                """
                INSERT INTO geocode_cache (address_key, latitude, longitude)
                VALUES ($1, $2, $3)
                ON CONFLICT (address_key) DO NOTHING
                """,
                address_key, lat, lng,
            )

    # ------------------------------------------------------------------
    # Source run metrics
    # ------------------------------------------------------------------

    async def record_run(
        self,
        source_id: str,
        duration_secs: float,
        raw_count: int,
        normalized_count: int,
        new_count: int,
        duplicate_count: int,
        error_count: int,
        errors: list[str],
        success: bool,
    ):
        """Record metrics for a pipeline run."""
        async with self._pool.acquire() as conn:
            await conn.execute(
                """
                INSERT INTO source_runs
                    (source_id, duration_secs, raw_count, normalized_count,
                     new_count, duplicate_count, error_count, errors, success)
                VALUES ($1, $2, $3, $4, $5, $6, $7, $8::text[], $9)
                """,
                source_id, duration_secs, raw_count, normalized_count,
                new_count, duplicate_count, error_count, errors, success,
            )

    async def get_source_status(self) -> list[dict]:
        """Get latest run stats per source."""
        async with self._pool.acquire() as conn:
            rows = await conn.fetch("""
                SELECT DISTINCT ON (source_id)
                    source_id, started_at, duration_secs,
                    raw_count, new_count, error_count, success
                FROM source_runs
                ORDER BY source_id, started_at DESC, id DESC
            """)
            return [dict(row) for row in rows]

    # ------------------------------------------------------------------
    # Source inventory
    # ------------------------------------------------------------------

    async def sync_source_inventory(self, sources: list[dict]):
        """Sync YAML configs to the source_inventory table."""
        async with self._pool.acquire() as conn:
            for s in sources:
                await conn.execute(
                    """
                    INSERT INTO source_inventory
                        (source_id, name, url, fetch_method, extract_method,
                         default_city, country, enabled, tags, schedule, updated_at)
                    VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9::text[], $10, NOW())
                    ON CONFLICT (source_id) DO UPDATE SET
                        name = $2, url = $3, fetch_method = $4, extract_method = $5,
                        default_city = $6, country = $7, enabled = $8, tags = $9::text[],
                        schedule = $10, updated_at = NOW()
                    """,
                    s["id"], s["name"], s["url"], s["fetch"], s["extract"],
                    s["city"], s.get("country"), s["enabled"], s["tags"], s["schedule"],
                )

    async def get_source_dashboard(self) -> list[dict]:
        """Get full source dashboard: inventory + last run stats + event counts."""
        async with self._pool.acquire() as conn:
            rows = await conn.fetch("""
                SELECT
                    si.source_id,
                    si.name,
                    si.fetch_method,
                    si.extract_method,
                    si.default_city,
                    si.enabled,
                    si.tags,
                    sr.started_at AS last_run,
                    sr.duration_secs,
                    sr.raw_count AS last_raw,
                    sr.new_count AS last_new,
                    sr.error_count AS last_errors,
                    sr.success AS last_success,
                    ec.event_count,
                    ec.future_count
                FROM source_inventory si
                LEFT JOIN LATERAL (
                    SELECT * FROM source_runs
                    WHERE source_id = si.source_id
                    ORDER BY started_at DESC, id DESC LIMIT 1
                ) sr ON true
                LEFT JOIN LATERAL (
                    SELECT
                        count(*) AS event_count,
                        count(*) FILTER (WHERE starts_at >= NOW()) AS future_count
                    FROM events WHERE source_id = si.source_id
                ) ec ON true
                ORDER BY ec.future_count DESC NULLS LAST, si.source_id
            """)
            return [dict(row) for row in rows]

    async def search_city(
        self,
        city: str,
        limit: int = 50,
        category: str | None = None,
        from_date: datetime | None = None,
    ) -> list[dict]:
        """Search for events in a specific city."""
        from_date = from_date or datetime.now(UTC)

        query = """
            SELECT * FROM events
            WHERE LOWER(city) = LOWER($1)
              AND starts_at >= $2
        """
        params: list = [city, from_date]

        if category:
            query += " AND $3 = ANY(categories)"
            params.append(category)

        query += " ORDER BY starts_at ASC LIMIT $" + str(len(params) + 1)
        params.append(limit)

        async with self._pool.acquire() as conn:
            rows = await conn.fetch(query, *params)
            return [dict(row) for row in rows]

    # ------------------------------------------------------------------
    # Health monitoring
    # ------------------------------------------------------------------

    async def get_run_history(self, source_id: str, limit: int = 10) -> list[dict]:
        """Get the last N runs for a specific source."""
        async with self._pool.acquire() as conn:
            rows = await conn.fetch("""
                SELECT source_id, started_at, duration_secs,
                       raw_count, normalized_count, new_count,
                       duplicate_count, error_count, errors, success
                FROM source_runs
                WHERE source_id = $1
                ORDER BY started_at DESC, id DESC
                LIMIT $2
            """, source_id, limit)
            return [dict(row) for row in rows]

    async def get_silent_sources(self, days: int) -> list[dict]:
        """Sources whose runs have brought no event for `days` days.

        A row per source whose latest run succeeded, whose first run is at least
        `days` old, and none of whose runs in the last `days` days extracted an
        event (raw_count > 0). `last_events_at` is the latest run that did (None:
        never); `page_last_changed` is when its page hash last moved (None: not
        a hashed source), so the caller can tell an unchanged page from an empty one.
        """
        async with self._pool.acquire() as conn:
            rows = await conn.fetch("""
                WITH per_source AS (
                    SELECT
                        source_id,
                        MIN(started_at) AS first_run,
                        MAX(started_at) FILTER (WHERE raw_count > 0) AS last_events_at,
                        count(*) FILTER (
                            WHERE started_at >= NOW() - make_interval(days => $1)
                        ) AS recent_runs
                    FROM source_runs
                    GROUP BY source_id
                ),
                latest AS (
                    SELECT DISTINCT ON (source_id) source_id, success
                    FROM source_runs
                    ORDER BY source_id, started_at DESC, id DESC
                )
                SELECT
                    p.source_id, p.first_run, p.last_events_at, p.recent_runs,
                    ph.last_changed AS page_last_changed
                FROM per_source p
                JOIN latest l USING (source_id)
                LEFT JOIN page_hashes ph USING (source_id)
                WHERE l.success
                  AND p.first_run <= NOW() - make_interval(days => $1)
                  AND (p.last_events_at IS NULL
                       OR p.last_events_at < NOW() - make_interval(days => $1))
                ORDER BY p.last_events_at NULLS FIRST, p.source_id
            """, days)
            return [dict(row) for row in rows]

    async def get_health_summary(self) -> list[dict]:
        """Get health summary per source: success rate, avg events, consecutive failures."""
        async with self._pool.acquire() as conn:
            rows = await conn.fetch("""
                WITH recent AS (
                    SELECT
                        source_id,
                        success,
                        raw_count,
                        new_count,
                        error_count,
                        errors,
                        started_at,
                        ROW_NUMBER() OVER (PARTITION BY source_id ORDER BY started_at DESC, id DESC) AS rn
                    FROM source_runs
                ),
                stats AS (
                    SELECT
                        source_id,
                        count(*) AS total_runs,
                        count(*) FILTER (WHERE success) AS success_count,
                        ROUND(100.0 * count(*) FILTER (WHERE success) / GREATEST(count(*), 1)) AS success_pct,
                        ROUND(AVG(raw_count)::numeric, 1) AS avg_raw,
                        ROUND(AVG(new_count)::numeric, 1) AS avg_new,
                        MAX(started_at) AS last_run
                    FROM recent
                    WHERE rn <= 10
                    GROUP BY source_id
                ),
                consec_fail AS (
                    SELECT
                        source_id,
                        count(*) AS consecutive_failures
                    FROM (
                        SELECT source_id, success, rn
                        FROM recent
                        WHERE rn <= 10
                    ) sub
                    WHERE NOT success
                      AND rn <= COALESCE(
                          (
                              SELECT MIN(r2.rn) - 1
                              FROM recent r2
                              WHERE r2.source_id = sub.source_id AND r2.success
                          ),
                          10
                      )
                    GROUP BY source_id
                ),
                last_errors AS (
                    SELECT source_id, errors
                    FROM recent
                    WHERE rn = 1 AND NOT success
                )
                SELECT
                    s.*,
                    COALESCE(cf.consecutive_failures, 0) AS consecutive_failures,
                    le.errors AS last_errors
                FROM stats s
                LEFT JOIN consec_fail cf USING (source_id)
                LEFT JOIN last_errors le USING (source_id)
                ORDER BY COALESCE(cf.consecutive_failures, 0) DESC, s.success_pct ASC
            """)
            return [dict(row) for row in rows]


# ---------------------------------------------------------------------------
# Schema SQL
# ---------------------------------------------------------------------------

SCHEMA_SQL = """
CREATE EXTENSION IF NOT EXISTS postgis;

CREATE TABLE IF NOT EXISTS events (
    id              BIGSERIAL PRIMARY KEY,
    dedup_key       VARCHAR(32) UNIQUE NOT NULL,

    -- Core event data
    title           TEXT NOT NULL,
    description     TEXT,
    starts_at       TIMESTAMPTZ NOT NULL,
    ends_at         TIMESTAMPTZ,
    is_all_day      BOOLEAN DEFAULT FALSE,

    -- Location
    location_name   TEXT,
    address         TEXT,
    city            TEXT NOT NULL,
    latitude        DOUBLE PRECISION,
    longitude       DOUBLE PRECISION,
    geom            GEOMETRY(Point, 4326),

    -- Details
    price_text      TEXT,
    price_cents     INTEGER,
    is_free         BOOLEAN DEFAULT FALSE,
    registration_url TEXT,
    categories      TEXT[] DEFAULT '{}',
    age_group       TEXT,
    organizer       TEXT,
    image_url       TEXT,

    -- Provenance
    source_id       TEXT NOT NULL,
    source_url      TEXT NOT NULL,
    source_event_id TEXT,

    -- Full-text search: text search configuration of the source's country
    fts_config      REGCONFIG NOT NULL,
    timezone        TEXT,

    -- Metadata
    created_at      TIMESTAMPTZ DEFAULT NOW(),
    updated_at      TIMESTAMPTZ DEFAULT NOW()
);

-- Indices for common query patterns
CREATE INDEX IF NOT EXISTS idx_events_starts_at ON events (starts_at);
CREATE INDEX IF NOT EXISTS idx_events_city ON events (LOWER(city));
CREATE INDEX IF NOT EXISTS idx_events_categories ON events USING GIN (categories);
CREATE INDEX IF NOT EXISTS idx_events_geom ON events USING GIST (geom);
CREATE INDEX IF NOT EXISTS idx_events_geom_geog ON events USING GIST ((geom::geography));
CREATE INDEX IF NOT EXISTS idx_events_source ON events (source_id);
DROP INDEX IF EXISTS idx_events_dedup;

-- Full-text search in each event's own language. A database from before
-- 2026-11-30 gets the column here; init_schema fills it and builds the index
-- (FTS_INDEX_SQL) after this script. The old Finnish-only index goes.
ALTER TABLE events ADD COLUMN IF NOT EXISTS fts_config REGCONFIG;
ALTER TABLE events ADD COLUMN IF NOT EXISTS timezone TEXT;
DROP INDEX IF EXISTS idx_events_fts;

-- Geocoding cache (persists across pipeline runs)
CREATE TABLE IF NOT EXISTS geocode_cache (
    address_key     TEXT PRIMARY KEY,
    latitude        DOUBLE PRECISION,
    longitude       DOUBLE PRECISION,
    created_at      TIMESTAMPTZ DEFAULT NOW()
);

-- Source run metrics (one row per source per run)
CREATE TABLE IF NOT EXISTS source_runs (
    id              BIGSERIAL PRIMARY KEY,
    source_id       TEXT NOT NULL,
    started_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    duration_secs   REAL,
    raw_count       INTEGER DEFAULT 0,
    normalized_count INTEGER DEFAULT 0,
    new_count       INTEGER DEFAULT 0,
    duplicate_count INTEGER DEFAULT 0,
    error_count     INTEGER DEFAULT 0,
    errors          TEXT[],
    success         BOOLEAN DEFAULT TRUE
);

CREATE INDEX IF NOT EXISTS idx_source_runs_source ON source_runs (source_id, started_at DESC);

-- Page content hashes for change detection (skip LLM if page unchanged)
CREATE TABLE IF NOT EXISTS page_hashes (
    source_id       TEXT PRIMARY KEY,
    content_hash    TEXT NOT NULL,
    last_changed    TIMESTAMPTZ DEFAULT NOW(),
    last_checked    TIMESTAMPTZ DEFAULT NOW()
);

-- Source inventory (tracks all configured sources and their metadata)
CREATE TABLE IF NOT EXISTS source_inventory (
    source_id       TEXT PRIMARY KEY,
    name            TEXT,
    url             TEXT,
    fetch_method    TEXT,
    extract_method  TEXT,
    default_city    TEXT,
    country         TEXT,
    enabled         BOOLEAN DEFAULT TRUE,
    tags            TEXT[],
    schedule        TEXT,
    created_at      TIMESTAMPTZ DEFAULT NOW(),
    updated_at      TIMESTAMPTZ DEFAULT NOW()
);

ALTER TABLE source_inventory ADD COLUMN IF NOT EXISTS country TEXT;

CREATE INDEX IF NOT EXISTS idx_source_inventory_tags ON source_inventory USING GIN (tags);

-- Self-healing log (tracks all heal attempts and outcomes)
CREATE TABLE IF NOT EXISTS heal_log (
    id              BIGSERIAL PRIMARY KEY,
    source_id       TEXT NOT NULL,
    action          TEXT NOT NULL,
    reason          TEXT,
    events_before   INTEGER,
    events_after    INTEGER,
    config_diff     TEXT,
    claude_output   TEXT,
    created_at      TIMESTAMPTZ DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_heal_log_source ON heal_log (source_id, created_at DESC);

-- Outreach tracking (one row per source we contact for API/iCal access)
CREATE TABLE IF NOT EXISTS outreach_log (
    id              BIGSERIAL PRIMARY KEY,
    source_id       TEXT NOT NULL,
    org_name        TEXT,
    org_url         TEXT,
    contact_email   TEXT,
    platform        TEXT,
    country_id      TEXT,
    subject         TEXT,
    body            TEXT,
    language        TEXT,
    status          TEXT NOT NULL DEFAULT 'researched',
    research_notes  TEXT,
    reply_summary   TEXT,
    api_url         TEXT,
    ical_url        TEXT,
    created_at      TIMESTAMPTZ DEFAULT NOW(),
    sent_at         TIMESTAMPTZ,
    replied_at      TIMESTAMPTZ
);

CREATE INDEX IF NOT EXISTS idx_outreach_source ON outreach_log (source_id);
CREATE INDEX IF NOT EXISTS idx_outreach_status ON outreach_log (status);
"""

# The text full-text search covers, stemmed with the event's own configuration.
# The index and the search query must use this very expression, or Postgres
# cannot use the index. to_tsvector(regconfig, text) is immutable, so it can be
# indexed; the one-argument form cannot.
FTS_DOCUMENT = "to_tsvector(fts_config, COALESCE(title, '') || ' ' || COALESCE(description, ''))"

FTS_INDEX_SQL = f"CREATE INDEX IF NOT EXISTS idx_events_fts_lang ON events USING GIN ({FTS_DOCUMENT});"


def fts_condition(query_param: int, config_params: list[int]) -> str:
    """WHERE condition matching the search text `$query_param` against each event
    in its own configuration. `config_params` are the parameters holding every
    configuration an event can have (country.all_fts_configs()): the text is
    stemmed once per configuration and compared only with that configuration's
    events, so each branch can use idx_events_fts_lang.
    """
    branches = [
        f"(fts_config = ${p}::regconfig AND {FTS_DOCUMENT} @@ plainto_tsquery(${p}::regconfig, ${query_param}))"
        for p in config_params
    ]
    return "(" + " OR ".join(branches) + ")"


# pgvector schema — optional, applied separately so it doesn't block init
PGVECTOR_SQL = """
CREATE EXTENSION IF NOT EXISTS vector;

ALTER TABLE events ADD COLUMN IF NOT EXISTS embedding vector(256);

-- ivfflat index requires rows to exist; use hnsw for empty tables
CREATE INDEX IF NOT EXISTS idx_events_embedding ON events USING hnsw (embedding vector_cosine_ops);
"""

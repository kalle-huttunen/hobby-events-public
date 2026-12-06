"""REST API for querying hobby events."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import FileResponse
from pydantic import BaseModel

from events.config import get_dsn  # Loads .env on import
from events.country import all_fts_configs
from events.db import EventDatabase, fts_condition

_db: EventDatabase | None = None
_db_lock: asyncio.Lock | None = None
_db_lock_loop: asyncio.AbstractEventLoop | None = None
_static_dir = Path(__file__).parent / "static"


def _get_db_lock() -> asyncio.Lock:
    global _db_lock, _db_lock_loop
    loop = asyncio.get_running_loop()
    if _db_lock is None or _db_lock_loop is not loop:
        _db_lock = asyncio.Lock()
        _db_lock_loop = loop
    return _db_lock


async def get_db() -> EventDatabase:
    global _db
    if _db is not None:
        return _db
    async with _get_db_lock():
        if _db is None:
            db = EventDatabase(dsn=get_dsn())
            await db.connect()
            _db = db
    return _db


@asynccontextmanager
async def _lifespan(_app: FastAPI):
    try:
        yield
    finally:
        global _db
        if _db is not None:
            await _db.close()
            _db = None


app = FastAPI(
    title="Hobby Events",
    description="Search hobby events across Finland and Estonia: sports, arts, music, dance, and more.",
    version="0.1.0",
    lifespan=_lifespan,
)


# ---------------------------------------------------------------------------
# Response models
# ---------------------------------------------------------------------------

class EventResponse(BaseModel):
    title: str
    description: str | None = None
    starts_at: datetime
    ends_at: datetime | None = None
    is_all_day: bool = False
    location_name: str | None = None
    address: str | None = None
    city: str
    latitude: float | None = None
    longitude: float | None = None
    price_text: str | None = None
    price_cents: int | None = None
    is_free: bool = False
    registration_url: str | None = None
    categories: list[str] = []
    organizer: str | None = None
    image_url: str | None = None
    source_id: str
    source_url: str
    distance_km: float | None = None


class SearchResult(BaseModel):
    count: int
    events: list[EventResponse]


class HealthResponse(BaseModel):
    status: str
    events_count: int
    sources_count: int


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------

@app.get("/", include_in_schema=False)
async def root():
    """Serve the event browser UI."""
    return FileResponse(_static_dir / "index.html")


@app.get("/api/v1/health", response_model=HealthResponse)
async def health():
    """Health check with basic stats."""
    db = await get_db()
    async with db._pool.acquire() as conn:
        events_count = await conn.fetchval("SELECT count(*) FROM events")
        sources_count = await conn.fetchval("SELECT count(DISTINCT source_id) FROM events")
    return HealthResponse(
        status="ok",
        events_count=events_count,
        sources_count=sources_count,
    )


@app.get("/api/v1/events", response_model=SearchResult)
async def search_events(
    city: str | None = Query(None, description="Filter by city name"),
    category: str | None = Query(None, description="Filter by category (e.g. sports, dance, martial_arts)"),
    q: str | None = Query(None, description="Full-text search in title and description"),
    from_date: str | None = Query(None, description="Start date filter (YYYY-MM-DD)"),
    to_date: str | None = Query(None, description="End date filter (YYYY-MM-DD, inclusive)"),
    free_only: bool = Query(False, description="Only show free events"),
    limit: int = Query(50, ge=1, le=200, description="Max results"),
    offset: int = Query(0, ge=0, description="Pagination offset"),
):
    """Search events with filters."""
    db = await get_db()

    conditions = ["starts_at >= $1"]
    params: list = [_parse_date(from_date) or datetime.now(UTC)]
    idx = 2

    if to_date:
        end_bound = _parse_date(to_date, end_of_day=True)
        conditions.append(f"starts_at < ${idx}")
        params.append(end_bound)
        idx += 1

    if city:
        conditions.append(f"LOWER(city) = LOWER(${idx})")
        params.append(city)
        idx += 1

    if category:
        conditions.append(f"${idx} = ANY(categories)")
        params.append(category)
        idx += 1

    if q:
        # One search covers every country: each event is matched with the search
        # text stemmed by its own country's configuration.
        configs = all_fts_configs()
        conditions.append(fts_condition(idx, list(range(idx + 1, idx + 1 + len(configs)))))
        params.extend([q, *configs])
        idx += 1 + len(configs)

    if free_only:
        conditions.append("is_free = TRUE")

    where = " AND ".join(conditions)
    query = f"""
        SELECT *, NULL::float AS distance_km
        FROM events
        WHERE {where}
        ORDER BY starts_at ASC
        LIMIT ${idx} OFFSET ${idx + 1}
    """
    params.extend([limit, offset])

    async with db._pool.acquire() as conn:
        rows = await conn.fetch(query, *params)
        count_row = await conn.fetchval(
            f"SELECT count(*) FROM events WHERE {where}",
            *params[:-2],
        )

    return SearchResult(
        count=count_row,
        events=[_row_to_event(row) for row in rows],
    )


@app.get("/api/v1/events/nearby", response_model=SearchResult)
async def search_nearby(
    lat: float = Query(..., ge=-90.0, le=90.0, description="Latitude"),
    lng: float = Query(..., ge=-180.0, le=180.0, description="Longitude"),
    radius_km: float = Query(25.0, ge=0.1, le=200, description="Search radius in km"),
    category: str | None = Query(None, description="Filter by category"),
    from_date: str | None = Query(None, description="Start date filter (YYYY-MM-DD)"),
    limit: int = Query(50, ge=1, le=200, description="Max results"),
):
    """Search events near a geographic point."""
    db = await get_db()
    start = _parse_date(from_date) or datetime.now(UTC)
    results = await db.search_nearby(
        lat=lat, lng=lng, radius_km=radius_km,
        limit=limit, category=category, from_date=start,
    )
    return SearchResult(
        count=len(results),
        events=[_row_to_event(r) for r in results],
    )


@app.get("/api/v1/events/cities", response_model=list[dict])
async def list_cities():
    """List all cities with event counts."""
    db = await get_db()
    async with db._pool.acquire() as conn:
        rows = await conn.fetch("""
            SELECT city, count(*) AS event_count
            FROM events
            WHERE starts_at >= NOW()
            GROUP BY city
            ORDER BY event_count DESC
        """)
    return [dict(row) for row in rows]


@app.get("/api/v1/events/categories", response_model=list[dict])
async def list_categories():
    """List all categories with event counts."""
    db = await get_db()
    async with db._pool.acquire() as conn:
        rows = await conn.fetch("""
            SELECT unnest(categories) AS category, count(*) AS event_count
            FROM events
            WHERE starts_at >= NOW()
            GROUP BY category
            ORDER BY event_count DESC
        """)
    return [dict(row) for row in rows]


@app.get("/api/v1/sources", response_model=list[dict])
async def list_sources(
    limit: int = Query(100, ge=1, le=500, description="Max sources"),
    offset: int = Query(0, ge=0, description="Pagination offset"),
    enabled_only: bool = Query(True, description="Only include enabled sources"),
):
    """List event sources with stats and inventory data."""
    db = await get_db()
    where = "WHERE COALESCE(si.enabled, TRUE) = TRUE" if enabled_only else ""
    async with db._pool.acquire() as conn:
        rows = await conn.fetch(
            f"""
            SELECT
                COALESCE(si.source_id, e.source_id) AS source_id,
                si.name,
                si.fetch_method,
                si.extract_method,
                si.default_city,
                si.enabled,
                si.tags,
                count(e.id) AS total_events,
                count(e.id) FILTER (WHERE e.starts_at >= NOW()) AS upcoming_events,
                min(e.starts_at) AS earliest,
                max(e.starts_at) AS latest
            FROM source_inventory si
            FULL OUTER JOIN events e ON si.source_id = e.source_id
            {where}
            GROUP BY si.source_id, e.source_id, si.name, si.fetch_method,
                     si.extract_method, si.default_city, si.enabled, si.tags
            ORDER BY count(e.id) DESC, COALESCE(si.source_id, e.source_id) ASC
            LIMIT $1 OFFSET $2
            """,
            limit,
            offset,
        )
    return [dict(row) for row in rows]


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _parse_date(date_str: str | None, *, end_of_day: bool = False) -> datetime | None:
    if not date_str:
        return None
    raw = date_str.strip()
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError as err:
        raise HTTPException(400, f"Invalid date format: {date_str}. Use YYYY-MM-DD.") from err
    is_date_only = "t" not in raw.lower() and " " not in raw
    if dt.tzinfo is None:
        from events.country import country_timezone

        local_tz = country_timezone(None)
        if end_of_day and is_date_only:
            dt = dt + timedelta(days=1)
        dt = dt.replace(tzinfo=local_tz).astimezone(UTC)
    else:
        if end_of_day and is_date_only:
            dt = dt + timedelta(days=1)
        dt = dt.astimezone(UTC)
    return dt


def _row_to_event(row: dict) -> EventResponse:
    return EventResponse(
        title=row["title"],
        description=row.get("description"),
        starts_at=row["starts_at"],
        ends_at=row.get("ends_at"),
        is_all_day=bool(row.get("is_all_day")),
        location_name=row.get("location_name"),
        address=row.get("address"),
        city=row["city"],
        latitude=row.get("latitude"),
        longitude=row.get("longitude"),
        price_text=row.get("price_text"),
        price_cents=row.get("price_cents"),
        is_free=bool(row.get("is_free")),
        registration_url=row.get("registration_url"),
        categories=list(row.get("categories") or []),
        organizer=row.get("organizer"),
        image_url=row.get("image_url"),
        source_id=row["source_id"],
        source_url=row["source_url"],
        distance_km=row.get("distance_km"),
    )

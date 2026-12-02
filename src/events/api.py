"""REST API for querying hobby events."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from fastapi import FastAPI, Query, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel

from events.config import get_dsn  # Loads .env on import
from events.country import all_fts_configs
from events.db import EventDatabase, fts_condition

app = FastAPI(
    title="Hobby Events Finland",
    description="Search hobby events across Finland — sports, arts, music, dance, and more.",
    version="0.1.0",
)

_db: EventDatabase | None = None
_static_dir = Path(__file__).parent / "static"


async def get_db() -> EventDatabase:
    global _db
    if _db is None:
        _db = EventDatabase(dsn=get_dsn())
        await _db.connect()
    return _db


@app.on_event("shutdown")
async def shutdown():
    if _db:
        await _db.close()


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
    city: Optional[str] = Query(None, description="Filter by city name"),
    category: Optional[str] = Query(None, description="Filter by category (e.g. sports, dance, martial_arts)"),
    q: Optional[str] = Query(None, description="Full-text search in title and description"),
    from_date: Optional[str] = Query(None, description="Start date filter (YYYY-MM-DD)"),
    to_date: Optional[str] = Query(None, description="End date filter (YYYY-MM-DD)"),
    free_only: bool = Query(False, description="Only show free events"),
    limit: int = Query(50, ge=1, le=200, description="Max results"),
    offset: int = Query(0, ge=0, description="Pagination offset"),
):
    """Search events with filters."""
    db = await get_db()

    conditions = ["starts_at >= $1"]
    params: list = [_parse_date(from_date) or datetime.now(timezone.utc)]
    idx = 2

    if to_date:
        conditions.append(f"starts_at <= ${idx}")
        params.append(_parse_date(to_date))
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
    lat: float = Query(..., description="Latitude"),
    lng: float = Query(..., description="Longitude"),
    radius_km: float = Query(25.0, ge=0.1, le=200, description="Search radius in km"),
    category: Optional[str] = Query(None, description="Filter by category"),
    from_date: Optional[str] = Query(None, description="Start date filter (YYYY-MM-DD)"),
    limit: int = Query(50, ge=1, le=200, description="Max results"),
):
    """Search events near a geographic point."""
    db = await get_db()
    start = _parse_date(from_date) or datetime.now(timezone.utc)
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
async def list_sources():
    """List all event sources with stats and inventory data."""
    db = await get_db()
    async with db._pool.acquire() as conn:
        rows = await conn.fetch("""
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
            GROUP BY si.source_id, e.source_id, si.name, si.fetch_method,
                     si.extract_method, si.default_city, si.enabled, si.tags
            ORDER BY count(e.id) DESC
        """)
    return [dict(row) for row in rows]


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _parse_date(date_str: str | None) -> datetime | None:
    if not date_str:
        return None
    try:
        return datetime.fromisoformat(date_str).replace(tzinfo=timezone.utc)
    except ValueError:
        raise HTTPException(400, f"Invalid date format: {date_str}. Use YYYY-MM-DD.")


def _row_to_event(row: dict) -> EventResponse:
    return EventResponse(
        title=row["title"],
        description=row.get("description"),
        starts_at=row["starts_at"],
        ends_at=row.get("ends_at"),
        is_all_day=row.get("is_all_day", False),
        location_name=row.get("location_name"),
        address=row.get("address"),
        city=row["city"],
        latitude=row.get("latitude"),
        longitude=row.get("longitude"),
        price_text=row.get("price_text"),
        price_cents=row.get("price_cents"),
        is_free=row.get("is_free", False),
        registration_url=row.get("registration_url"),
        categories=row.get("categories", []),
        organizer=row.get("organizer"),
        image_url=row.get("image_url"),
        source_id=row["source_id"],
        source_url=row["source_url"],
        distance_km=row.get("distance_km"),
    )

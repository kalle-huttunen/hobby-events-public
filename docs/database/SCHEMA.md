# Database Schema

> **Module:** Storage
> **Cross-cutting:** [Models](../../src/events/models.py) | [db.py](../../src/events/db.py)

## PostgreSQL + PostGIS

### events table

| Column | Type | Notes |
|--------|------|-------|
| `id` | BIGSERIAL PK | Auto-increment |
| `dedup_key` | VARCHAR(32) UNIQUE | SHA-256 hash of `title+date+time+city`, or `title+date+city` for an all-day event (`dedup_key_for`; rows stored before 2026-12-02 have the second form until `events recompute-dedup-keys` has run) |
| `title` | TEXT NOT NULL | Event name |
| `description` | TEXT | Truncated to 2000 chars |
| `starts_at` | TIMESTAMPTZ NOT NULL | Start datetime |
| `ends_at` | TIMESTAMPTZ | End datetime (nullable for open-ended) |
| `is_all_day` | BOOLEAN | True if no specific time |
| `location_name` | TEXT | Venue name |
| `address` | TEXT | Street address |
| `city` | TEXT NOT NULL | Normalized Finnish city name |
| `latitude` | DOUBLE PRECISION | WGS84 latitude |
| `longitude` | DOUBLE PRECISION | WGS84 longitude |
| `geom` | GEOMETRY(Point, 4326) | PostGIS point (auto-computed from lat/lng) |
| `price_text` | TEXT | Display price ("25€", "Maksuton") |
| `price_cents` | INTEGER | Lowest price in cents (for filtering) |
| `is_free` | BOOLEAN | Quick filter for free events |
| `registration_url` | TEXT | Sign-up link |
| `categories` | TEXT[] | Array of category strings |
| `age_group` | TEXT | "adults", "kids", "all" |
| `organizer` | TEXT | Organization name |
| `image_url` | TEXT | Event image |
| `source_id` | TEXT NOT NULL | Adapter config ID |
| `source_url` | TEXT NOT NULL | Direct link on source site |
| `source_event_id` | TEXT | Original ID from source |
| `fts_config` | REGCONFIG NOT NULL | Text search configuration of the source's country (`fts_config` in `config/countries/<country>.yaml`): `finnish` for Finland, `simple` for Estonia and for a country without a config |
| `created_at` | TIMESTAMPTZ | First seen |
| `updated_at` | TIMESTAMPTZ | Last refreshed |

### Indexes

| Index | Type | Purpose |
|-------|------|---------|
| `idx_events_dedup` | B-tree on `dedup_key` | Upsert conflict resolution |
| `idx_events_starts_at` | B-tree on `starts_at` | Temporal queries |
| `idx_events_city` | B-tree on `LOWER(city)` | City filtering |
| `idx_events_categories` | GIN on `categories` | Category filtering |
| `idx_events_geom` | GIST on `geom` | Spatial queries (PostGIS) |
| `idx_events_source` | B-tree on `source_id` | Per-source management |
| `idx_events_fts_lang` | GIN on `to_tsvector(fts_config, title ' ' description)` | Full-text search in each event's own language |

### Key Queries

**Nearby events:** `ST_DWithin(geom, point, radius)` — uses the GIST spatial index.

**City events:** `WHERE LOWER(city) = LOWER($1) AND starts_at >= $2`

**Category filter:** `WHERE $1 = ANY(categories)`

**Full-text search:** see below.

### Full-text search

Each event is stored with the text search configuration of its source's country (`fts_config`), and `idx_events_fts_lang` indexes `to_tsvector(fts_config, COALESCE(title, '') || ' ' || COALESCE(description, ''))` (`FTS_DOCUMENT` in `db.py`). A query must repeat that expression exactly, or Postgres cannot use the index.

One search covers every country. `GET /api/v1/events?q=...` stems the search text once per configuration that events can have (each country config's `fts_config`, plus `simple`) and matches each event only against the text stemmed with its own configuration:

```sql
WHERE (fts_config = 'finnish' AND to_tsvector(fts_config, ...) @@ plainto_tsquery('finnish', $q))
   OR (fts_config = 'simple'  AND to_tsvector(fts_config, ...) @@ plainto_tsquery('simple', $q))
```

Each branch is a bitmap scan of the same index (`fts_condition()` in `db.py`). So a Finnish inflected form ("kesäleirille") finds Finnish events through the Finnish stemmer, and an Estonian word finds Estonian events even when the Finnish configuration would drop it as a stop word ("tai"). A request carries no language: the configuration comes from the event, never from the request.

PostgreSQL 16 has no Estonian configuration, so Estonia uses `simple`: words match as written, without stemming or stop words. A new country picks its configuration from `select cfgname from pg_ts_config`; without an `fts_config` key it gets `simple`. The value must be one of the 29 configurations every PostgreSQL 16 database has (`PG16_TEXT_SEARCH_CONFIGS` in `country.py`): an unknown name would fail every `q=` search and every insert for that country, so loading the country config refuses it and `events validate` reports the file. A country file that cannot be loaded is left out of the search with one `country_config_error` log line, so search keeps working for the other countries; that country's own sources then fail at normalization. A source without `location.country` counts as the default country (Finland), as in normalization.

On a conflict the row keeps its `fts_config`, like `source_id`: it stays with the first source that stored the event.

### Schema changes on an existing database

`events init-db` creates a fresh database and also brings an existing one up to date; every statement is idempotent. For full-text search it adds `fts_config`, fills it on rows stored before the column existed from each row's `source_id` (the source's country in `config/sources/`; a source that no longer has a config gets the default country's), makes the column NOT NULL, drops the old Finnish-only `idx_events_fts` and builds `idx_events_fts_lang`. It stops with an error when it finds no source configs. See `docs/DEPLOYMENT.md` for the order against a code deploy.

### Upsert Strategy

`ON CONFLICT (dedup_key) DO UPDATE` — updates title, description, times, location, price, and image. Does NOT update `source_id` or `created_at` (preserves provenance of first discovery).

`upsert_batch` stores one source's new events in one transaction. When one store fails, the whole batch is rolled back, so a failed source run leaves none of its events in the table and the pipeline forgets them in the in-memory dedup as well (a later source of the same run can store them).

The tests in `tests/test_db.py` that need a real database run only when `EVENTS_TEST_DATABASE_URL` names one (PostgreSQL 16 + PostGIS). Use a throwaway database: they drop and recreate the `events` table.

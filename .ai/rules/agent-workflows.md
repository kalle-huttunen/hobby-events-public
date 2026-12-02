# Agent Workflows

Step-by-step procedures for common tasks. Each workflow ends with a Definition of Done checklist.

---

## Adding a New Source

**Pre-read:** `docs/sources/ADDING_SOURCES.md`, `docs/sources/CONFIG_REFERENCE.md`

### Steps

1. **Investigate the source site.**
   - Open in browser DevTools. Check the Network tab for XHR/Fetch calls to JSON APIs.
   - Look for `.ics` or `webcal://` links (iCal feeds).
   - Disable JavaScript and reload — if events disappear, you need Playwright.
   - Identify the narrowest CSS selector that contains events (reduces LLM cost).

2. **Choose fetch + extract methods.**

   | Source structure | Fetch | Extract | Cost |
   |-----------------|-------|---------|------|
   | REST API (JSON) | `api` | `json_map` | Free |
   | iCal feed (.ics) | `ical` | `ical` | Free |
   | Static HTML | `http` | `llm` | ~$0.001/page |
   | JS-rendered SPA | `playwright` | `llm` | ~$0.001/page |

   **Safety Rule 2:** Never use LLM for structured data. If an API or iCal feed exists, use the deterministic extractor.

3. **Create the YAML config.**
   - Place in `config/sources/<source-id>.yaml`.
   - Use `events generate-config <url>` as a starting point if helpful.
   - For API sources: fill in `api.base_url`, `api.endpoint`, `api.response_path`, `api.field_map`.
   - For LLM sources: set `extract.hint` to guide extraction, `extract.css_selector` to scope HTML.
   - Set `location.default_city` if the source covers a single city.
   - Set `location.country` for non-Finnish sources to the country config id (e.g., `estonia`, the file name in `config/countries/` without `.yaml`). Omitted, the source counts as `finland`.
   - Choose an appropriate `schedule` (see `docs/sources/CONFIG_REFERENCE.md` § Scheduling).

4. **Validate the config.**
   ```bash
   events validate
   ```

5. **Dry-run the source.**
   ```bash
   events run --source <source-id> --dry-run --json
   ```
   Check:
   - `raw_count > 0` — fetcher is working.
   - `normalized_count > 0` — extractor and normalizer are working.
   - Events have reasonable titles, dates, and cities.
   - No unexpected errors.

6. **If dry-run fails, iterate.**
   - No events extracted: adjust `extract.hint` or `extract.css_selector`.
   - Wrong dates: check if date formats match the source's country locale (see `docs/pipeline/FINNISH_LOCALE.md` and the relevant country config).
   - Missing city: set `location.default_city`.
   - Timeout (Playwright): add `fetch.wait_selector`.

7. **Update CLAUDE.md.**
   - Add the source to the "Source Configs" table.

### Definition of Done
- [ ] Config validates (`events validate` passes)
- [ ] Dry-run produces events with correct titles, dates, and cities
- [ ] Fetch + extract methods match source structure (Safety Rule 2)
- [ ] `location.default_city` set if source covers a single city
- [ ] `location.country` set to the country config id if source is outside Finland (e.g., `estonia`)
- [ ] CLAUDE.md "Source Configs" table updated

---

## Running Discovery

**Pre-read:** `docs/discovery/DISCOVERY_PIPELINE.md`

### Full Pipeline (Seed to Config)

Discovery is country-aware. Each country has registered seed functions in the `COUNTRY_SEEDS` registry (e.g., Lipas API for Finland, municipality scanners for Estonia). Use `--country` to target a specific country.

```bash
# 1. Collect seed URLs (uses COUNTRY_SEEDS registry for the target country)
events discover seeds --country finland   # Finland (default)
events discover seeds --country estonia   # Estonia

# 2. Classify which seeds have event pages
events discover classify --concurrency 5

# 3. Auto-generate configs and dry-run test
events discover onboard

# 4. Review needs-tuning configs manually
events discover status
```

Or run everything at once:

```bash
events discover run --country finland --concurrency 5
```

### Steps for Manual Review

1. Run `events discover status` to see the candidate pool.
2. For `needs_tuning` candidates:
   - Read the generated YAML in `config/sources/`.
   - Check `extract.hint`, `extract.css_selector`, `location.default_city`.
   - Run `events run --source <id> --dry-run` to test.
   - Fix the config and re-test until events look correct.
3. Enable the source: set `enabled: true` in the YAML.

### Adding URLs Manually

```bash
# From a text file (one URL per line)
events discover add-urls urls.txt --source manual

# Then classify and onboard
events discover classify
events discover onboard
```

### Cost Awareness

- **Seed collection:** Free (Lipas API, HTTP scraping).
- **Classification:** ~$0.0001/site (Haiku).
- **Onboarding dry-run:** ~$0.001/site (Sonnet, for LLM sources only).
- 1000 seeds: ~$0.10 classify + ~$1.00 onboard.

### Definition of Done
- [ ] `events discover status` shows expected counts
- [ ] Auto-enabled sources produce events on dry-run
- [ ] Needs-tuning sources reviewed and either fixed or skipped
- [ ] No sources left in `new` status (all classified)

---

## Adding a Fetcher Type

**Pre-read:** `src/events/fetchers/base.py` (the `Fetcher` protocol and `FetchResult` dataclass)

### Steps

1. **Define when this fetcher is needed.** If an existing fetcher can handle the use case with configuration, prefer that over new code. New fetchers are for fundamentally different transport mechanisms.

2. **Add the enum value** to `FetchMethod` in `src/events/models.py`.

3. **Create the fetcher module** at `src/events/fetchers/<name>.py`.
   - Import and return `FetchResult` from `events.fetchers.base`.
   - Implement the `async def fetch(self, config: SourceConfig) -> FetchResult` method.
   - Handle errors gracefully — return `FetchResult(error=str(e))`, never raise.
   - Respect rate limiting (Safety Rule 4): minimum 1s between requests to the same domain.
   - Use `structlog.get_logger()` for logging.

4. **Register the fetcher** in `src/events/adapter.py`:
   - Add to the `_fetchers` dict in `AdapterRegistry.__init__`.

5. **Export from `__init__`** in `src/events/fetchers/__init__.py`.

6. **Write tests** in `tests/test_fetchers.py` (or the appropriate test file).

7. **Update docs:**
   - `docs/sources/CONFIG_REFERENCE.md` — add the method to the fetch methods table.
   - `CLAUDE.md` — update the architecture diagram if the fetcher represents a new source pattern.

### Definition of Done
- [ ] Enum value added to `FetchMethod`
- [ ] Fetcher class implements the `Fetcher` protocol
- [ ] Returns `FetchResult` (never raises on fetch failure)
- [ ] Registered in `AdapterRegistry._fetchers`
- [ ] Exported from `fetchers/__init__.py`
- [ ] Rate limiting respected (min 1s between same-domain requests)
- [ ] Tests pass
- [ ] `docs/sources/CONFIG_REFERENCE.md` updated

---

## Adding an Extractor Type

**Pre-read:** `src/events/extractors/llm.py`, `src/events/extractors/ical.py`, `src/events/extractors/json_map.py`

### Steps

1. **Define when this extractor is needed.** Extractors exist for distinct content formats. If the content is structured (API, feed), write a deterministic extractor. LLM is the fallback for unstructured content.

2. **Add the enum value** to `ExtractMethod` in `src/events/models.py`.

3. **Create the extractor module** at `src/events/extractors/<name>.py`.
   - Implement `async def extract(self, fetch_result: FetchResult, config: SourceConfig) -> list[RawEvent]`.
   - Return `list[RawEvent]` — all fields are optional except `title`.
   - Handle parse errors per-event (skip bad events, don't fail the batch).
   - Use `structlog.get_logger()` for logging.

4. **Register the extractor** in `src/events/adapter.py`:
   - Add to the `_extractors` dict in `AdapterRegistry.__init__`.

5. **Export from `__init__`** in `src/events/extractors/__init__.py`.

6. **Write tests.** Test with representative sample data from the content format.

7. **Update docs:**
   - `docs/sources/CONFIG_REFERENCE.md` — add the method to the extract methods table.
   - `docs/extractors/` — create a doc if the extractor has non-obvious behavior.

### Definition of Done
- [ ] Enum value added to `ExtractMethod`
- [ ] Extractor returns `list[RawEvent]`
- [ ] Handles per-event parse errors without failing the batch
- [ ] Registered in `AdapterRegistry._extractors`
- [ ] Exported from `extractors/__init__.py`
- [ ] Tests pass with representative sample data
- [ ] `docs/sources/CONFIG_REFERENCE.md` updated

---

## Changing NormalizedEvent

**Pre-read:** `src/events/models.py`, `docs/database/SCHEMA.md`

**This is a high-impact change.** `NormalizedEvent` is the canonical schema — every extractor, the normalizer, the deduplicator, the geocoder, the database, and future consumers all depend on it.

### Steps

1. **Justify the change.** Adding a field is safer than renaming or removing one. Ask: does every source need this field, or should it be source-specific metadata?

2. **Update `NormalizedEvent`** in `src/events/models.py`.
   - New fields should be `Optional` with a default unless every event must have them.
   - If the field affects dedup, update `dedup_key` (carefully — this changes all existing keys).

3. **Update normalization** in `src/events/pipeline/normalize.py`.
   - Map the corresponding `RawEvent` field (add to `RawEvent` if needed).

4. **Update the database schema** in `src/events/db.py`.
   - Add the column to `SCHEMA_SQL`.
   - Add to the `INSERT` and `ON CONFLICT DO UPDATE` statements in `upsert_event`.
   - Add indexes if the field will be queried.

5. **Update extractors** that should populate the new field.
   - For `json_map`: update the default field map in `src/events/extractors/json_map.py`.
   - For `llm`: update the system prompt in `src/events/extractors/llm.py`.
   - For `ical`: update field extraction in `src/events/extractors/ical.py`.

6. **Run existing tests** to catch regressions: `pytest tests/`.

7. **Update docs:**
   - `docs/database/SCHEMA.md` — document the new column.
   - `docs/sources/CONFIG_REFERENCE.md` — if it adds a new `RawEvent` field.

### Agent Must Ask Human

- Changing `dedup_key` computation invalidates all existing keys. **Ask before proceeding.**
- Removing a field breaks consumers. **Ask before proceeding.**

### Definition of Done
- [ ] `NormalizedEvent` updated in `models.py`
- [ ] `RawEvent` updated if a new source field is needed
- [ ] `normalize_event()` maps the field correctly
- [ ] Database schema SQL updated (column + indexes)
- [ ] `upsert_event()` includes the field in INSERT and UPDATE
- [ ] Relevant extractors populate the field
- [ ] All existing tests pass
- [ ] `docs/database/SCHEMA.md` updated

---

## Database Schema Changes

**Pre-read:** `src/events/db.py`, `docs/database/SCHEMA.md`

### Steps

1. **Determine the change type.**
   - **Additive** (new column, new index): safe, backwards-compatible.
   - **Destructive** (drop column, rename, change type): requires migration plan. **Ask human first.**

2. **Update `SCHEMA_SQL`** in `src/events/db.py`.
   - Use `IF NOT EXISTS` for new tables/indexes.
   - New columns on existing tables need `ALTER TABLE` (the `CREATE TABLE IF NOT EXISTS` won't add columns to an existing table).

3. **Update `upsert_event()`** if the change involves event data columns.
   - Match parameter order to the `$N` placeholders.
   - Update the `ON CONFLICT DO UPDATE` set clause.

4. **Update `NormalizedEvent`** if the schema change reflects a model change (see "Changing NormalizedEvent" above).

5. **Test locally.**
   ```bash
   docker compose up -d
   events init-db
   events run --source helsinki-linkedevents --dry-run
   ```

6. **Update docs:** `docs/database/SCHEMA.md`.

### Agent Must Ask Human

- Dropping columns or tables. **Always ask.**
- Changing column types (may lose data). **Always ask.**
- Adding NOT NULL columns without defaults to a populated table. **Always ask.**

### Definition of Done
- [ ] `SCHEMA_SQL` updated with `IF NOT EXISTS` guards
- [ ] `upsert_event()` matches the new schema
- [ ] `events init-db` runs without errors on a fresh database
- [ ] `events init-db` runs without errors on an existing database (idempotent)
- [ ] `docs/database/SCHEMA.md` updated

---

## Reviewing Self-Healing Results

**Pre-read:** `docs/healing/SELF_HEALING.md`

### Steps

1. **Check the heal log.**
   ```bash
   events heal --dry-run --report
   ```

2. **Review flagged sources.** Sources with `flag_human` action need manual investigation. Check the `reason` and `claude_output` in the `heal_log` table.

3. **Verify healed sources work.**
   ```bash
   events run --source <healed-source-id> --dry-run
   ```

4. **Check backups.** If a healed source produces wrong events, restore from `<source-id>.yaml.bak` in the config directory.

5. **Force-heal a specific source.**
   ```bash
   events heal --source <source-id> --dry-run   # Preview
   events heal --source <source-id>              # Apply
   ```

### Definition of Done
- [ ] Flagged sources reviewed
- [ ] Healed sources verified via dry-run
- [ ] No regressions in event quality

---

## Agent Must Ask Human

Some changes have consequences that are hard to reverse or that affect data integrity. Before making these changes, **stop and ask the human for confirmation**, even if the task description seems to authorize them.

### Always Ask

| Change | Why |
|--------|-----|
| Modify `dedup_key` computation | Invalidates all existing dedup keys; causes re-insertion of every event |
| Change dedup fuzzy threshold | Too low = false merges (data loss); too high = flood of duplicates |
| Drop or rename database columns | Irreversible data loss on populated tables |
| Change LLM system prompt in `llm.py` | Affects extraction for ALL LLM-sourced events; needs testing across 3+ sources |
| Delete or disable a source config | Source owner may expect continued coverage |
| Change `NormalizedEvent` required fields | Breaks all extractors and normalizers that don't provide the field |
| Modify `SCHEMA_SQL` destructively | Data loss risk on populated databases |
| Push to remote / deploy | Affects production pipeline |

### How to Ask

State:
1. What you want to change and why.
2. What the blast radius is (which sources, how many events, which consumers).
3. Your recommended approach.

Then wait for confirmation before proceeding.

---

## Definition of Done (Global Checklist)

Every completed task must satisfy these checks:

- [ ] **Config validates.** `events validate` passes with no errors.
- [ ] **Tests pass.** `pytest tests/` has no failures.
- [ ] **Safety rules respected.** Review against CLAUDE.md § Safety Rules (all 10).
- [ ] **No hardcoded values.** URLs in YAML, keys in env vars, thresholds configurable.
- [ ] **Docs updated.** Any changed behavior is reflected in the relevant doc files.
- [ ] **CLAUDE.md current.** Source tables, architecture diagrams, and documentation index reflect reality.
- [ ] **Dry-run succeeds.** For source changes: `events run --source <id> --dry-run` produces correct events.
- [ ] **No regressions.** Other sources still work (spot-check at least one unrelated source).

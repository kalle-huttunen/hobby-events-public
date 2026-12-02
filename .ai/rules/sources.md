# Source Rules

Domain-specific rules for adding and maintaining event sources. Read alongside `docs/sources/ADDING_SOURCES.md` and `docs/sources/CONFIG_REFERENCE.md`.

---

## Source Investigation Order

Always check in this order. Stop at the first match:

1. **JSON API** — Check DevTools Network tab for XHR/Fetch requests returning JSON. Some cities expose standard APIs (e.g., LinkedEvents in Finland). Check the country config for known API endpoints.
2. **iCal feed** — Look for `.ics` links, `webcal://` URLs, or `<link rel="alternate" type="text/calendar">` tags. Common on federation sites and booking platforms.
3. **Static HTML** — If the page renders events without JavaScript, use `http` + `llm`.
4. **JS-rendered SPA** — If disabling JavaScript makes events disappear, use `playwright` + `llm`.

**Safety Rule 2 applies:** Never use LLM on structured data. An API or iCal feed is always preferred.

---

## Fetch + Extract Pairing Rules

| Fetch method | Allowed extractors | Notes |
|--------------|-------------------|-------|
| `api` | `json_map` only | API responses are structured; LLM is waste |
| `ical` | `ical` only | iCal is a standard; deterministic parsing is correct |
| `http` | `llm` | Static HTML needs LLM to find events |
| `playwright` | `llm` | JS-rendered HTML needs LLM to find events |

Exceptions require justification and human approval.

---

## Config Naming Conventions

- **File name:** `<source-id>.yaml` — lowercase, hyphens, no underscores.
- **Source ID:** Derived from domain. Drop `www.`. Replace dots with hyphens. Add a suffix if multiple configs per domain.
  - `helsinki-linkedevents` (API)
  - `gladiator-factory` (blog page)
  - `gladiator-factory-calendar` (calendar page, same domain)
- **Name field:** Human-readable, used in logs and UI.

---

## Source Types and Scheduling

| Source type | Schedule | Rationale |
|-------------|----------|-----------|
| High-volume API (LinkedEvents) | `0 */4 * * *` (every 4h) | Thousands of events, changes frequently |
| City portal | `0 8 * * *` (daily) | Moderate volume, daily refresh sufficient |
| Federation calendar (iCal) | `0 6 * * *` (daily) | Competition dates change infrequently |
| Club website (HTML/Playwright) | `0 8 * * 1` (weekly Mon) | Low volume, rarely updated |
| One-off event page | `0 8 1,15 * *` (twice/month) | Minimal updates |

---

## Location Defaults

Every source config must ensure events have a city. In order of preference:

1. **Extracted from the event data** — best. The extractor finds the city in the source content.
2. **`location.default_city`** — set this when a source covers a single city (e.g., a gym in Kuopio).
3. **Fallback unknown city** — the normalizer uses a placeholder if no city is found. These events are valid but harder to search. Aim to avoid this.

For single-location sources (gyms, clubs), also set `default_lat` and `default_lng` and consider `geocode: false` to skip Nominatim lookups.

### Country field

Set `location.country` to the id of a country config, the file name in `config/countries/` without `.yaml` (e.g., `finland`, `estonia`). Omitted, the source counts as `finland`. An ISO code such as `EE` names no config: the source then falls back to default dates, keywords and geocoding and to `simple` search. The country drives:
- **Geocoding** — Nominatim queries are scoped to the country for accuracy.
- **Normalization** — Date formats, city name variants, and category keywords are loaded from `config/countries/<country>.yaml`.
- **LLM extraction** — The locale context passed to Claude reflects the source's country.
- **Full-text search**: events are indexed and searched with the country config's `fts_config`.

---

## LLM Extraction Hints

The `extract.hint` field supplements the LLM system prompt. Good hints are:

- **Filtering:** "Only extract camps, seminars, and competitions. Ignore news articles and blog posts."
- **Context:** "This is a martial arts gym. Events are training camps and belt tests."
- **Recurring events:** "Treat weekly class schedules as recurring events. Include the day of week in the title."
- **Disambiguation:** "The page mixes adult and kids events. Extract both but set age_group accordingly."

Bad hints (already handled by the system prompt):

- "Return JSON" — the prompt already requires this.
- "Include the title" — the prompt already specifies the schema.

---

## CSS Selector Scoping

Setting `extract.css_selector` reduces the HTML sent to the LLM, cutting cost by 50-80%. Good selectors target the event listing container:

```yaml
extract:
  css_selector: "main .events-list"        # Common pattern
  css_selector: "#content .event-card"     # ID-based
  css_selector: "article, .post-content"   # Multiple selectors (comma-separated)
```

Test the selector in browser DevTools: `document.querySelectorAll("<selector>")` should return the event elements.

---

## Pagination

| Method | Config | When to use |
|--------|--------|-------------|
| `next_link` | `fetch.pagination: next_link` | Page has a "Next" link (`<a rel="next">` or similar) |
| `page_param` | `fetch.pagination: page_param` | URL uses `?page=N` pattern |
| `cursor` | `fetch.pagination: cursor` | API returns a cursor/next URL in the response (LinkedEvents) |
| `scroll` | `fetch.pagination: scroll` | Playwright infinite scroll pages |

Set `fetch.max_pages` to limit how far pagination goes. Default is 10. For APIs with thousands of results, raise to 50-100.

An `ical` source needs no `pagination`: a The Events Calendar feed that lists its full 30 events is fetched again from the date of its last event, up to `max_pages` feeds (see `docs/sources/CONFIG_REFERENCE.md`).

---

## LinkedEvents Sources

Some cities use the [LinkedEvents](https://dev.hel.fi/apis/linkedevents) API standard (common in Finland). To add a new LinkedEvents city:

1. Clone an existing LinkedEvents config (e.g., `config/sources/helsinki-linkedevents.yaml`).
2. Change `id`, `name`, `api.base_url` to the city's API root.
3. Adjust `api.params` for city-specific keyword filters if needed.
4. The `api.field_map` is standard across all LinkedEvents instances — usually no changes needed.
5. Test: `events run --source <city>-linkedevents --dry-run`.

Check the country config and discovery pipeline for known API endpoints in each country.

---

## Federation Sources

Sport federations often publish competition calendars. Common patterns:

- **iCal feed** (preferred): Check for `.ics` download link on the federation's calendar page.
- **HTML calendar page**: Use `http` or `playwright` + `llm`.
- **Member club listing**: Feed into discovery pipeline as seeds, not as a single source.

When adding a federation source:
- Set `tags` to include the sport and `federation`.
- Don't set `location.default_city` — federations host events nationwide.
- Set `schedule` to daily — competition dates change.

---

## Source Health

A healthy source should:

- Return `raw_count > 0` on every scheduled run.
- Have `error_count == 0` (or at least low relative to raw_count).
- Produce events with future dates (not just past events).
- Not have all events marked as duplicates (suggests the source isn't updating).

`events health` lists an enabled source as silent when its runs have succeeded without a single event for 30 days (`--silent-days`). It stays enabled: a club between seasons is silent too.

If a source starts returning 0 events or only errors, investigate:
1. Has the site changed its URL structure?
2. Has the site added JavaScript rendering (needs Playwright)?
3. Has the site changed its HTML structure (needs new `css_selector` or `hint`)?
4. Is the site down? (Check manually before changing config.)

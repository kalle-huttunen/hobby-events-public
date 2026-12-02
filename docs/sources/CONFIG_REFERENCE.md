# Source Config Reference

> **Module:** Sources / Config
> **Cross-cutting:** [Adding Sources](ADDING_SOURCES.md) | [Agent Workflows](../../.ai/rules/agent-workflows.md)

Every event source is defined by a YAML config in `config/sources/`. This is the field reference.

---

## Full Config Structure

```yaml
# Required fields
id: string              # Unique identifier (kebab-case, e.g., "gladiator-factory-events")
name: string            # Human-readable name (e.g., "Gladiator Factory")
url: string             # Primary URL to fetch

# Fetch configuration
fetch:
  method: http | playwright | api | ical
  headers: {}           # Extra HTTP headers (optional)
  pagination: null | next_link | page_param | scroll | cursor
  max_pages: 10         # Max pages to fetch (default: 10); for ical, max feeds of a The Events Calendar source
  wait_selector: string # Playwright only: CSS selector to wait for before extracting

# API-specific config (required when fetch.method = api)
api:
  base_url: string      # API base URL
  endpoint: string      # Endpoint path (appended to base_url)
  params: {}            # Query parameters
  response_path: string # Dot-notation path to the events array in the response (default: "data")
  field_map: {}         # Map source fields → our schema fields (see Field Mapping below)

# Extraction configuration
extract:
  method: llm | ical | json_map | jsonld | css_template | smart
  hint: string          # Extra instructions for LLM extraction (ignored by other methods)
  schema_version: string # Schema version (default: "event_v1")
  css_selector: string  # Pre-filter HTML to this selector before extraction
  template:             # For css_template and smart methods (optional)
    container: string   # CSS selector for each event element
    fields: {}          # field_name -> CSS selector within container
    date_regex: string  # Regex to extract dates from text (optional)

# Location defaults
location:
  country: string       # Country ID (e.g., "finland", "estonia"). Determines geocoding
                        # suffix, country code, and locale used in normalization and LLM
                        # extraction. Defaults to "finland" if omitted.
  default_city: string  # City name if not available in source data
  default_lat: float    # Default latitude (optional)
  default_lng: float    # Default longitude (optional)
  geocode: true | false # Whether to geocode addresses (default: true)

# Scheduling and metadata
schedule: "0 8 * * *"   # Cron expression (default: daily at 8am)
enabled: true | false    # Whether this source is active
tags: []                 # Category tags for filtering (e.g., ["martial_arts", "fitness"])
```

---

## Fetch Methods

| Method | When to Use | Pagination Options |
|--------|------------|-------------------|
| `http` | Static HTML pages, WordPress, server-rendered sites | `next_link`, `page_param` |
| `playwright` | SPAs, JS-rendered calendars, embedded widgets | `scroll` |
| `api` | JSON REST APIs with structured responses | `cursor`, `page_param` |
| `ical` | `.ics` calendar feeds, `webcal://` and `webcals://` URLs (fetched over https) | Automatic for The Events Calendar, bounded by `max_pages` |

A feed of The Events Calendar (WordPress, `?ical=1`; its `PRODID` contains `ECPv`) lists at most 30 events. When it lists 30 or more, the fetcher asks for the feed again with `tribe-bar-date=<date of the last event>`, which lists events from that date on, and merges the events by UID. It stops at `max_pages` feeds in all (default 10), at a feed with fewer than 30 events, at one that brings no new event, and at one that robots.txt refuses or that fails; the feeds fetched before it are kept, and the run does not fail. A site that lowered the feed length below 30 is not paged. Checked live on muhos.fi and sysma.fi (The Events Calendar 6.18.4.1) on 2026-11-30.

### How to decide

1. Open the page in a browser with DevTools → Network tab
2. Reload the page. Look at XHR/Fetch requests:
   - See JSON responses with event data? → `api`
   - See the page HTML already contains events? → `http`
   - See events load after JS execution? → `playwright`
3. Look for `.ics` links in the HTML source → `ical`

### robots.txt

The `http`, `playwright` and `ical` fetchers check the source's `url` against the site's robots.txt (agent `HobbyEventsFI`) before requesting it. `api` sources skip the check. The rules are read as RFC 9309 says: the longest matching path wins whatever the order of the lines (`Allow` on a tie), `*` matches any characters and `$` ends the path (`Disallow: /*?` refuses every URL with a query string, so also `?ical=1`), and a `User-agent: HobbyEventsFI` group, when there is one, applies instead of `User-agent: *`. A robots.txt that answers 404 or another 4xx allows everything.

One exception (decided 2026-12-01): the `ical` fetcher fetches a Google Calendar public iCal address, `https://calendar.google.com/calendar/ical/<calendar id>/public/basic.ics` (also given as `webcal://`), without the robots.txt check, as `api` sources are fetched. The calendar's owner made the calendar public, and Google describes this address as the way to open the calendar in other applications ([support.google.com/calendar/answer/37083](https://support.google.com/calendar/answer/37083), [support.google.com/calendar/answer/37648](https://support.google.com/calendar/answer/37648)); the robots.txt of `calendar.google.com` addresses crawlers of Google's web pages. Any other address on that host (the embed page, a private address with a token, `http`, a query string) and every other iCal feed keep the check, and the per-host delay, the retries and the User-Agent apply to all of them.

- **Disallowed:** the URL is never requested and the run fails with `robots_disallowed: <url>`. The error category is `robots`, which is not sent to self-healing. Like other errors that are not outages, three consecutive failures let `events health --auto-fix` set `enabled: false`. For an `http` source with `pagination`, a disallowed later page ends pagination and keeps the pages fetched so far.
- **robots.txt answers 5xx or 429:** the run fails with `robots_unreachable` and the source is tried again next run. It counts as an outage (`http_5xx`, or `rate_limited` for 429), so it neither goes to self-healing nor switches the source off.

---

## Extract Methods

| Method | When to Use | Cost |
|--------|------------|------|
| `json_map` | API returns structured JSON | Free |
| `ical` | Source is an iCal feed (.ics) | Free |
| `jsonld` | HTML with Schema.org Event JSON-LD in `<script>` tags | Free |
| `css_template` | HTML with repeating event containers (requires `template` config) | Free |
| `smart` | Unknown structure — tries jsonld → css_template → auto-CSS → LLM | Free → ~$0.01 |
| `llm` | Force LLM extraction (unstructured HTML, last resort) | ~$0.01/page |

The `ical` extractor expands recurring events. An event with `RRULE` or `RDATE` gives one event per occurrence that starts in the window: from midnight of the day of the run, in the time zone of the source's country, for 90 days (`RECURRENCE_WINDOW_DAYS` in `src/events/extractors/ical.py`; there is no per-source option). The day of the run counts as the first day, so a run on 1.12.2026 gives occurrences up to 28.2.2027 and none on 1.3.2027. An occurrence that started before the day of the run is not given, even when it ends that day or later (one that started yesterday at 23:00 and ends today at 01:00, or a camp that started yesterday); a run on an earlier day gave it, if there was one. The window also bounds a series without an end: a daily one gives 90 events. `EXDATE` exclusions (in any zone) and `RECURRENCE-ID` overrides (a moved or changed occurrence) are applied, every occurrence keeps the duration of the first one, and an all-day series stays all-day. An occurrence whose event (the series, or the override that moved it) has no `DTEND` has no end, like a single event without `DTEND`; a `DURATION` is read for neither. An event without recurrence gives one event at its own date, past ones included, as before; so does a `RECURRENCE-ID` event whose recurring event is not in the feed.

A date and time that carry a zone (UTC, as Google Calendar writes its single events, or a `TZID`) are written in the time zone of the source's country (`timezone` in `config/countries/<country>.yaml`, the default country when `location.country` is not set), for single events and occurrences alike, so the date moves too when the conversion crosses midnight: `DTSTART:20261201T060000Z` is written as 08:00 on 1.12.2026 for a Finnish source. `events validate` refuses a country file without `timezone`, because the model would fall back to UTC and every such time of that country would be stored in UTC. A time without a zone (floating) and an all-day date are written as they are.

A cancelled event (`STATUS:CANCELLED`) is left out, whether single or an occurrence, and a series whose recurring event is cancelled gives nothing.

No hobby event recurs more often than a few times a day, so a series is skipped whole, never cut short, when its rule repeats within a day (`FREQ=SECONDLY`, `MINUTELY` or `HOURLY`), when its rule names more than 400 times of day (`BYHOUR` x `BYMINUTE` x `BYSECOND`, without `BYSETPOS`), or when it gives more than 400 occurrences in the window (`MAX_OCCURRENCES`; a class four times a day every day gives 360). The first two are seen from the rule before anything is expanded, the third by counting the expansion, which stops at the 401st occurrence. Such a series is logged once as `ical_series_skipped` with its `UID`. A series the library cannot read (a bad `RRULE`, `INTERVAL=0`) is logged as `ical_series_error` and skipped. In both cases the other events of the feed are kept. A rule that can never match (`FREQ=DAILY;BYMONTH=2;BYMONTHDAY=30`, a `BYSETPOS` beyond its period) gives nothing; its series keeps `DTSTART` and its `RDATE`s, as before. The date library checks `UNTIL` and `COUNT` only on an occurrence it has found, so it would scan such a rule to the year 9999 (2.4 s for a daily rule); the extractor instead asks it for the first occurrence within one calendar cycle of the rule (400 years times `INTERVAL`) placed just before that year's end, which takes about 0.1 s.

Two rules of the pipeline, which expansion makes more visible and which the extractor does not change:

- The dedup key of an event with a start time is title, date, start time (hours and minutes) and city; the key of an all-day event is title, date and city (`dedup_key_for` in `src/events/models.py`, since 2026-12-02). No stage of the deduplicator merges two events at different start times on one day, or on two days: two sessions of one class on one day in one city are two events, and so is every weekly occurrence, however alike their titles ("Jooga" and "Jooga!") and descriptions. What merges is the same title at the same minute on the same day in the same city, from any source; a similar title (fuzzy stage) or a similar title and description (embedding stage, stored events) at the same minute; and a timed and an all-day listing of one day whose titles, or titles and descriptions, are alike, the same title included.
  Events stored before 2026-12-02 keep the key without the time until `events recompute-dedup-keys` has run (see `docs/DEPLOYMENT.md`). Until then such a stored event also holds back every other session of its title on its day in its city, as before the change, and an all-day listing of the same title and day; a session that has no stored event of its title, day and city is stored.
- An event whose key is already stored is not written again (the dedup check before the upsert, `Deduplicator._is_known` in `src/events/pipeline/dedup.py`). A stored occurrence keeps its old data when the source later changes it or cancels it; moved to another time or day, it is stored as a new event beside the old one (moved within the same day, it is held back until the stored keys are recomputed). A time stored wrong before the zone conversion (2026-12-01: UTC written as if it were Finnish time) stays until the event is imported afresh. When the right time falls on another date, the corrected event is stored beside the wrong one; once the stored keys are recomputed, that also happens on the same date.

**Rule:** Default to `smart` for HTML sources. It tries free methods first and only falls back to LLM when necessary. Use `llm` directly only when you know the page has no structured data.

### Smart Extraction Cascade

When `method: smart`, the pipeline tries each method in order, stopping at the first that passes the quality gate:

1. **JSON-LD** — looks for `<script type="application/ld+json">` with `@type: "Event"`
2. **CSS Template** — uses `extract.template` selectors if configured
3. **Auto-detect CSS** — finds repeating containers (article, .event-item, etc.) with date patterns
4. **LLM fallback** — sends HTML to Claude Haiku

---

## Field Mapping (json_map)

The `api.field_map` maps source JSON fields to our `RawEvent` schema using dot notation:

```yaml
field_map:
  title: "name.fi"                      # Simple dot path
  title: "name.fi|name.en"              # Fallback chain: try fi, fall back to en
  location_name: "location.name.fi"     # Nested object
  image_url: "images.0.url"             # Array index
  source_url: "@id"                     # @ prefix for special fields
```

### Our schema fields

These are the `RawEvent` fields you can map to:

| Field | Type | Required |
|-------|------|----------|
| `title` | string | Yes |
| `description` | string | No |
| `start_date` | string (ISO date or datetime) | Recommended |
| `end_date` | string | No |
| `start_time` | string (HH:MM) | No |
| `end_time` | string | No |
| `location_name` | string | No |
| `address` | string | No |
| `city` | string | No (uses `location.default_city`) |
| `price` | string | No |
| `registration_url` | string | No |
| `categories` | list[string] | No |
| `age_group` | string | No |
| `organizer` | string | No |
| `image_url` | string | No |
| `source_url` | string | No (defaults to config `url`) |

---

## LLM Extraction Hints

The `extract.hint` field gives source-specific instructions to the LLM. Good hints:

```yaml
# Filter content types
hint: "Only extract camps, seminars, and competitions. Ignore news posts."

# Clarify ambiguity
hint: "This page mixes events and blog posts. Events have dates in the format DD.MM.YYYY."

# Provide context
hint: "The gym is in Kuopio. All events are at the same location unless stated otherwise."

# Handle recurring events
hint: "This is a weekly class schedule. Extract each class as a separate event for the current week."
```

---

## Scheduling Guide

| Source Type | Recommended Schedule | Rationale |
|------------|---------------------|-----------|
| High-volume API (LinkedEvents) | `0 */4 * * *` (every 4h) | Events change frequently |
| City portal | `0 7 * * *` (daily) | Moderate update frequency |
| Federation calendar | `0 6 * * *` (daily) | Events added weekly |
| Individual gym/club | `0 8 * * 1` (weekly Mon) | Low update frequency |
| One-off event page | `0 8 1,15 * *` (twice/month) | Rarely changes |

---

## Common Patterns

### LinkedEvents city (copy-paste template)

```yaml
id: <city>-linkedevents
name: "<City> LinkedEvents"
url: "https://api.<city>.fi/linkedevents/v1/"
fetch:
  method: api
  max_pages: 20
  pagination: cursor
api:
  base_url: "https://api.<city>.fi/linkedevents/v1"
  endpoint: "/event/"
  params:
    start: "today"
    sort: "start_time"
    page_size: "100"
    include: "location"
  response_path: "data"
  field_map:
    title: "name.fi|name.en|name.sv"
    description: "short_description.fi|short_description.en"
    start_date: "start_time"
    end_date: "end_time"
    location_name: "location.name.fi|location.name.en"
    address: "location.street_address.fi"
    city: "location.address_locality.fi"
    image_url: "images.0.url"
    registration_url: "info_url.fi|info_url.en"
    source_url: "@id"
extract:
  method: json_map
location:
  default_city: "<City>"
  geocode: true
schedule: "0 */4 * * *"
enabled: true
tags: [sports, culture, courses, multi_city]
```

### Smart extraction (default for new HTML sources)

```yaml
id: <name>
name: "<Name>"
url: "https://<domain>/tapahtumat/"
fetch:
  method: http
  max_pages: 3
extract:
  method: smart
  hint: "Sports club events"  # Passed to LLM if free methods fail
  css_selector: "main"
location:
  default_city: "<City>"
  geocode: true
schedule: "0 8 * * 1"
enabled: true
tags: [<category>]
```

### CSS template extraction (when you know the HTML structure)

```yaml
id: <name>
name: "<Name>"
url: "https://<domain>/events/"
fetch:
  method: http
extract:
  method: css_template
  template:
    container: "article.event-card"
    fields:
      title: "h2, h3"
      start_date: ".date, time[datetime]"
      location_name: ".venue, .location"
      price: ".price"
      source_url: "a[href]"
      image_url: "img[src]"
location:
  default_city: "<City>"
  geocode: true
schedule: "0 8 * * 1"
enabled: true
tags: [<category>]
```

### WordPress gym/club (LLM when no structure detected)

```yaml
id: <name>
name: "<Name>"
url: "https://<domain>/tapahtumat/"
fetch:
  method: http
  pagination: page_param
  max_pages: 3
extract:
  method: llm
  hint: "Extract only events with specific dates. Ignore news posts."
  css_selector: "main article, .post-content, .entry-content"
location:
  default_city: "<City>"
  geocode: true
schedule: "0 8 * * 1"
enabled: true
tags: [<category>]
```

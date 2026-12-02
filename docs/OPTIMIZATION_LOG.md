# Extraction Cost Optimization — Lessons Learned

> Date: 2026-04-02
> Measured on: 15 real sources (10-source benchmark + 5 additional), 50-source batch run

---

## What We Measured

Ran the LLM extraction pipeline against real Finnish event sources and measured actual token usage and costs at each optimization stage.

### Cost Per Source (Haiku, synchronous)

| Stage | Avg input tokens | Avg cost/source | Annual (1,147 sites, 2x/week, 30% skip) |
|-------|-----------------|-----------------|------------------------------------------|
| Before (Sonnet, 100K chars, no scoping) | 16,143 | $0.0216 | $1,801 |
| Switch to Haiku | ~16,000 | ~$0.007 | ~$600 |
| + Attribute stripping, header/aside removal | ~6,400 | ~$0.013 | ~$1,066 |
| + Date-element scoping | 4,374 | $0.0079 | $662 |
| + Batch API (future) | 4,374 | $0.0040 | $331 |

### What Worked

**Switching Sonnet → Haiku (3x cheaper, same quality)**
Extraction is structured pattern matching — "find events on this page and format as JSON." Haiku handles this just as reliably as Sonnet. The default model was `claude-sonnet-4-20250514` for no good reason. Changed to `claude-haiku-4-5-20251001`.

**HTML attribute stripping (reduces tokens ~30%)**
Class names, data-* attributes, IDs, inline styles — the LLM doesn't need any of them. Keeping only `href`, `src`, `datetime`, `alt` cuts significant token bloat. Also removing `<link>`, `<meta>`, `<picture>`, `<source>`, `<svg>`, `<form>`, `<aside>`, `<header>` tags that were previously kept.

**Date-element scoping (reduces tokens ~60-80% on large pages)**
Instead of sending the full page, walk the DOM tree and keep only elements that contain date patterns. Walk up to the nearest `article`, `section`, `li`, or `div` parent to preserve context around each date. Falls back to full content if scoping removes too much (<10% of original).

**Whitespace normalization**
Collapsing blank lines and multiple spaces. Small but free.

### What Didn't Work Well

**Aggressive date scoping on complex layouts**
Sites where the event title and date live in separate sibling `<div>` elements (like Kouvola's municipal page) lose context when we scope to the date-containing element. The fix was walking up to the parent when the scoped block is <100 chars, but Kouvola still drops from 34→1 events. Some layouts need the full page.

**`max_html_chars` = 40K is still generous**
Most pages after scoping are 2-10K chars. The 40K limit is a safety net, not the driver. The real optimization is the scoping logic, not the truncation limit.

**Auto-CSS extraction (23% hit rate, mixed quality)**
The smart extractor's auto-CSS detection finds dated content on ~27% of sites, but about half are false positives (news posts, job listings, announcements). Tightened the quality gate (reject concatenated text, "Published:" prefixes, link tooltip noise) but it's still unreliable as a primary extraction method. Best used as one stage in the cascade, not a standalone solution.

---

## Key Numbers

| Metric | Value |
|--------|-------|
| Enabled LLM configs | 1,147 |
| Sources with events (from 50-source sample) | 40% |
| Sources with 0 events | 60% (gym homepages, broken pages, class schedules without dates) |
| JSON-LD sites found (full 1,087-domain scan) | 10 (0.9%) — 236 events total |
| Auto-CSS hit rate | 23-28% (quality varies) |
| Average input tokens after optimization | 4,374 |
| Average output tokens | 1,108 |
| Cost per source (Haiku, sync) | $0.008 |
| Cost per source (Haiku, Batch API) | $0.004 |
| 96% of LLM sites have date patterns | Date-presence check saves only ~1% |
| 30-50% of pages unchanged between runs | Change detection is the biggest single saver |

---

## The Free Extraction Wins

| Method | Sites | Events | Cost |
|--------|-------|--------|------|
| API (json_map) — Helsinki, SuomiSport, Kide.app | 4 | ~3,800/run | Free |
| iCal feeds — municipalities, clubs | 55 | ~500/run | Free |
| JSON-LD — Schema.org Event data | 10 | 236/run | Free |
| **Free total** | **69** | **~4,500/run** | **$0** |

SuomiSport alone covers most national sports federations. 8 federation LLM configs were disabled as redundant.

---

## Pipeline Runtime Optimizations (2026-04-03)

**Dedup keys pre-loaded from DB at pipeline start**
Previously, Stage 1 dedup (exact `dedup_key` match) was empty on the first batch because the in-memory set only accumulated keys from the current run. Now the pipeline pre-loads all existing `dedup_key` values from the database at startup, so cross-run deduplication works from the first event.

**Nominatim HTTP client reused across geocode calls**
The geocoder was creating a new `httpx.AsyncClient` per geocode call, paying connection setup overhead each time. Now a single client is created and reused for the entire pipeline run.

**Geocode cache flushed once at batch end in `run_all()`**
Instead of writing the geocode cache to disk after every lookup, the cache is now flushed once at the end of `run_all()`. This reduces disk I/O during pipeline runs.

---

## Polite Fetching, Concurrent Runs and Haiku 5.5 (2026-11-29)

### What we measured

- 1,342 source configs, 1,331 enabled. Extraction method: `llm` 1,155, `smart` 111, `ical` 58, `jsonld` 11, `json_map` 7. Fetch method: `http` 1,215, `playwright` 63, `ical` 58, `api` 6.
- A random sample of 40 from the 1,196 enabled `http` sources that use `llm` or `smart`, fetched once with the tool's own fetcher. robots.txt allowed all 40. 39 fetched (one 404). None had Schema.org Event data and none linked an iCal feed. 29 ran WordPress, and none of those exposed The Events Calendar's REST API. Cleaned page size: median 6,079 characters, 90th percentile 23,167. Fetching the 40 took 20 seconds in total.
- So the free extraction tiers barely exist in the long tail. What a run costs and how long it takes is decided by the LLM tier and, until this change, by running one source at a time.

What the code did before this change:

- Sources ran one after another.
- Nothing read robots.txt, although the project rules require it. Paginated requests had no delay between them, and the User-Agent named a placeholder contact.
- A failed fetch returned before the run was recorded, so it never reached `source_runs`. The health summary and the self-healing detector read only that table, so a source that answered 404 forever was never counted as failing.
- The page hash was stored before extraction. When extraction then failed, the next run saw an unchanged page and skipped it.
- The LLM extractor returned no events on any API error and on an answer it could not parse, so a rejected API key looked like a page without events. It read only the first content block of the answer, which fails on a model that answers with a thinking block first.
- Model ids were hardcoded in four modules, and eight modules outside the fetchers made HTTP requests of their own.

**Haiku 4.5 against Haiku 5.5** on the same 40 sources (39 fetched), with exact title matching:

| Metric | Haiku 4.5 | Haiku 5.5, effort `low` |
|--------|-----------|-------------------------|
| Cost per source | $0.00835 | $0.00114 |
| Sources with events | 15 | 13 |
| Events | 111 | 125 |

Three sources gave events only on Haiku 4.5, one only on Haiku 5.5. 68% of Haiku 4.5's (title, start date) pairs were also in Haiku 5.5's output. 18 of the 39 Haiku 5.5 answers began with a thinking block. On these numbers Haiku 5.5 became the default extraction model.

### What changed

**One request gate for websites and data APIs** (`src/events/fetchers/gate.py`). The fetchers, discovery and the maintenance URL check all send their requests through `gate.get` or `gate.head`. A test (`tests/test_gate_coverage.py`) fails if a module under `src/events` calls `client.get`, `client.head`, `client.post` or `client.request` directly. Geocoding and the Claude API calls are outside the gate. The gate does three things:

- It checks robots.txt for the agent `HobbyEventsFI`, once per origin per process; concurrent callers share one fetch. A 2xx answer is parsed. Any other 4xx means everything is allowed. A 5xx or a 429 after the retries raises `robots_unreachable` and stores nothing, so the site is skipped for that run and the next source on that host asks again. A network failure while fetching robots.txt fails the source with that failure's own message.
- It spaces requests to one host by `EVENTS_MIN_DELAY` seconds (default 1.0). Playwright page loads use `EVENTS_PLAYWRIGHT_MIN_DELAY` (default 2.0). Paginated pages and concurrent sources on one host are spaced the same way.
- It retries timeouts, connection and read errors, 5xx and 429 up to `EVENTS_FETCH_RETRIES` times (default 2), pausing 1 s and then 2 s. A 429 with a numeric `Retry-After` waits that long, at most 30 s, and holds every later request to that host until the pause is over.

Requests to data APIs (fetch method `api`, Lipas, the business registers, search APIs) skip the robots check and keep the spacing and the retries. The User-Agent is `HobbyEventsFI/0.1 (hobby event aggregator; +<EVENTS_CONTACT>)`, without the `; +...` part when `EVENTS_CONTACT` is unset.

**Fetchers.** A URL that robots.txt disallows is never requested: the source fails with `robots_disallowed: <url>`, error category `robots`, which self-healing does not take. A disallowed later page ends pagination and keeps the pages fetched so far. The Playwright fetcher checks robots.txt for the page URL, waits its turn and opens at most `EVENTS_PLAYWRIGHT_CONCURRENCY` browsers at once (default 1). Errors are stored as `<ExceptionType>: <message>`, because the message of an httpx timeout is empty and the error category is read from this text. New error categories: `robots`, `rate_limited` and `llm`.

**Every run of an enabled source is recorded.** A failed fetch and a failed extraction are recorded as failed runs with their error. An unchanged page is recorded as a successful run with zero counts, so a source that recovered loses its old failure streak. When extraction or storing fails after a new page hash was written, the hash is cleared, so the next run extracts the page again. A failure to record the run is logged and added to that source's errors.

**Sources run concurrently.** `events run` takes sources in batches of `EVENTS_CONCURRENCY` (default 5; `--concurrency`/`-j` overrides it). The sources of a batch fetch and extract at the same time. The batch is then processed (normalize, geocode, dedup, store) one source at a time in the order of the source list, so deduplication gives the same result as a serial run, and the next batch starts only after that. Live check on the 58 enabled iCal sources with geocoding off: concurrency 1 took 88.0 s, concurrency 5 took 35.2 s. 25 sources failed in each run, and the raw event counts of all 58 were equal in both.

**LLM calls.** The extractor and the discovery classifier default to Haiku 5.5 (`claude-haiku-5-5`) with effort `low`. Model names come from `EVENTS_LLM_MODEL` and `EVENTS_CLASSIFIER_MODEL`, the effort from `EVENTS_LLM_EFFORT`, all read at call time. To go back to Haiku 4.5 for extraction, set `EVENTS_LLM_MODEL=claude-haiku-4-5-20251001` (and `EVENTS_CLASSIFIER_MODEL` to the same value for discovery). The effort argument is never sent to a Haiku 4.5 model, which rejects it; `EVENTS_LLM_EFFORT=` (empty) stops sending it to any model.

- Answers are read by block type, so a thinking block before the text no longer breaks parsing. Thinking counts against `max_tokens`, so the classifier and the onboarder's validation run now allow 2,000 output tokens (were 300 and 512).
- There is one retry layer: the Anthropic SDK client's own two retries (connection errors, 408, 409, 429, 5xx, honouring `retry-after`). The extractor no longer retries on top of that.
- A failed call, a refusal and a cut-off answer (`max_tokens`, `model_context_window_exceeded`) without one complete event raise `LlmError`, whose message starts with `llm_error:`. That is an error on the source, never "no events", and the page is extracted again on the next run. A cut-off answer with complete events keeps them. An answer of `[]` gives no events and no error. An answer that is not JSON, or not an array of objects, raises `LlmError` too since 2026-11-30 (`llm_error: unreadable answer ...`, category `llm_answer`), so the run fails and the page hash is cleared; unlike `llm`, three such runs in a row let `events health --auto-fix` switch the source off, so a page the model keeps answering badly costs at most three paid calls. When the optional second, unscoped call fails, the first call's events are kept.
- `scripts/compare_llm_models.py` compares models and effort levels on a random sample of live sources: cost, tokens, time, and how many of the first model's events each other model also found.

**Auto-disable.** `events health --auto-fix` still switches off a source after three consecutive failed runs, except when the category of its latest error is `llm`, `timeout`, `connection`, `http_5xx` or `rate_limited`. An outage, a rate limit or an LLM failure never switches a source off. A robots refusal (`robots`) still does. A source whose runs succeed without events is never switched off; after 30 days it is listed as silent (see "Still open").

Side effects worth knowing:

- Failed and unchanged runs now count as runs, so `events run --scheduled` retries a source on its schedule instead of on every pass.
- Discovery loops against data APIs are now spaced by the per-host delay, so they take longer.
- Only fetching and extraction overlap. Geocoding, deduplication and storing stay serial, so a full run with geocoding gains less than the iCal check above.

### Effort level

Measured on 2026-11-29 with `scripts/compare_llm_models.py --sample 40 --seed 20261129`: the same 39 pages for every setting (the 40th source answered 404), one extraction call per page, no failed call.

| Setting | Sources with events | Events | Input tokens | Output tokens | Cost | Mean seconds | Haiku 4.5's events found again (exact) | (fuzzy) |
|---|---|---|---|---|---|---|---|---|
| Haiku 4.5 | 14 | 112 | 186,787 | 30,075 | $0.337 | 6.5 | | |
| Haiku 5.5, effort `low` | 13 | 125 | 223,562 | 44,903 | $0.045 | 4.4 | 59 of 112 | 73 of 112 (65 %) |
| Haiku 5.5, effort `medium` | 12 | 73 | 223,562 | 41,727 | $0.043 | 4.5 | 41 of 112 | 54 of 112 (48 %) |

Costs come from the price table at the top of the script. "Fuzzy" is the same start date and a title similarity of at least 0.6, the deduplicator's threshold.

The default stays `low`. The rule set beforehand was: `medium` becomes the default only if it finds events on more sources than `low`, or finds again at least 5 percentage points more of Haiku 4.5's events by the fuzzy count. It did neither (12 sources against 13, 48 % against 65 %).

Two sources account for most of the gap between the effort levels:

- `kalender-harku-ee` used the whole 8,192-token answer limit in all three settings and was cut off: 33 events with Haiku 4.5, 25 at `low`, 5 at `medium`. Haiku 5.5 thinks before it answers, the thinking counts against the limit, and at `medium` it took most of it.
- `vetosali-fi-aikataulu` (a gym timetable) gave 30 events at `low` and none at `medium`, where the model answered in 882 tokens that the page holds no events. Haiku 4.5 gave 13.

Sources where the models disagree on whether a page has events at all, for a person to look at:

- Events with Haiku 4.5 only: `friski-fi` (4) and `baunssi-net` (2).
- Events with Haiku 5.5 only: `tapahtumat-pori-fi` (8 at `low`, 7 at `medium`). Haiku 4.5 answered 12 events there, each with `categories: null`, and validation dropped all 12.

### Still open

- Sources that keep returning no events are not switched off automatically. Since 2026-11-30 `events health` (the dashboard, `--report` and the scheduled `--auto-fix` run) lists as silent every enabled source whose last run succeeded, that has run for at least 30 days (`--silent-days`) and none of whose runs in that time extracted an event. An `llm` or `smart` source whose page has not changed since an extraction that found events is not counted. Someone has to look at the list: an empty Events Calendar feed is either a club between seasons or a wrong feed URL.
- The per-host delay holds inside one process only.
- A `Crawl-delay` line in robots.txt is not read, so a site that asks for more than the configured delay does not get it.
- Redirect targets and the requests a Playwright page makes on its own are not checked against robots.txt; only the URL handed to the gate is.
- Geocoding goes to Nominatim through geopy with the geocoder's own 1.1 s limiter, outside the gate.
- The Batch API is not used.
- Each Playwright source launches its own browser; there is no shared browser.
- Extraction quality itself was not measured.
- Two enabled iCal sources are calendar.google.com feeds that the robots.txt check refused (`calendar-google-com-calendar-embed`, `tnsport-fi-ajankohtaista`). Decided 2026-12-01: a Google Calendar public iCal address is fetched without the robots.txt check, like a data API (see `docs/sources/CONFIG_REFERENCE.md` § robots.txt). The live check of the same day found neither source usable, and both are switched off with a dated note: Google answers 404 for the Evijärvi feed (`calendar-google-com-calendar-embed`), and the TNSport feed (`tnsport-fi-ajankohtaista`) is a gym timetable in which 487 of 1064 entries are notices that the group room is booked. TNSport can be switched on once a source config can leave events out by title; its classes are weekly series, which the `ical` extractor expands since that day. In the live check of 2026-11-30, 26 of the 58 enabled iCal sources failed. Five got the site's own list feed URL, fifteen whose organisation offers no iCal feed any more are switched off with a dated note in their config, and four were The Events Calendar feeds with no upcoming events, which answer an empty body and now count as a run without events. After the changes 2 of 43 fail. Since robots.txt is read by RFC 9309 (protego, same day), four more are refused: `kunta-kustavi` and `kustavi-fi-tapahtumakalenteri` (kustavi.fi has `Disallow: /tapahtumakalenteri/*` in a second `*` group, which Python's parser never reached) and `kunta-merikarvia` and `merikarvia-fi-tapahtumat` (merikarvia.fi has `Disallow: /*?*`, which Python's parser read literally). Of the 1,313 enabled sources the gate checks, these four are the only ones whose verdict changed (one live read of each origin's robots.txt; 10 origins answered an error or nothing and were not compared). They will be switched off by `events health --auto-fix` after three refused runs unless the owner decides otherwise.

---

## Future Optimizations (Not Yet Implemented)

### High Impact

**Batch API integration**
The pipeline currently calls Haiku synchronously per page. The Batch endpoint gives 50% off automatically with up to 24h latency. Since we're processing yesterday's events, latency doesn't matter. Implementation: collect all extraction requests, submit as a batch, poll for results, then continue the pipeline. Estimated saving: $331/year → biggest single remaining optimization.

**Smarter change detection for LLM sources**
Current: MD5 hash of full page → skip if identical. Improvement: hash only the date-containing elements. Many pages change their nav/footer/ads but not the event content. This would increase the skip rate from ~30% to potentially ~50%.

**New dates only**
Before calling LLM, check if the dates found on the page are already covered by events in the DB for this source. If all dates match existing events, skip. Would catch the case where a page changes (new ad, updated footer) but events are the same.

### Medium Impact

**CSS template configs for top sources**
The top 20 municipal sites by event count use similar WordPress themes. A hand-crafted `method: css_template` config for each would extract events for free. Worth doing for sites with 10+ events that we fetch frequently.

**Platform-specific extractors**
Many sites use the same CMS platforms (WordPress + The Events Calendar, Eventz, Drupal). A platform-aware extractor could use the platform's known HTML structure instead of LLM. The prober already detects platforms.

**Concurrent LLM calls**
Done on 2026-11-29: sources fetch and extract in batches of `EVENTS_CONCURRENCY` (default 5). See "Polite Fetching, Concurrent Runs and Haiku 5.5" above.

### Low Impact

**Disable sources that consistently return 0 events**
60% of the 50-source sample returned 0 events. Many are gym homepages or broken links. After 3-5 consecutive 0-event runs, auto-disable the source and flag for review. Saves ~$4/year but keeps the source list clean.

---

## The Real Cost Driver

Input tokens dominate cost. A source with a 20K-token page costs 10x more than one with a 2K-token page, regardless of how many events it has. The most effective optimizations all reduce input tokens:

1. Don't send the page at all (change detection, date-presence check)
2. Send less of the page (date-element scoping, CSS selector pre-filtering)
3. Strip noise from what you send (attribute removal, whitespace normalization)

Output tokens matter less — they're proportional to events found, which is the value we want.

---

## Configuration After Optimization

**LLM Extractor defaults:**
- Model: `claude-haiku-5-5` with effort `low` since 2026-11-29 (`EVENTS_LLM_MODEL`, `EVENTS_LLM_EFFORT`); `EVENTS_LLM_MODEL=claude-haiku-4-5-20251001` goes back to Haiku 4.5
- max_html_chars: 40,000
- max_tokens (output): 64,000 since 2026-11-30 (`EVENTS_LLM_MAX_TOKENS`); thinking counts against it. The limit was 8,192 and cut off pages with many events (`kalender-harku-ee` in every setting above). On 2026-11-29 `kalender-harku-ee` gave 54 events and a complete answer that used 14,448 output tokens (Haiku 5.5, effort `low`), and the default went to 20,000. That was close to the 21,333 tokens the SDK allows a call that does not stream, so the extraction call streams since 2026-11-30 and the default is 64,000, about four times that page. The setting is checked against the output limit of the model (128,000; 64,000 for Haiku 4.5): a larger value fails the call as `llm_error`, so the source is neither healed nor switched off. A page that still hits the limit keeps its complete events, and the cut is logged as `llm_stop_reason`.
- HTML cleaning: strips scripts, styles, nav, footer, header, aside, form, SVG, link, meta, picture, source
- Attribute stripping: keeps only href, src, datetime, alt
- Date-element scoping: walks DOM to keep only date-adjacent content
- Whitespace normalization: collapses blank lines and multiple spaces

**Smart Extractor cascade:**
1. JSON-LD (Schema.org Event in `<script>` tags) — FREE
2. CSS template (if configured in YAML) — FREE
3. Auto-detect CSS containers with dates — FREE (quality varies)
4. LLM fallback — only if page has date patterns (skips dateless pages)

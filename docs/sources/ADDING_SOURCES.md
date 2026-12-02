# Adding Sources — Guide

> **Module:** Sources
> **Cross-cutting:** [Config Reference](CONFIG_REFERENCE.md) | [Agent Workflows](../../.ai/rules/agent-workflows.md) § "Adding a New Source"

## The 3-Minute Version

```bash
# 1. Generate a config from a URL
events generate-config https://example-gym.fi/tapahtumat --name "Example Gym"

# 2. Review the output, save to config/sources/
# 3. Test it
events run --source example-gym-fi --dry-run

# 4. If it works, enable it. Done.
```

## Investigating a Source

Before writing a config, spend 60 seconds investigating the source:

### Step 1: Check for an API

Open the site in Chrome/Firefox. Open DevTools (F12) → Network tab → filter by "XHR" or "Fetch". Reload the page.

**Look for:** JSON responses containing event data. Many Finnish and Estonian city portals use standard event APIs (e.g., LinkedEvents in Finland) — look for URLs containing `/linkedevents/` or `/event/`. Check the relevant country config for known API endpoints.

If you find a JSON API: use `fetch.method: api` + `extract.method: json_map`. Map the fields. Done — no LLM cost.

### Step 2: Check for iCal

View the page source (Ctrl+U). Search for:
- `.ics` in any `<a href>` or `<link>` tag
- `webcal://` links
- Google Calendar embed URLs (these sometimes expose an iCal endpoint)

If you find an iCal feed: use `fetch.method: ical` + `extract.method: ical`. Cheapest and most reliable option.

### Step 3: Check if JS-rendered

Disable JavaScript in your browser (DevTools → Settings → Disable JavaScript). Reload. If the events disappear, the page is JS-rendered and needs Playwright.

- Events visible without JS → `fetch.method: http`
- Events disappear without JS → `fetch.method: playwright`

### Step 4: Scope the extraction

If using LLM extraction, narrow the HTML before sending to Claude:

1. Right-click the events listing → "Inspect Element"
2. Find the CSS selector that contains just the events (e.g., `main .events-list`, `.post-content`, `#calendar`)
3. Set `extract.css_selector` to this selector

This reduces LLM token usage and improves extraction quality.

---

## Tuning LLM Extraction

If `--dry-run` shows problems:

### No events extracted
- Check `extract.css_selector` — is it too narrow?
- Try removing it to send the full page
- Check if the page needs Playwright (JS-rendered)

### Wrong content extracted (news posts mixed with events)
- Add a more specific `extract.hint`: "Only extract items with specific dates. Ignore blog posts and announcements."
- Add `extract.css_selector` to scope to just the events section

### Dates are wrong or missing
- Add hint: "Dates on this site use format DD.MM.YYYY"
- Check if dates are in images (can't extract those)

### Missing city
- Set `location.default_city` in the config
- For non-Finnish sources, set `location.country` to the country config id, the file name in `config/countries/` without `.yaml` (e.g., `estonia`; an ISO code such as `EE` names no config). It drives geocoding, the normalization locale, the LLM context and full-text search

### Too many events (duplicates of recurring classes)
- Add hint: "Extract only upcoming events, not the regular weekly schedule"
- Or: "Extract each class for the current week only"

---

## Source Discovery Strategy

Discovery is country-aware. The `COUNTRY_SEEDS` registry in `src/events/discovery/` maps each country to its seed functions. Use `events discover seeds --country <CC>` to run seeds for a specific country.

### Where to find hobby event sources

**Finland (FI):**

| Strategy | Expected Yield | Effort |
|----------|---------------|--------|
| LinkedEvents API cities | 5-8 APIs, thousands of events | Low (copy config) |
| National sport federations (olympiakomitea.fi member list) | ~80 organizations | Medium (batch onboard) |
| Lipas.fi venue database → find venue websites | Thousands of venues | High (automated discovery) |
| Google: `site:*.fi "tapahtumat" OR "kalenteri" OR "events"` | Hundreds of sites | Medium |
| Harrastuspassi / Epassi listings | Platform APIs | Medium (API integration) |

**Estonia (EE):**

| Strategy | Expected Yield | Effort |
|----------|---------------|--------|
| Municipality website scanner | ~100 sites | Low (automated) |
| National sport federations | ~50 organizations | Medium (batch onboard) |
| Google: `site:*.ee "sundmused" OR "kalender" OR "events"` | Hundreds of sites | Medium |

**General (any country):**

| Strategy | Expected Yield | Effort |
|----------|---------------|--------|
| Facebook Events (if Meta Graph API allows) | Very high volume | High (API complexity) |

### Prioritization

Focus on sources that give the **most events per config**. One LinkedEvents API gives you thousands of events. One small gym website gives you 3 events per month. Do the APIs and federations first.

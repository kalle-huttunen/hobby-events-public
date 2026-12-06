# Scaling to New Countries — Zero-Interaction Expansion Plan

## Context

We built a hobby event aggregation platform for Finland that now has 1,219 source configs, 61 active sources, and 4,548 events. The process involved significant manual intervention: researching APIs, fixing broken configs, debugging extraction, hand-tuning CSS selectors. Scaling to Estonia (and beyond) should require near-zero human interaction.

### Lessons from Finland (what to automate)

| Problem in Finland | Root Cause | Fix for v2 |
|---|---|---|
| Manually researched APIs (SuomiSport, Kide, LinkedEvents) | No systematic API discovery | Auto-probe common API patterns on every site |
| RSS feeds misidentified as iCal | Classifier too optimistic | Validate before trusting — fetch and check `BEGIN:VCALENDAR` |
| Onboarder created disabled configs | `enabled: false` default | Fixed (was a bug) |
| 900 LLM configs never run | $9/run too expensive | Prioritize free sources, change detection, batch API |
| City portal APIs not public | Vendor-specific platforms | Detect platform, try known API patterns |
| Municipality scanning was manual | Hardcoded Finnish patterns | Country config with locale-specific patterns |
| Geocoding rate-limited | No rate limiter | Fixed (1.1s delay) |
| Category classification poor for non-API sources | Only Finnish YSO codes | Country-specific keyword maps |

---

## Architecture: Country Config System

### One file per country: `config/countries/estonia.yaml`

```yaml
id: estonia
name: Estonia
languages: [et, en, ru]
timezone: Europe/Tallinn
currency: EUR

# Locale-specific patterns for discovery
discovery:
  # Date patterns to match on pages (for regex validation)
  date_patterns:
    - '\d{1,2}\.\d{1,2}\.(?:202[5-9])?'      # 15.06.2026
    - '202[5-9]-\d{2}-\d{2}'                    # 2026-06-15
    - '\d{1,2}\.\s*(?:jaanuar|veebruar|märts|aprill|mai|juuni|juuli|august|september|oktoober|november|detsember)'

  # Event page URL patterns (Estonian equivalents of /tapahtumat/)
  event_paths:
    - /sundmused
    - /uritused
    - /events
    - /kalender
    - /calendar
    - /programmid
    - /tegevused

  # Category keywords (Estonian + English)
  category_keywords:
    sports: [sport, võistlus, treening, jooks, ujumine, ratsutamine]
    music: [muusika, kontsert, festival, laulmine]
    dance: [tants, tantsukool, ballett]
    art: [kunst, näitus, galerii]
    kids: [lapsed, noored, pere, lastele]
    outdoor: [matk, loodus, matkamine]

  # Known API platforms to probe
  api_probes:
    - name: LinkedEvents
      test_url: "{base}/v1/event/?page_size=1&format=json"
      response_check: "meta.count"
    - name: WordPress Events
      test_url: "{base}/wp-json/wp/v2/tribe_events?per_page=1"
      response_check: "[0].id"
    - name: WordPress Posts
      test_url: "{base}/wp-json/wp/v2/posts?per_page=1"
      response_check: "[0].id"

  # Municipality data source
  municipalities:
    source: "https://avaandmed.eesti.ee/datasets/omavalitsused"
    domains:
      - pattern: "www.{name}.ee"
      - pattern: "{name}.ee"

  # Known national event platforms
  platforms:
    - name: "Kultuurikava"
      url: "https://kultuurikava.ee"
      type: api_or_scrape
    - name: "Piletilevi"
      url: "https://www.piletilevi.ee"
      type: ticketing
    - name: "Fienta"
      url: "https://fienta.com"
      type: ticketing

# City normalization
city_variants:
  tallinn: [tallinn, tln, таллинн]
  tartu: [tartu, тарту]
  pärnu: [pärnu, пярну]
  narva: [narva, нарва]
```

---

## The Fully Automated Pipeline

### Phase 0: Country Setup (one-time, ~5 min human time)
1. Human creates `config/countries/estonia.yaml` with locale data
2. That's it. Everything else is automated.

### Phase 1: Platform API Discovery (free, ~2 min)
```
events expand --country estonia discover-apis
```
For each known platform in the country config:
1. Probe the URL for known API patterns (LinkedEvents, WP REST, etc.)
2. Try common API endpoint paths (`/api/v1/events`, `/api/events`, etc.)
3. Check for JSON-LD, Schema.org Event markup
4. Check for iCal feed links in HTML
5. If API found → create config with `json_map` extraction (free)
6. If iCal found → create config with `ical` extraction (free)

### Phase 2: Municipality Scan (free, ~5 min)
```
events expand --country estonia scan-municipalities
```
1. Load municipality list from country config or public data API
2. For each municipality, check `{name}.ee/sundmused` (and other event paths)
3. Count date patterns on page (free regex check)
4. Check for iCal feed links
5. Check for WP REST API
6. Create configs: iCal > WP REST > HTTP+LLM (in order of preference)

### Phase 3: Seed Collection (free, ~10 min)
```
events expand --country estonia discover-seeds
```
Country-specific seed sources:
- Estonia: Eesti Sport database, federation member lists, Kultuuriaken
- Generic: Google search for "{city} events {country}"

Same pipeline as Finland: seed → classify → onboard

### Phase 4: Classify + Onboard (mostly free)
```
events expand --country estonia onboard
```
1. Fetch each candidate site
2. Probe for API/iCal (free)
3. If no API/iCal, check for dates with regex (free)
4. If dates found → create config (free validation)
5. Only use LLM for sites where regex is inconclusive (~20% of sites)
6. Multi-page scan for each site (find /sundmused, /kalender, etc.)
7. Smart CSS selector detection (free DOM analysis)

### Phase 5: Run Free Sources (free)
```
events run --tags country:estonia --scheduled
```
Run all API + iCal sources. This is the ongoing cost: $0 for free sources, $X for LLM sources.

---

## Key Design Decisions

### 1. Probe for free extraction BEFORE trying LLM

The Finland pipeline did: classify with LLM → onboard with LLM → run with LLM.
The new pipeline does: probe for API → probe for iCal → probe for WP REST → regex dates → LLM only as last resort.

Expected result: 60-70% of sources use free extraction methods.

### 2. Country config drives all locale-specific behavior

No hardcoded Finnish patterns in the pipeline code. Everything locale-specific lives in the country YAML:
- Date patterns (Finnish DD.MM. vs Estonian DD.MM. vs ISO)
- Event page paths (/tapahtumat vs /sundmused vs /events)
- Category keywords (Finnish vs Estonian vs English)
- City normalization variants
- Municipality data sources

### 3. Source quality scoring

Not all sources are equal. Score each source on:
- **Data richness**: has dates + location + description = high; just dates = low
- **Update frequency**: daily updates = high; static page = low
- **Extraction method**: API/iCal = reliable; LLM = fragile
- **Cost**: free vs $0.01/run vs $0.05/run

Focus effort on high-score sources. Skip low-quality ones.

### 4. Incremental onboarding with budget control

```yaml
# In country config
budget:
  max_llm_cost_per_run: 5.00  # USD
  prefer_free_sources: true
  skip_llm_if_budget_exceeded: true
```

The pipeline tracks cumulative LLM cost and stops when budget is hit. Free sources always run.

---

## Implementation: New Files

| File | Purpose |
|------|---------|
| `config/countries/finland.yaml` | Extract existing Finnish locale data into country config |
| `config/countries/estonia.yaml` | Estonia locale config |
| `src/events/expansion/country.py` | Country config model (Pydantic) |
| `src/events/expansion/api_prober.py` | Probe sites for known API patterns |
| `src/events/expansion/municipality_scanner.py` | Scan municipality websites |
| `src/events/expansion/orchestrator.py` | Full expansion pipeline |
| `src/events/cli.py` | New `events expand` command group |

### Reuse existing code
- `AdapterRegistry` + all fetchers/extractors — unchanged
- `Deduplicator`, `Geocoder`, `Normalizer` — add country-aware config
- `SourceOnboarder._scan_event_pages` — parameterize paths from country config
- `SourceOnboarder._analyze_page_structure` — reuse as-is
- Discovery `seeds.py` — make country-aware (different APIs per country)

---

## Verification

1. Create `config/countries/estonia.yaml` with locale data
2. Run `events expand --country estonia discover-apis` — should find Kultuurikava, any LinkedEvents instances
3. Run `events expand --country estonia scan-municipalities` — should find ~50+ Estonian municipality event pages
4. Run `events expand --country estonia onboard` — should create configs, prioritizing free sources
5. Run `events run --tags country:estonia` — should produce events
6. Check `events sources` — should show Estonian sources with status
7. Total human interaction: create one YAML file, run 4 commands

---

## Cost Estimate per Country

| Step | Cost |
|------|------|
| API discovery | Free |
| Municipality scan | Free |
| Seed collection | Free |
| Classification (Haiku) | ~$0.30 for 2,000 sites |
| Onboarding (mostly regex) | ~$0.50 for LLM fallback on ~100 sites |
| First full run (free sources) | Free |
| First full run (LLM sources) | ~$5-10 |
| Weekly ongoing (with change detection) | ~$1-2 |

**Total to launch a new country: ~$6-11 + 5 minutes of human time.**

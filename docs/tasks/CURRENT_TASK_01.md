# CURRENT_TASK_01 — Make codebase country-agnostic

## Goal

The platform should support any country by changing a single YAML config file, with zero code changes required.

## Context

Currently all locale-specific behavior (Finnish date formats, city names, event paths, geocoding, LLM prompts) is hardcoded. This blocks expansion to Estonia and other countries. See `docs/COUNTRY_EXPANSION_PLAN.md` for the full strategy.

## Acceptance Criteria

- [x] `config/countries/finland.yaml` exists with all Finnish locale data extracted from code
- [x] `config/countries/estonia.yaml` exists as proof that a second country works
- [x] `pipeline/normalize.py` reads date patterns, city variants, and category keywords from country config
- [x] `discovery/classifier.py` and `discovery/onboarder.py` read event paths from country config
- [x] `pipeline/geocode.py` uses country code from config (not hardcoded `fi`)
- [x] `extractors/llm.py` system prompt references country from config (not hardcoded "Finnish")
- [x] `discovery/seeds.py` supports country-specific seed sources (COUNTRY_SEEDS registry)
- [x] API prober exists (`discovery/prober.py`) that auto-detects APIs on any site
- [x] `events expand --country estonia scan-municipalities` works end-to-end
- [x] All 50 tests still pass (was 38, added 12 discovery tests)
- [x] Finnish pipeline produces identical results (no regression)

## Plan

1. Create `src/events/expansion/country.py` — Pydantic model for country config
2. Create `config/countries/finland.yaml` — extract all hardcoded Finnish data
3. Update `pipeline/normalize.py` — load country config for dates, cities, keywords
4. Update `discovery/classifier.py` — event paths from country config
5. Update `discovery/onboarder.py` — EVENT_PATHS and date regex from country config
6. Update `pipeline/geocode.py` — country_codes from config
7. Update `extractors/llm.py` — country-aware prompt
8. Update `discovery/seeds.py` — country-specific seed registry
9. Create `expansion/api_prober.py` — probe sites for known API patterns
10. Create `expansion/municipality_scanner.py` — scan from country config
11. Add `events expand` CLI command group
12. Create `config/countries/estonia.yaml` — verify second country works
13. Run full test suite + verify Finnish pipeline unchanged

## Files to Touch

| File | Change |
|------|--------|
| `src/events/expansion/country.py` | New — country config model |
| `src/events/expansion/api_prober.py` | New — auto-detect APIs |
| `src/events/expansion/municipality_scanner.py` | New — country-aware municipality scanner |
| `config/countries/finland.yaml` | New — Finnish locale data |
| `config/countries/estonia.yaml` | New — Estonian locale data |
| `src/events/pipeline/normalize.py` | Parameterize dates, cities, keywords |
| `src/events/pipeline/geocode.py` | Parameterize country_codes |
| `src/events/discovery/classifier.py` | Parameterize event paths |
| `src/events/discovery/onboarder.py` | Parameterize EVENT_PATHS, date regex |
| `src/events/discovery/seeds.py` | Country-specific seed registry |
| `src/events/extractors/llm.py` | Country-aware prompts |
| `src/events/cli.py` | Add `events expand` command group |

## Completion Recap

All acceptance criteria met. The codebase is now fully country-agnostic:

- **Country config model** (`src/events/country.py`) — `CountryConfig` Pydantic model with discovery, months, city_variants, category_keywords, LLM context.
- **Finland config** (`config/countries/finland.yaml`) — all Finnish locale data extracted from code.
- **Estonia config** (`config/countries/estonia.yaml`) — Estonian locale data with 41 municipalities, 17 event paths, 12 categories. Proves multi-country works.
- **Pipeline integration** — `normalize.py`, `geocode.py`, `extractors/llm.py` all read from country config.
- **Discovery integration** — `classifier.py`, `onboarder.py`, `seeds.py` respect country config. `COUNTRY_SEEDS` registry maps countries to seed collectors.
- **Expansion tools** — `src/events/expansion/municipality_scanner.py` scans municipality websites using country config. `events expand scan-municipalities --country estonia` works end-to-end (tested: Tallinn 6 URLs, Tartu 5 URLs found).
- **CLI** — `events expand list-countries` and `events expand scan-municipalities` commands added.
- **Docs** — CLAUDE.md, README.md, .ai/rules/sources.md, .ai/rules/pipeline.md all updated to be country-agnostic.
- **Tests** — 91 tests pass, no regressions.

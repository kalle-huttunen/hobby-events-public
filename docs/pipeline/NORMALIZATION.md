# Normalization

> **Module:** Pipeline
> **Cross-cutting:** [Finnish Locale](FINNISH_LOCALE.md) | [Models](../../src/events/models.py)

## What Normalization Does

Converts `RawEvent` (messy, source-specific) → `NormalizedEvent` (clean, canonical).

Normalization is country-aware: month names, city variants, and category keywords are loaded from the source's country config (`config/countries/<country>.yaml`). The country is determined by the `location.country` field in each source config. This means Finnish and Estonian sources can run in the same pipeline with correct locale handling.

### Date Parsing

Handles multiple formats per country. Month names (e.g. Finnish "tammikuu", Estonian "jaanuar") are loaded from the country config.

- ISO 8601: `2026-07-15`, `2026-07-15T10:00:00`
- Finnish: `15.6.2026`, `15.6.` (current year, or next year when more than `yearless_past_days` in the past), `15/6/2026`, `15. kesäkuuta 2026`
- Estonian: `15.06.2026`, `15/06/2026`, `15. juuni 2026`
- Finnish time: `18.00` → `18:00`
- Relative: delegated to `dateutil.parser` as fallback

**Time zones.** A date and time that carry a zone (`2026-07-15T15:00:00Z`, `...+02:00`, or a time such as `15:00Z`) are converted to the time zone of the source's country (`timezone` in its country config, the default country when `location.country` is not set) and written as that wall clock without a zone, so the date moves too when the conversion crosses midnight: `2026-07-15T22:30:00Z` is 01:30 on 16.7.2026 for a Finnish source. A time without a zone and an all-day date are written as they are. `NormalizedEvent.starts_at` therefore never carries a zone, and the dedup key is computed on the same clock that comes back from the database. The JSON-LD and JSON API (`json_map`) extractors hand a zoned time over with its zone (the whole string in `start_date`, its `HH:MM` in `start_time`); the iCal extractor converts in the same way itself. A minus offset in a separate time counts only after seconds (`11:00:00-04:00`).

**Numeric dates.** A date written with dots or slashes is read in the order of the source's country, `date_order` in its country config (`dmy` for day, month, year; `mdy` for month, day, year; the default country's when `location.country` is not set, `dmy` when a config leaves the key out). Finland and Estonia set `dmy`, as their sources write: `1.6.2026` and `1/6/2026` are 1 June 2026, `12.11.2026` is 12 November, `3.4.` and `3/4` are 3 April (current year unless more than `yearless_past_days`, 60 days, in the past, in which case next year). Such a date is read directly and never handed to the general date parser, which reads it month first when the first number is 12 or less (`1/6/2026` was 6 January until 2026-12-06). A date that does not exist (`31.2.2026`, `31/2/2026`) gives no start. A date with the year first (`2026-06-01`, `2026/06/01`) is year, month, day, read as before.

**Month names.** A date written as a day and a month name, with or without a year (`15. kesäkuuta 2026`, `15. kesäkuu 2026`, `1. tammikuuta`, Estonian `15. juuni 2026`, `15. okt. 2026`), is read day first when the word is one of the month names in `months` of the source's country config (case does not matter; a dot after an abbreviation is allowed; without a year it follows `yearless_past_days` like numeric dates). The Finnish config lists the nominative (`kesäkuu`), the partitive dates are written in (`kesäkuuta`) and the short form (`kesä`); the Estonian config lists the nominative (`juuni`, `märts`) and the abbreviations (`sept`, `okt`). Only the source's own country counts: `15. juuni 2026` gives no start in a Finnish source, and a country config without `months` inherits no Finnish names. A word that is no month name of the country goes to the general date parser as before (`15 June 2026` is read there). A day the month does not have (`31. helmikuuta 2026`) gives no start. Until 2026-12-06 month names were never read, so such dates gave no start and the event was dropped.

**Times and time ranges.** A time range is never a zone. A second time after a dash, an en dash or an em dash (`10:00-12:00`, `10.00–12.00`, `18:00 - 20:00`, `klo 10-14`) is the end of a range: the event starts at the first time and the end is dropped (it does not fill `ends_at`). This holds for a separate time (`start_time: "10:00-12:00"`) and for a time written after the date in the date string (`15.6.2026 10:00-12:00`, `15.6.2026 klo 10.00`, `15.06.2026 kell 10.00`, `2026-06-15 18:00-20:00`); `klo` (Finnish) and `kell` (Estonian) before the time are skipped, and hours alone count after one of them, as the start of a range, or after a numeric or ISO date: `15.6.2026 10`, `15/6/2026 10` and `2026-06-15 10` start at 10:00 and are timed events, and so does `2026-06-15T10` (an ISO time of hours alone). After a month name date with a year (`15. kesäkuuta 2026 10`) it is the start too; after a month name alone (`15. kesäkuuta 10`) the number can belong to the date, so there hours alone count only after `klo`/`kell` or as the start of a range. A zone is read from the date string only as ISO 8601 writes it: `Z` or an offset attached to the time, `2026-06-15T18:00:00+03:00`, `2026-06-15 18:00:00Z`, `2026-06-15 18:00+03:00`. A minus offset after a space counts only after seconds (`2026-06-15 18:00:00-04:00`); after a `T` it always counts, so `2026-06-15T18:00-20:00` is 18:00 at UTC-20. A separate time wins over a time in the date string. An event whose date string or time gives a time is not all-day, so its dedup key has the time in it; a date alone is all-day.

### City Normalization

Maps variants to canonical names using `city_variants` from the source's country config.

Finnish examples: `hki`, `Helsingfors` → `Helsinki` | `tku`, `Åbo` → `Turku` | `tre`, `Tammerfors` → `Tampere`

Estonian examples: `Reval` → `Tallinn` | `Dorpat` → `Tartu`

Falls back to `config.location.default_city` if no city in the event data.

### Price Parsing

- `"25€"`, `"25 €"`, `"25"` → `price_cents: 2500`
- `"12,50 €"` → `price_cents: 1250`
- Free-event keywords are locale-driven. Finnish: `maksuton`, `ilmainen`. Estonian: `tasuta`, `prii`. English: `free`. → `is_free: True`

### Category Assignment

Keyword matching on title + description + config tags. Keywords are loaded from `category_keywords` in the country config YAML and include language-specific terms (Finnish, Estonian, English).

Categories: `sports`, `martial_arts`, `dance`, `music`, `art`, `crafts`, `outdoor`, `gaming`, `tech`, `language`, `cooking`, `wellness`, `kids`, `other`.

### Validation

Events missing a `start_date` are dropped (logged as warning). Events missing a `city` get `"Tuntematon"` (Finnish) or the country-appropriate unknown city fallback.

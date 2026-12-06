# Finnish Locale Handling

> **Module:** Pipeline
> **Cross-cutting:** [Normalization](NORMALIZATION.md)

## Finnish-Specific Patterns

### Date Formats

| Pattern | Example | Handling |
|---------|---------|---------|
| `DD.MM.YYYY` | `15.6.2026` | Primary Finnish format, day first (`1.6.2026` is 1 June) |
| `DD.MM.` | `15.6.` | Missing year → current year |
| `DD/MM/YYYY` | `1/6/2026` | Day first like the dotted form (1 June); `1/6` is the current year |
| `DD.MM.YYYY HH`, `DD/MM/YYYY HH` | `15.6.2026 10`, `15/6/2026 10` | An hour alone after the date is the start (10:00, a timed event) |
| `DD.MM.YYYY-DD.MM.YYYY` | `15.6.2026-17.6.2026` | Date range → start_date / end_date |
| `HH.MM` | `18.00` | Finnish time separator is `.` not `:` |
| `D. kuukausi YYYY` | `15. kesäkuuta 2026`, `1. tammikuuta` | Month names from `months` in `config/countries/finland.yaml`: nominative (`kesäkuu`), partitive (`kesäkuuta`) and short form (`kesä`); day first, missing year → current year |

The day-first order of the dotted and the slash form is `date_order: dmy` in `config/countries/finland.yaml` (Estonia sets the same), not a rule in the code; see `NORMALIZATION.md`, "Numeric dates".

### City Names

Finnish cities have Swedish co-official names. Both must normalize to the Finnish form:

| Input | Normalized |
|-------|-----------|
| Helsinki, Helsingfors, hki, HKI | Helsinki |
| Turku, Åbo, tku | Turku |
| Tampere, Tammerfors, tre | Tampere |
| Oulu, Uleåborg | Oulu |
| Kuopio, kpo | Kuopio |

### Free Event Keywords

| Finnish | English | Detected as |
|---------|---------|------------|
| maksuton | free | `is_free: True` |
| ilmainen | free | `is_free: True` |
| vapaa pääsy | free entry | `is_free: True` |

### Category Keywords (Finnish)

Each category has Finnish keywords alongside English ones. Examples:

| Category | Finnish Keywords |
|----------|----------------|
| Sports | urheilu, jalkapallo, jääkiekko, uinti, juoksu, kiipeily |
| Martial Arts | kamppailulaji, nyrkkeily, paini |
| Dance | tanssi, baletti |
| Music | musiikki, konsertti, kuoro, orkesteri |
| Art | taide, maalaus, piirustus, näyttely, valokuvaus |
| Outdoor | ulkoilu, retkeily, melonta, kalastus, luonto, partio |
| Wellness | hyvinvointi, jooga, meditaatio |
| Kids | lapset, nuoret, perheleiri |

### Full-Text Search

Finnish events are searched with the PostgreSQL `finnish` configuration, set as `fts_config: finnish` in `config/countries/finland.yaml`. Each event stores its country's configuration, and the index and the search use it (see `docs/database/SCHEMA.md`, "Full-text search"), so Estonian events are not stemmed with Finnish rules.

The Finnish stemmer matches common case endings: searching "kesäleirille" finds "Kesäleiri", and "juoksu" finds "juoksua". It does not reduce derived words to their base, so "juoksu" does not find "juokseminen".

### Adding New Finnish Terms

When adding keywords, check:
1. Base form (e.g., `juoksu`)
2. Common inflections that tokenize differently
3. Colloquial abbreviations (e.g., `futis` for `jalkapallo`)
4. Swedish equivalent if commonly used

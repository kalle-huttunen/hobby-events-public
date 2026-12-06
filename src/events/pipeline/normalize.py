"""Normalize raw extracted events into the canonical schema."""

from __future__ import annotations

import re
from datetime import UTC, date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import structlog
from dateutil import parser as dateutil_parser

from events.models import EventCategory, NormalizedEvent, RawEvent, SourceConfig

logger = structlog.get_logger()

# ---------------------------------------------------------------------------
# Per-country locale loading (cached)
# ---------------------------------------------------------------------------

def _get_country_locale(country_id: str | None):
    """Load country config for locale data. Returns None on failure."""
    if not country_id:
        country_id = "finland"
    try:
        from events.country import load_country
        return load_country(country_id)
    except Exception:
        return None


def _build_keywords(country) -> dict[EventCategory, list[str]]:
    """Build keyword map from country config, with fallback defaults."""
    country_keywords = country.category_keywords if country else {}
    enum_map = {e.value: e for e in EventCategory}
    result: dict[EventCategory, list[str]] = {}
    for key, words in country_keywords.items():
        if key in enum_map:
            result[enum_map[key]] = words
    return result


def _build_city_map(country) -> dict[str, str]:
    """Build lowercase variant → canonical name mapping."""
    if country is not None and country.city_variants is not None:
        variants = country.city_variants
    else:
        variants = {
            "Helsinki": ["hki", "helsingfors"],
            "Turku": ["tku", "åbo"],
            "Tampere": ["tre", "tammerfors"],
            "Oulu": ["uleåborg"],
            "Kuopio": ["kpo"],
        }
    mapping = {}
    for canonical, alts in variants.items():
        for alt in alts:
            mapping[alt.lower()] = canonical
    return mapping


def _merge_keywords(
    base: dict[EventCategory, list[str]],
    extra: dict[EventCategory, list[str]],
) -> dict[EventCategory, list[str]]:
    merged: dict[EventCategory, list[str]] = {}
    for cat in set(base) | set(extra):
        seen: set[str] = set()
        combined: list[str] = []
        for w in [*(base.get(cat) or []), *(extra.get(cat) or [])]:
            lw = w.lower()
            if lw not in seen:
                seen.add(lw)
                combined.append(w)
        merged[cat] = combined
    return merged


# Cache per-country locale artifacts
_locale_cache: dict[str, dict] = {}


def _get_locale(country_id: str | None) -> dict:
    """Get cached locale data (months, keywords, city_map, fts_config, timezone) for a country."""
    key = country_id or "finland"
    if key not in _locale_cache:
        country = _get_country_locale(key)
        months = country.months if country and country.months else {
            "tammikuu": 1, "helmikuu": 2, "maaliskuu": 3, "huhtikuu": 4,
            "toukokuu": 5, "kesäkuu": 6, "heinäkuu": 7, "elokuu": 8,
            "syyskuu": 9, "lokakuu": 10, "marraskuu": 11, "joulukuu": 12,
            "tammi": 1, "helmi": 2, "maalis": 3, "huhti": 4,
            "touko": 5, "kesä": 6, "heinä": 7, "elo": 8,
            "syys": 9, "loka": 10, "marras": 11, "joulu": 12,
        }
        keywords = _merge_keywords(_DEFAULT_KEYWORDS, _build_keywords(country))
        city_map = _build_city_map(country)
        from events.country import fts_config
        tz_name = country.timezone if country else "Europe/Helsinki"
        _locale_cache[key] = {
            "months": months, "keywords": keywords, "city_map": city_map,
            "fts_config": fts_config(key), "timezone": tz_name,
        }
    return _locale_cache[key]

# Default keywords (used if country config is missing or incomplete)
_DEFAULT_KEYWORDS: dict[EventCategory, list[str]] = {
    EventCategory.MARTIAL_ARTS: [
        "kamppailulaji", "kamppailu", "bjj", "judo", "karate", "mma",
        "nyrkkeily", "boxing", "taekwondo", "wrestling", "paini",
        "kickboxing", "muay thai", "kung fu", "aikido", "kendo",
        "gladiator", "martial",
    ],
    EventCategory.DANCE: [
        "tanssi", "dance", "baletti", "ballet", "salsa", "bachata",
        "street dance", "hip hop", "jazz", "zumba",
    ],
    EventCategory.SPORTS: [
        "urheilu", "sport", "jalkapallo", "football", "soccer",
        "jääkiekko", "hockey", "koripallo", "basketball",
        "lentopallo", "volleyball", "tennis", "sulkapallo", "badminton",
        "yleisurheilu", "athletics", "uinti", "swimming", "juoksu",
        "running", "pyöräily", "cycling", "kiipeily", "climbing",
        "crossfit", "kuntosali", "gym", "fitness",
    ],
    EventCategory.MUSIC: [
        "musiikki", "music", "konsertti", "concert", "bändi", "band",
        "kuoro", "choir", "orkesteri", "orchestra", "kitara", "guitar",
        "piano", "laulu", "singing", "soitto",
    ],
    EventCategory.ART: [
        "taide", "art", "maalaus", "painting", "piirustus", "drawing",
        "näyttely", "exhibition", "galleria", "gallery", "valokuvaus",
        "photography", "keramiikka", "ceramics",
    ],
    EventCategory.CRAFTS: [
        "käsityö", "craft", "neulonta", "knitting", "ompelu", "sewing",
        "puutyö", "woodwork", "nikkarointi",
    ],
    EventCategory.OUTDOOR: [
        "ulkoilu", "outdoor", "retkeily", "hiking", "patikointi",
        "melonta", "canoeing", "kayaking", "kalastus", "fishing",
        "luonto", "nature", "partio", "scout",
    ],
    EventCategory.GAMING: [
        "pelaaminen", "gaming", "lautapeli", "board game",
        "videopelit", "esports", "roolipeli", "rpg",
    ],
    EventCategory.TECH: [
        "teknologia", "tech", "ohjelmointi", "programming", "coding",
        "robotiikka", "robotics", "elektroniikka", "maker",
        "hackathon", "workshop",
    ],
    EventCategory.COOKING: [
        "ruoanlaitto", "cooking", "leivonta", "baking", "kokki",
        "chef", "viini", "wine", "maistelu", "tasting",
    ],
    EventCategory.WELLNESS: [
        "hyvinvointi", "wellness", "jooga", "yoga", "pilates",
        "meditaatio", "meditation", "mindfulness",
    ],
    EventCategory.KIDS: [
        "lapset", "kids", "children", "nuoret", "youth", "junior",
        "perheleiri", "family camp", "taapero", "vauva",
    ],
    EventCategory.LANGUAGE: [
        "kieli", "kielikahvila", "kielikurssi", "language", "keelekohvik",
        "keelekursus", "språkcafé", "suomen kieli", "eesti keel",
    ],
}

# Default merge (for backward compat / tests that don't pass country)
CATEGORY_KEYWORDS: dict[EventCategory, list[str]] = _merge_keywords(
    _DEFAULT_KEYWORDS,
    _build_keywords(_get_country_locale(None)),
)

# YSO ontology keyword codes → our categories (LinkedEvents API)
YSO_CATEGORY_MAP: dict[str, EventCategory] = {
    # Sports / fitness
    "yso:p916": EventCategory.SPORTS,       # liikunta
    "yso:p965": EventCategory.SPORTS,       # urheilu
    "yso:p6409": EventCategory.SPORTS,      # jalkapallo
    "yso:p8781": EventCategory.SPORTS,      # jääkiekko
    "yso:p26164": EventCategory.SPORTS,     # koripallo
    "yso:p9034": EventCategory.SPORTS,      # lentopallo
    "yso:p11527": EventCategory.SPORTS,     # tennis
    "yso:p17551": EventCategory.SPORTS,     # uinti
    "yso:p3093": EventCategory.SPORTS,      # voimistelu
    "yso:p1963": EventCategory.SPORTS,      # yleisurheilu
    # Martial arts
    "yso:p29468": EventCategory.MARTIAL_ARTS,  # kamppailulajit
    # Dance
    "yso:p1278": EventCategory.DANCE,       # tanssi
    # Music
    "yso:p1808": EventCategory.MUSIC,       # musiikki
    "yso:p5007": EventCategory.MUSIC,       # konsertit
    # Art / exhibitions
    "yso:p2739": EventCategory.ART,         # kuvataide
    "yso:p5121": EventCategory.ART,         # näyttelyt
    "yso:p16866": EventCategory.ART,        # valokuvanäyttelyt
    "yso:p2625": EventCategory.ART,         # taide
    "yso:p6455": EventCategory.ART,         # muotoilu
    # Crafts
    "yso:p485": EventCategory.CRAFTS,       # käsityö
    # Outdoor
    "yso:p2771": EventCategory.OUTDOOR,     # luonto
    "yso:p13084": EventCategory.OUTDOOR,    # retkeily
    # Tech
    "yso:p2339": EventCategory.TECH,        # teknologia
    # Kids
    "yso:p4354": EventCategory.KIDS,        # lapset (ikäryhmät)
    "yso:p11617": EventCategory.KIDS,       # nuoret
    # Wellness
    "yso:p1947": EventCategory.WELLNESS,    # hyvinvointi
    # Cooking
    "yso:p3670": EventCategory.COOKING,     # ruoanvalmistus
    # Culture (general — maps to OTHER for now)
    "yso:p360": EventCategory.ART,          # kulttuuritapahtumat
}


def normalize_event(raw: RawEvent, config: SourceConfig) -> NormalizedEvent | None:
    """Convert a RawEvent to a NormalizedEvent, or None if invalid."""
    try:
        title = (raw.title or "").strip()
        if not title:
            logger.warning("empty_title", source=config.id)
            return None

        # Load per-source country locale
        locale = _get_locale(config.location.country)
        tz_name = locale["timezone"]

        # Parse dates
        starts_at, has_time = _parse_datetime_with_flag(
            raw.start_date, raw.start_time, locale["months"], tz_name=tz_name
        )
        if starts_at is None:
            logger.warning("no_start_date", source=config.id, title=title)
            return None
        starts_at = _local_wall_clock(starts_at, config)

        ends_at: datetime | None = None
        raw_end_date = (raw.end_date or "").strip() or None
        raw_end_time = (raw.end_time or "").strip() or None
        if raw_end_date is not None or raw_end_time is not None:
            try:
                parsed_end = _parse_datetime(
                    raw_end_date or raw.start_date, raw_end_time, locale["months"], tz_name=tz_name
                )
                if parsed_end is not None:
                    ends_at = _local_wall_clock(parsed_end, config)
                    if ends_at < starts_at:
                        ends_at = None
            except Exception:
                ends_at = None
        is_all_day = not has_time

        # Determine city
        city = (raw.city or "").strip() or (config.location.default_city or "").strip()
        if not city:
            logger.warning("no_city", source=config.id, title=title)
            city = "Tuntematon"

        # Parse price
        price_text, price_cents, is_free = _parse_price(raw.price)

        # Categorize
        categories = _categorize(raw, config, locale["keywords"])

        return NormalizedEvent(
            title=title,
            description=_clean_description(raw.description),
            starts_at=starts_at,
            ends_at=ends_at,
            is_all_day=is_all_day,
            location_name=(raw.location_name or "").strip() or None,
            address=(raw.address or "").strip() or None,
            city=_normalize_city(city, locale["city_map"]),
            price_text=price_text,
            price_cents=price_cents,
            is_free=is_free,
            registration_url=(raw.registration_url or "").strip() or None,
            categories=categories,
            age_group=(raw.age_group or "").strip() or None,
            organizer=(raw.organizer or "").strip() or config.name,
            image_url=(raw.image_url or "").strip() or None,
            source_id=config.id,
            source_url=(raw.source_url or "").strip() or config.url,
            source_event_id=None,
            fts_config=locale["fts_config"],
            timezone=tz_name,
        )

    except Exception as e:
        logger.error(
            "normalize_error",
            source=config.id,
            title=raw.title,
            error=str(e),
        )
        return None


def _local_wall_clock(dt: datetime, config: SourceConfig) -> datetime:
    """The naive wall clock the pipeline writes and keys on.

    A date and time that carry a zone (UTC or an offset) are converted to the
    time zone of the source's country (`timezone` in its country config) and
    the zone is dropped, so the date moves too when the conversion crosses
    midnight. A floating value and an all-day date stay as written. This is
    the one place a zone is resolved: extractors hand a zoned start over with
    its zone (JSON-LD, JSON APIs) or already converted (iCal).
    """
    if dt.tzinfo is None:
        return dt
    from events.country import country_timezone

    return dt.astimezone(country_timezone(config.location.country)).replace(tzinfo=None)


# A time with a zone designator: "18:00Z", "18:00+02:00", "18:00:00.000+0300".
# A minus offset counts only after seconds, as in a full ISO time: "10:00-12:00"
# on a page is a range, and stays unread as before.
_ZONED_TIME = re.compile(
    r"^\s*(\d{1,2})[:.](\d{2})(:\d{2}(?:\.\d+)?)?\s*(Z|[+-]\d{2}(?::?\d{2})?)\s*$",
    re.IGNORECASE,
)


def _zone_designator(text: str) -> timezone:
    if text.upper() == "Z":
        return UTC
    sign = -1 if text[0] == "-" else 1
    digits = text[1:].replace(":", "")
    return timezone(sign * timedelta(hours=int(digits[:2]), minutes=int(digits[2:4] or 0)))


_AMPM_TIME = re.compile(
    r"^\s*(1[0-2]|0?[1-9])(?:[:.]([0-5]\d))?(?::[0-5]\d)?\s*(am|pm)\b",
    re.IGNORECASE,
)
_EXPLICIT_TIME = re.compile(r"^\s*([01]?\d|2[0-3])[:.hH]([0-5]\d)(?::[0-5]\d)?\b")
_BARE_HOUR_TIME = re.compile(
    r"^\s*([01]?\d|2[0-3])(?:\s*(?:alkaen|alk\.?|onwards))?\s*$",
    re.IGNORECASE,
)
_BAD_MINUTES_PREFIX = re.compile(r"^\s*\d{1,2}[:.hH]\d+")


def _extract_time_parts(time_str: str) -> tuple[int, int, timezone | None] | None:
    """Extract (hour, minute, optional_tz) from a time string, or None if unreadable."""
    cleaned = _TIME_WORD.sub("", time_str or "").strip()
    if not cleaned:
        return None
    zoned = _ZONED_TIME.match(cleaned)
    if zoned and (zoned.group(3) or not zoned.group(4).startswith("-")):
        hour, minute = int(zoned.group(1)), int(zoned.group(2))
        if 0 <= hour <= 23 and 0 <= minute <= 59:
            return hour, minute, _zone_designator(zoned.group(4))
    time_range = _TIME_RANGE.match(cleaned)
    if time_range:
        hour, minute = int(time_range.group(1)), int(time_range.group(2) or 0)
        if 0 <= hour <= 23 and 0 <= minute <= 59:
            return hour, minute, None
    ampm = _AMPM_TIME.match(cleaned)
    if ampm:
        hour, minute = int(ampm.group(1)), int(ampm.group(2) or 0)
        mer = ampm.group(3).lower()
        if mer == "pm" and hour != 12:
            hour += 12
        elif mer == "am" and hour == 12:
            hour = 0
        return hour, minute, None
    explicit = _EXPLICIT_TIME.match(cleaned)
    if explicit:
        return int(explicit.group(1)), int(explicit.group(2)), None
    if _BAD_MINUTES_PREFIX.match(cleaned):
        return None
    bare = _BARE_HOUR_TIME.match(cleaned)
    if bare:
        return int(bare.group(1)), 0, None
    return None


def _with_time(dt: datetime, time_str: str) -> datetime:
    """`dt` at the hours and minutes of `time_str`, in the zone it names if any.

    A range ("10:00-12:00", "klo 10.00–12.00", "10-14") gives its start.
    Blank or unparseable time strings leave `dt` unchanged instead of dropping the event.
    """
    parts = _extract_time_parts(time_str)
    if parts is None:
        return dt
    hour, minute, tz = parts
    if tz is not None:
        return dt.replace(hour=hour, minute=minute, tzinfo=tz)
    return dt.replace(hour=hour, minute=minute)


# "klo" (Finnish) or "kell" (Estonian) before a time.
_TIME_WORD = re.compile(r"^\s*(?:klo|kell)\.?\s*", re.IGNORECASE)
# The end of a time range: a dash, an en dash or an em dash and a second time.
_RANGE_END = r"\s*[-–—]\s*\d{1,2}(?:[:.]\d{2})?"
# A time range as a separate time: "10:00-12:00", "10.00–12.00", "10-14".
_TIME_RANGE = re.compile(rf"^\s*(\d{{1,2}})(?:[:.](\d{{2}}))?{_RANGE_END}\s*$")
# A time written after the date on a page: "15.6.2026 10:00-12:00",
# "15.6.2026 klo 10.00", "15.06.2026 kell 10-14", "2026-06-15 18:00-20:00".
# Hours alone count after "klo"/"kell" or as the start of a range. A "Z", a
# plus offset or seconds after the time do not match, so an ISO timestamp
# with a zone goes to dateutil whole, as before ("2026-06-15T18:00-20:00"
# too: a "T" is how ISO 8601 attaches a time, and a minus there is an offset).
_TIME_AFTER_DATE = re.compile(
    r"^(?P<date>.*?[^\s\-–—])\s+(?P<word>(?:klo|kell)\.?\s*)?"
    rf"(?P<hour>[01]?\d|2[0-3])(?:[:.](?P<minute>[0-5]\d))?(?P<end>{_RANGE_END})?\s*$",
    re.IGNORECASE,
)
# An ISO timestamp: a date and a time of at least hours and minutes.
_ISO_TIMESTAMP = re.compile(r"^\s*\d{4}-\d{2}-\d{2}[T ]\d{1,2}:\d{2}")


def _split_time(date_str: str) -> tuple[str, str | None]:
    """The date string without a time written after it, and that time ("H:MM")."""
    found = _TIME_AFTER_DATE.match(date_str)
    if not found or not (found.group("minute") or found.group("word") or found.group("end")):
        return date_str, None
    return found.group("date"), f"{found.group('hour')}:{found.group('minute') or '00'}"


def _date_gives_time(date_str: str | None) -> bool:
    """Whether the date string itself carries a start time."""
    if not date_str:
        return False
    return _split_time(date_str)[1] is not None or bool(_ISO_TIMESTAMP.match(date_str))


_SAME_MONTH_DOTTED_RANGE = re.compile(
    r"(?:^|\b)(\d{1,2})\.\s*[-–—]\s*\d{1,2}\.(\d{1,2})\.(\d{2,4})?"
)
_DOTTED_DATE = re.compile(
    r"(?:^|\b)(\d{1,2})\.(\d{1,2})\.(\d{2,4})?"
    r"(?:\s*[-–—]\s*\d{1,2}\.\d{1,2}\.?(\d{2,4})?)?"
)
_SLASH_DATE = re.compile(r"^\s*(\d{1,2})/(\d{1,2})/(\d{2,4})\s*$")
_ISO_DATE_ONLY = re.compile(r"^\s*\d{4}-\d{2}-\d{2}")


def _resolve_year(raw_year: str | None, month: int, day: int, tz_name: str | None = None) -> int:
    if raw_year:
        y = int(raw_year)
        return 2000 + y if len(raw_year) == 2 else y
    try:
        today = datetime.now(ZoneInfo(tz_name or "Europe/Helsinki")).date()
    except Exception:
        today = datetime.now().date()
    if month == 2 and day == 29:
        for y in range(today.year, today.year + 8):
            try:
                cand = date(y, 2, 29)
            except ValueError:
                continue
            if (today - cand).days <= 270:
                return y
        return today.year
    try:
        cand = date(today.year, month, day)
    except ValueError:
        return today.year
    if (today - cand).days > 270:
        return today.year + 1
    return today.year


def _parse_locale_month_date(
    date_str: str,
    locale_months: dict[str, int],
    tz_name: str | None = None,
) -> datetime | None:
    """Parse dates and ranges with localized month names ('15. kesäkuuta 2026', '15.-17. juuni 2026')."""
    if not locale_months:
        return None
    keys = sorted(locale_months.keys(), key=len, reverse=True)
    month_pat = "|".join(re.escape(k) for k in keys)

    # 1. Same-month range: "15. - 17. kesäkuuta 2027"
    m_same = re.search(
        rf"\b(\d{{1,2}})\.?\s*[-–—]\s*\d{{1,2}}\.?\s+({month_pat})[a-zäöåüõšž]*\.?(?:\s+(\d{{2,4}}))?\b",
        date_str,
        re.IGNORECASE,
    )
    if m_same:
        day, month = int(m_same.group(1)), locale_months[m_same.group(2).lower()]
        year = _resolve_year(m_same.group(3), month, day, tz_name)
        try:
            return datetime(year, month, day)
        except ValueError:
            return None

    # 2. Cross-month range: "30. toukokuuta - 2. kesäkuuta 2027"
    m_cross = re.search(
        rf"\b(\d{{1,2}})\.?\s+({month_pat})[a-zäöåüõšž]*\.?"
        rf"\s*[-–—]\s*\d{{1,2}}\.?\s+(?:{month_pat})[a-zäöåüõšž]*\.?(?:\s+(\d{{2,4}}))?\b",
        date_str,
        re.IGNORECASE,
    )
    if m_cross:
        day, month = int(m_cross.group(1)), locale_months[m_cross.group(2).lower()]
        year = _resolve_year(m_cross.group(3), month, day, tz_name)
        try:
            return datetime(year, month, day)
        except ValueError:
            return None

    # 3. Single localized month date: "15. kesäkuuta 2026", "15 juuni 2026", "15. kesäkuuta"
    m = re.search(
        rf"\b(\d{{1,2}})\.?\s+({month_pat})[a-zäöåüõšž]*\.?(?:\s+(\d{{2,4}}))?\b",
        date_str,
        re.IGNORECASE,
    )
    if m:
        day = int(m.group(1))
        month = locale_months[m.group(2).lower()]
        year = _resolve_year(m.group(3), month, day, tz_name)
        try:
            return datetime(year, month, day)
        except ValueError:
            return None
    return None


def _parse_datetime_with_flag(
    date_str: str | None,
    time_str: str | None,
    locale_months: dict[str, int] | None = None,
    tz_name: str | None = None,
) -> tuple[datetime | None, bool]:
    """Parse date and time strings into `(datetime, has_time)`."""
    if not date_str or not date_str.strip():
        return None, False
    raw_date = date_str
    date_part, time_in_date = _split_time(raw_date)
    effective_time = (time_str or "").strip() or time_in_date
    has_explicit = bool(effective_time and _extract_time_parts(effective_time) is not None)

    # 1. Locale month names ("15. juuni 2026", "15. kesäkuuta 2026", "15.-17. kesäkuuta 2027")
    if locale_months:
        dt = _parse_locale_month_date(date_part, locale_months, tz_name=tz_name)
        if dt is not None:
            if effective_time and has_explicit:
                return _with_time(dt, effective_time), True
            return dt, False

    # 2. Slash dates in day-first order ("15/06/2026", "1/6/26")
    slash = _SLASH_DATE.match(date_part)
    if slash:
        day, month = int(slash.group(1)), int(slash.group(2))
        year = _resolve_year(slash.group(3), month, day, tz_name)
        try:
            dt = datetime(year, month, day)
            if effective_time and has_explicit:
                return _with_time(dt, effective_time), True
            return dt, False
        except ValueError:
            logger.warning("date_parse_fail", date=date_part, time=effective_time)
            return None, False

    # 3. Dotted dates ("15.6.2026", "15.-17.6.2026", "1.6.26", "15.6.", "15.6. - 17.6.2027")
    if not _ISO_DATE_ONLY.match(date_part) and "." in date_part:
        same_range = _SAME_MONTH_DOTTED_RANGE.search(date_part)
        if same_range:
            day, month = int(same_range.group(1)), int(same_range.group(2))
            raw_y = same_range.group(3)
            end_pos = same_range.end()
        else:
            match = _DOTTED_DATE.search(date_part)
            if match:
                day, month = int(match.group(1)), int(match.group(2))
                raw_y = match.group(3) or match.group(4)
                end_pos = match.end()
            else:
                match = None
                day = month = end_pos = 0
                raw_y = None
        if same_range or match:
            year = _resolve_year(raw_y, month, day, tz_name)
            try:
                dt = datetime(year, month, day)
                tail = date_part[end_pos:].strip()
                if effective_time and has_explicit:
                    return _with_time(dt, effective_time), True
                if tail and _extract_time_parts(tail) is not None:
                    return _with_time(dt, tail), True
                return dt, False
            except ValueError:
                logger.warning("date_parse_fail", date=date_part, time=effective_time)
                return None, False

    # 4. ISO and English dates via dateutil
    try:
        is_iso = bool(_ISO_DATE_ONLY.match(date_part))
        try:
            now_local = datetime.now(ZoneInfo(tz_name or "Europe/Helsinki")).replace(
                tzinfo=None, hour=0, minute=0, second=0, microsecond=0
            )
        except Exception:
            now_local = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
        dt = dateutil_parser.parse(date_part, dayfirst=not is_iso, default=now_local)
        date_had_time = bool(
            _ISO_TIMESTAMP.match(raw_date) or re.search(r"\b\d{1,2}:\d{2}\b", date_part)
        )
        if effective_time and has_explicit:
            return _with_time(dt, effective_time), True
        return dt, date_had_time
    except (ValueError, TypeError):
        pass

    logger.warning("date_parse_fail", date=date_part, time=effective_time)
    return None, False


def _parse_datetime(
    date_str: str | None,
    time_str: str | None,
    locale_months: dict[str, int] | None = None,
    tz_name: str | None = None,
) -> datetime | None:
    """Parse date and time strings into a datetime object."""
    dt, _ = _parse_datetime_with_flag(date_str, time_str, locale_months=locale_months, tz_name=tz_name)
    return dt


_FREE_WORDS = frozenset({
    "0", "0€", "0 €", "0eur", "0 eur",
    "maksuton", "ilmainen", "free", "vapaa pääsy",
    "tasuta", "prii", "gratis",
})


_FREE_WORD_RE = re.compile(
    r"\b(?:maksuton|ilmainen|vapaa\s+pääsy|tasuta|prii|gratis|free)\b",
    re.IGNORECASE,
)


def _parse_price(price_str: str | None) -> tuple[str | None, int | None, bool]:
    """Parse price text into (display_text, cents, is_free), returning the lowest price."""
    if not price_str:
        return None, None, False

    price_str = price_str.strip()
    if not price_str:
        return None, None, False
    lower = price_str.lower()

    if lower in _FREE_WORDS:
        return "Maksuton", 0, True

    # Collect currency-tagged amounts (including range starts such as "25-40 €")
    currency_nums: list[float] = []
    for m in re.finditer(
        r"(\d+(?:[.,]\d+)?)(?:\s*[-–—]\s*(\d+(?:[.,]\d+)?))?\s*(?:€|eur\b)",
        price_str,
        re.IGNORECASE,
    ):
        currency_nums.append(float(m.group(1).replace(",", ".")))
        if m.group(2):
            currency_nums.append(float(m.group(2).replace(",", ".")))
    for m in re.finditer(
        r"(?:€|eur)\s*(\d+(?:[.,]\d+)?)(?:\s*[-–—]\s*(\d+(?:[.,]\d+)?))?",
        price_str,
        re.IGNORECASE,
    ):
        currency_nums.append(float(m.group(1).replace(",", ".")))
        if m.group(2):
            currency_nums.append(float(m.group(2).replace(",", ".")))

    positive_currency = [n for n in currency_nums if n > 0]
    if positive_currency:
        return price_str, round(min(positive_currency) * 100), False
    if currency_nums and min(currency_nums) == 0:
        return "Maksuton", 0, True

    # No positive currency amount: check free phrases ("Free entry", "Gratis!", "Tasuta sissepääs")
    if _FREE_WORD_RE.search(lower):
        return "Maksuton", 0, True

    plain = [float(m.group(1).replace(",", ".")) for m in re.finditer(r"\b(\d+(?:[.,]\d+)?)\b", price_str)]
    if plain:
        lowest = min(plain)
        if lowest == 0:
            return "Maksuton", 0, True
        return price_str, round(lowest * 100), False

    return price_str, None, False


def _categorize(
    raw: RawEvent,
    config: SourceConfig,
    keywords: dict[EventCategory, list[str]] | None = None,
) -> list[EventCategory]:
    """Assign categories based on YSO codes, then keywords in title/description."""
    found: set[EventCategory] = set()

    # Stage 1: Map YSO ontology codes from structured data (LinkedEvents API)
    for cat_code in raw.categories:
        if cat_code in YSO_CATEGORY_MAP:
            found.add(YSO_CATEGORY_MAP[cat_code])

    # Stage 2: Keyword matching on title + description + category strings
    kw_map = CATEGORY_KEYWORDS if keywords is None else keywords
    text = f"{raw.title} {raw.description or ''} {' '.join(raw.categories)}".lower()
    words = set(re.findall(r"[a-zäöåüõšž]+", text))

    for category, kw_list in kw_map.items():
        for kw in kw_list:
            kw_low = kw.lower()
            if " " in kw_low:
                if kw_low in text:
                    found.add(category)
                    break
            elif kw_low in words:
                found.add(category)
                break

    return list(found) or [EventCategory.OTHER]


def _normalize_city(city: str, city_map: dict[str, str] | None = None) -> str:
    """Normalize city name using country config variants."""
    city = city.strip()
    cmap = _get_locale(None)["city_map"] if city_map is None else city_map
    return cmap.get(city.lower(), city.title())


def _clean_description(desc: str | None) -> str | None:
    """Clean up description text."""
    if not desc:
        return None
    # Remove excessive whitespace
    desc = re.sub(r"\s+", " ", desc).strip()
    # Truncate very long descriptions
    if len(desc) > 2000:
        desc = desc[:1997] + "..."
    return desc

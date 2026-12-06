"""Normalize raw extracted events into the canonical schema."""

from __future__ import annotations

import re
from datetime import UTC, datetime, date, time, timedelta, timezone
from typing import Optional

import structlog
from dateutil import parser as dateutil_parser

from events.models import RawEvent, NormalizedEvent, EventCategory, SourceConfig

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
    variants = country.city_variants if country else {}
    if not variants:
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


# Cache per-country locale artifacts
_locale_cache: dict[str, dict] = {}


def _get_locale(country_id: str | None) -> dict:
    """Get cached locale data (months, keywords, city_map, fts_config) for a country."""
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
        keywords = {**_DEFAULT_KEYWORDS, **_build_keywords(country)}
        city_map = _build_city_map(country)
        from events.country import fts_config
        _locale_cache[key] = {
            "months": months, "keywords": keywords, "city_map": city_map,
            "fts_config": fts_config(key),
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
}

# Default merge (for backward compat / tests that don't pass country)
CATEGORY_KEYWORDS: dict[EventCategory, list[str]] = {
    **_DEFAULT_KEYWORDS,
    **_build_keywords(_get_country_locale(None)),
}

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
        # Load per-source country locale
        locale = _get_locale(config.location.country)

        # Parse dates
        starts_at = _parse_datetime(raw.start_date, raw.start_time, locale["months"])
        if starts_at is None:
            logger.warning("no_start_date", source=config.id, title=raw.title)
            return None
        starts_at = _local_wall_clock(starts_at, config)

        ends_at = _parse_datetime(raw.end_date or raw.start_date, raw.end_time, locale["months"])
        if ends_at is not None:
            ends_at = _local_wall_clock(ends_at, config)
        is_all_day = raw.start_time is None and not _date_gives_time(raw.start_date)

        # Determine city
        city = raw.city or config.location.default_city
        if not city:
            logger.warning("no_city", source=config.id, title=raw.title)
            city = "Tuntematon"

        # Parse price
        price_text, price_cents, is_free = _parse_price(raw.price)

        # Categorize
        categories = _categorize(raw, config, locale["keywords"])

        return NormalizedEvent(
            title=raw.title.strip(),
            description=_clean_description(raw.description),
            starts_at=starts_at,
            ends_at=ends_at,
            is_all_day=is_all_day,
            location_name=raw.location_name,
            address=raw.address,
            city=_normalize_city(city, locale["city_map"]),
            price_text=price_text,
            price_cents=price_cents,
            is_free=is_free,
            registration_url=raw.registration_url,
            categories=categories,
            age_group=raw.age_group,
            organizer=raw.organizer or config.name,
            image_url=raw.image_url,
            source_id=config.id,
            source_url=raw.source_url or config.url,
            source_event_id=None,
            fts_config=locale["fts_config"],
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


def _with_time(dt: datetime, time_str: str) -> datetime:
    """`dt` at the hours and minutes of `time_str`, in the zone it names if any.

    A range ("10:00-12:00", "klo 10.00–12.00", "10-14") gives its start.
    """
    time_str = _TIME_WORD.sub("", time_str)
    zoned = _ZONED_TIME.match(time_str)
    if zoned and (zoned.group(3) or not zoned.group(4).startswith("-")):
        return dt.replace(
            hour=int(zoned.group(1)), minute=int(zoned.group(2)),
            tzinfo=_zone_designator(zoned.group(4)),
        )
    time_range = _TIME_RANGE.match(time_str)
    if time_range:
        return dt.replace(hour=int(time_range.group(1)), minute=int(time_range.group(2) or 0))
    parts = time_str.replace(".", ":").split(":")
    return dt.replace(hour=int(parts[0]), minute=int(parts[1]) if len(parts) > 1 else 0)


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


def _parse_datetime(
    date_str: str | None,
    time_str: str | None,
    locale_months: dict[str, int] | None = None,
) -> datetime | None:
    """Parse date and time strings into a datetime object.

    The result carries a zone when the date string or the time names one;
    `normalize_event` turns it into the local wall clock (`_local_wall_clock`).
    A time range is never a zone: its first time is the start, and the end is
    dropped. A separate `time_str` wins over a time inside the date string.
    """
    if not date_str:
        return None
    date_str, time_in_date = _split_time(date_str)
    time_str = time_str or time_in_date

    # A dotted date is day.month.year here. dateutil reads it month first when the
    # day is 12 or less ("1.6.2026" as 6 January), so it never gets such a date.
    dotted = re.fullmatch(r"\s*\d{1,2}\.\d{1,2}\.(\d{4})?\s*", date_str)
    if not dotted:
        try:
            # Try ISO format first
            dt = dateutil_parser.parse(date_str)
            if time_str:
                dt = _with_time(dt, time_str)
            return dt
        except (ValueError, TypeError):
            pass

    # Try Finnish format: "15.6.2026" or "15.6."
    match = re.match(r"\s*(\d{1,2})\.(\d{1,2})\.(\d{4})?", date_str)
    if match:
        day, month = int(match.group(1)), int(match.group(2))
        year = int(match.group(3)) if match.group(3) else datetime.now().year
        try:
            dt = datetime(year, month, day)
            if time_str:
                dt = _with_time(dt, time_str)
            return dt
        except ValueError:
            pass

    logger.warning("date_parse_fail", date=date_str, time=time_str)
    return None


def _parse_price(price_str: str | None) -> tuple[str | None, int | None, bool]:
    """Parse price text into (display_text, cents, is_free)."""
    if not price_str:
        return None, None, False

    price_str = price_str.strip()

    # Check for free
    if price_str.lower() in ("0", "0€", "0 €", "maksuton", "ilmainen", "free", "vapaa pääsy"):
        return "Maksuton", 0, True

    # Extract numeric price
    match = re.search(r"(\d+[.,]?\d*)\s*€?", price_str)
    if match:
        price_num = float(match.group(1).replace(",", "."))
        if price_num == 0:
            return "Maksuton", 0, True
        return price_str, int(price_num * 100), False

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
    kw_map = keywords or CATEGORY_KEYWORDS
    text = f"{raw.title} {raw.description or ''} {' '.join(raw.categories)}".lower()
    words = set(re.findall(r"[a-zäöåü]+", text))

    for category, kw_list in kw_map.items():
        for kw in kw_list:
            if " " in kw:
                if kw in text:
                    found.add(category)
                    break
            elif kw in words:
                found.add(category)
                break

    return list(found) or [EventCategory.OTHER]


def _normalize_city(city: str, city_map: dict[str, str] | None = None) -> str:
    """Normalize city name using country config variants."""
    city = city.strip()
    cmap = city_map or _get_locale(None)["city_map"]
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

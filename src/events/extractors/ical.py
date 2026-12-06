"""iCal extractor — parse .ics content into RawEvent objects."""

from __future__ import annotations

from datetime import date, datetime, time, timedelta
from itertools import islice
from zoneinfo import ZoneInfo

import recurring_ical_events
import structlog
from dateutil.rrule import rrulestr
from icalendar import Calendar, vRecur

from events.country import country_timezone
from events.fetchers.base import FetchResult
from events.models import RawEvent, SourceConfig

logger = structlog.get_logger()

# A recurring event (RRULE or RDATE) gives one RawEvent per occurrence that
# starts in the window from today for this many days. The window bounds a
# series without an end; occurrences that started before today are left out.
RECURRENCE_WINDOW_DAYS = 90

# No hobby event recurs more often than a few times a day. A series is skipped
# whole, never cut short, when its rule repeats within the day (SECONDLY,
# MINUTELY, HOURLY) or when it gives more than this many occurrences in the
# window; a class four times a day every day gives 360.
MAX_OCCURRENCES = 400
_SUB_DAILY = frozenset({"SECONDLY", "MINUTELY", "HOURLY"})

# The Gregorian calendar repeats every 400 years (146097 days, 20871 weeks).
_CALENDAR_CYCLE_YEARS = 400


def _series_by_uid(cal: Calendar) -> dict[str, list]:
    """The components of each recurring event by UID: the event with RRULE or
    RDATE and its overrides (RECURRENCE-ID). An override whose recurring event
    is not in the feed, and a recurring event without UID, stay single events."""
    vevents = list(cal.walk("VEVENT"))
    recurring = {
        str(c["UID"]) for c in vevents
        if str(c.get("UID", "")) and "RECURRENCE-ID" not in c and ("RRULE" in c or "RDATE" in c)
    }
    series: dict[str, list] = {}
    for component in vevents:
        uid = str(component.get("UID", ""))
        if uid in recurring:
            series.setdefault(uid, []).append(component)
    return series


def _rules(component) -> list:
    rules = component.get("RRULE", [])
    return rules if isinstance(rules, list) else [rules]


def _zero_interval(component) -> bool:
    return any(int(i) < 1 for rule in _rules(component) for i in rule.get("INTERVAL", []))


def _too_dense(components: list) -> str | None:
    """Why the rules alone show that a series is too dense, or None.

    A DAILY or coarser rule builds every time of day it names (BYHOUR x BYMINUTE
    x BYSECOND) on each day before applying BYSETPOS, so rules naming more than
    MAX_OCCURRENCES times per day are refused regardless of BYSETPOS.
    """
    for component in components:
        for rule in _rules(component):
            if {str(f).upper() for f in rule.get("FREQ", [])} & _SUB_DAILY:
                return "repeats within a day"
            times = 1
            for part in ("BYHOUR", "BYMINUTE", "BYSECOND"):
                times *= max(1, len(set(rule.get(part, []))))
            if times > MAX_OCCURRENCES:
                return f"{times} times of day"
    return None


def _never_matches(rule, start) -> bool:
    """Whether an RRULE gives no occurrence at all, checked without scanning to 9999.

    dateutil looks for the next occurrence period by period and checks UNTIL and
    COUNT only on an occurrence it has found, so neither stops it on a rule that
    can never match (FREQ=DAILY;BYMONTH=2;BYMONTHDAY=30): it scans to the year
    9999, 2.4 s for a daily rule, and so does between() of the library. A rule
    repeats with the calendar, every 400 * INTERVAL years, so one without an
    occurrence in such a cycle has none. dateutil is asked for the first
    occurrence of the rule with DTSTART moved forward by whole periods (DAILY,
    WEEKLY) or whole cycles (MONTHLY, YEARLY) to one or two cycles before the
    end of 9999, where its own end stops the scan. Moving by whole periods keeps
    every occurrence on the same days of the calendar cycle and keeps the
    defaults taken from DTSTART (time of day, weekday, day of month). A rule
    whose cycle does not fit before 9999 (a large INTERVAL, which scans quickly
    anyway) or whose FREQ is not one of these is not checked.
    """
    freq = str((rule.get("FREQ") or [""])[0]).upper()
    interval = int((rule.get("INTERVAL") or [1])[0])
    first = start if isinstance(start, datetime) else datetime.combine(start, time())
    first = first.replace(tzinfo=None)
    cycle_years = _CALENDAR_CYCLE_YEARS * interval
    if freq not in ("DAILY", "WEEKLY", "MONTHLY", "YEARLY"):
        return False
    if first.year + cycle_years >= datetime.max.year:
        return False
    latest = datetime(datetime.max.year + 1 - cycle_years, 1, 1)  # one cycle before the end
    if latest <= first:
        return False
    if freq in ("DAILY", "WEEKLY"):
        period = timedelta(days=interval * (7 if freq == "WEEKLY" else 1))
        moved = first + (latest - first) // period * period
    else:
        cycles = max(0, (latest.year - 1 - first.year) // cycle_years)
        moved = first.replace(year=first.year + cycles * cycle_years)
        if datetime.max.year - moved.year > cycle_years * 2:
            return False
    probe = vRecur({part: value for part, value in rule.items() if part not in ("UNTIL", "COUNT")})
    return next(iter(rrulestr(probe.to_ical().decode(), dtstart=moved)), None) is None


def _without_rules_that_never_match(components: list) -> list:
    """The components with every RRULE that gives no occurrence left out, as
    copies (the feed's own components stay). The library still gives DTSTART and
    the RDATEs of such a component, as it did with the rule."""
    result = []
    for component in components:
        rules = _rules(component)
        start = component["DTSTART"].dt if "DTSTART" in component else None
        kept = [r for r in rules if start is None or not _never_matches(r, start)]
        if len(kept) < len(rules):
            component = component.copy()
            if kept:
                component["RRULE"] = kept if len(kept) > 1 else kept[0]
            else:
                del component["RRULE"]
        result.append(component)
    return result


def _country_zone(config: SourceConfig) -> ZoneInfo:
    """The time zone of the source's country (`timezone` in its country config)."""
    return country_timezone(config.location.country)


def _local(value, zone: ZoneInfo):
    """A datetime that carries a zone (UTC or a TZID) moved into `zone`; a
    floating datetime and a date stay as written."""
    if isinstance(value, datetime) and value.tzinfo is not None:
        return value.astimezone(zone)
    return value


def _cancelled(component) -> bool:
    return str(component.get("STATUS", "")).upper() == "CANCELLED"


def _day(value) -> date:
    return value.date() if isinstance(value, datetime) else value


class IcalExtractor:
    """Parse iCal feeds into RawEvents. No LLM needed — iCal is structured.

    An event without a recurrence gives one RawEvent, past ones included. A
    recurring event gives one RawEvent per occurrence in the window (see
    RECURRENCE_WINDOW_DAYS), with its EXDATE exclusions and its RECURRENCE-ID
    overrides applied. A cancelled event (STATUS:CANCELLED) is left out, single
    or occurrence, and a series whose recurring event is cancelled gives nothing.
    A series too dense for a hobby event is skipped (see MAX_OCCURRENCES).

    A date and time that carry a zone (UTC or a TZID) are written in the zone of
    the source's country, so the date moves too when the conversion crosses
    midnight; a floating time and an all-day date are written as they are. The
    window runs from midnight of the current day in that zone.
    """

    def __init__(self, today: date | None = None):
        self._today = today  # None: the current day at each extract()

    async def extract(
        self,
        fetch_result: FetchResult,
        config: SourceConfig,
    ) -> list[RawEvent]:
        if not fetch_result.ok or not fetch_result.content.strip():
            return []  # an empty feed (see IcalFetcher) has no events

        try:
            cal = Calendar.from_ical(fetch_result.content)
        except Exception as e:
            logger.error("ical_parse_error", source=config.id, error=str(e))
            return []

        series = _series_by_uid(cal)
        zone = _country_zone(config)
        start = self._today or datetime.now(zone).date()
        window = (
            datetime.combine(start, time(), zone),
            datetime.combine(start + timedelta(days=RECURRENCE_WINDOW_DAYS), time(), zone),
        )

        events = []
        expanded: set[str] = set()
        anon_idx = 0
        for component in cal.walk():
            if component.name != "VEVENT":
                continue
            uid = str(component.get("UID", ""))
            if uid in expanded:
                continue  # an override of a series already given
            if uid in series:
                # The whole series (its RRULE event and its overrides) at the
                # place of its first component in the feed.
                expanded.add(uid)
                for occurrence in self._occurrences(series[uid], window, config, uid):
                    self._append(events, occurrence, config, zone)
            elif not uid and "RECURRENCE-ID" not in component and ("RRULE" in component or "RDATE" in component):
                anon_idx += 1
                synth_uid = f"__no_uid_series_{anon_idx}__"
                comp_copy = component.copy()
                comp_copy["UID"] = synth_uid
                for occurrence in self._occurrences([comp_copy], window, config, synth_uid):
                    self._append(events, occurrence, config, zone)
            elif not _cancelled(component):
                self._append(events, component, config, zone)

        logger.info("ical_extract_ok", source=config.id, events=len(events))
        return events

    def _append(self, events: list[RawEvent], component, config: SourceConfig, zone: ZoneInfo) -> None:
        try:
            event = self._raw_event(component, config, zone)
            if event is not None:
                events.append(event)
        except Exception as e:
            logger.warning(
                "ical_event_error",
                source=config.id,
                error=str(e),
                summary=str(component.get("SUMMARY", "?")),
            )

    @staticmethod
    def _occurrences(components: list, window: tuple[datetime, datetime], config: SourceConfig, uid: str) -> list:
        """The occurrences of one series that start in `window`, cancelled ones left out.

        The library also gives an occurrence that started before the window and
        ends in it; that one is left out, as the run of the day before gave it.

        A series too dense for a hobby event (see MAX_OCCURRENCES) gives none,
        and so does a series whose recurring event is cancelled.
        """
        if any(_cancelled(c) for c in components if "RECURRENCE-ID" not in c):
            return []
        try:
            if any(_zero_interval(c) for c in components):
                # dateutil loops forever on INTERVAL=0 (RFC 5545 asks for 1 or more).
                raise ValueError("RRULE INTERVAL must be at least 1")
            reason = _too_dense(components)
            found = []
            if reason is None:
                components = _without_rules_that_never_match(components)
                calendar = Calendar()
                for component in components:
                    calendar.add_component(component)
                # CalendarQuery, not recurring_ical_events.of(): of() moves UTC and
                # floating times into X-WR-TIMEZONE. Each series is read lazily and
                # one occurrence past the limit is enough to skip it.
                for one in recurring_ical_events.CalendarQuery(calendar).series:
                    found.extend(islice(one.between(*window), MAX_OCCURRENCES + 1 - len(found)))
                if len(found) > MAX_OCCURRENCES:
                    reason = f"more than {MAX_OCCURRENCES} occurrences in the window"
            if reason:
                logger.warning("ical_series_skipped", source=config.id, uid=uid, reason=reason)
                return []
            occurrences = [o.as_component(False) for o in found]
            # The library gives every occurrence a DTEND (the start, or the next day
            # for a date). As for a single event, an occurrence whose own component
            # (the override with its RECURRENCE-ID, else the recurring event) has no
            # DTEND gets no end.
            overrides = {c["RECURRENCE-ID"].dt: c for c in components if "RECURRENCE-ID" in c}
            master = next(c for c in components if "RECURRENCE-ID" not in c)
            for occurrence in occurrences:
                if "DTEND" not in overrides.get(occurrence["RECURRENCE-ID"].dt, master):
                    occurrence.pop("DTEND", None)
            first = window[0]
            return [
                o for o in occurrences
                if not _cancelled(o)
                and "DTSTART" in o
                and _day(_local(o["DTSTART"].dt, first.tzinfo)) >= first.date()
            ]
        except (TypeError, ValueError, KeyError, AttributeError, OverflowError, StopIteration) as e:
            logger.warning(
                "ical_series_error",
                source=config.id,
                error=f"{type(e).__name__}: {e}",
                summary=str(components[0].get("SUMMARY", "?")),
            )
            return []

    def _raw_event(self, component, config: SourceConfig, zone: ZoneInfo) -> RawEvent | None:
        dtstart = component.get("DTSTART")
        if isinstance(dtstart, list):
            dtstart = dtstart[0] if dtstart else None
        dtend = component.get("DTEND")
        if isinstance(dtend, list):
            dtend = dtend[0] if dtend else None
        start = _local(dtstart.dt, zone) if dtstart and hasattr(dtstart, "dt") else None
        end = _local(dtend.dt, zone) if dtend and hasattr(dtend, "dt") else None

        start_date = self._to_date_str(start)
        start_time = self._to_time_str(start)
        end_date = self._to_date_str(end)
        end_time = self._to_time_str(end)

        summary = str(component.get("SUMMARY", "") or "").strip()
        if not summary:
            return None
        description = str(component.get("DESCRIPTION", "")) or None
        location = str(component.get("LOCATION", "")) or None

        # Clean up description (iCal often has escaped chars)
        if description:
            description = (
                description.replace("\\n", "\n")
                .replace("\\,", ",")
                .replace("\\;", ";")
                .strip()
            )

        org_prop = component.get("ORGANIZER")
        organizer: str | None = None
        if org_prop is not None:
            cn = getattr(org_prop, "params", {}).get("CN") if hasattr(org_prop, "params") else None
            organizer = str(cn).strip() if cn else str(org_prop).removeprefix("mailto:").strip() or None

        raw_url = str(component.get("URL", "") or "").strip()
        source_url = raw_url if raw_url.startswith(("http://", "https://")) else config.url

        return RawEvent(
            title=summary,
            description=description,
            start_date=start_date,
            end_date=end_date,
            start_time=start_time,
            end_time=end_time,
            location_name=location,
            city=config.location.default_city,
            source_url=source_url,
            organizer=organizer,
        )

    @staticmethod
    def _to_date_str(dt) -> str | None:
        if isinstance(dt, datetime):
            return dt.date().isoformat()
        elif isinstance(dt, date):
            return dt.isoformat()
        return None

    @staticmethod
    def _to_time_str(dt) -> str | None:
        if isinstance(dt, datetime):
            return dt.strftime("%H:%M")
        return None  # All-day events have date only

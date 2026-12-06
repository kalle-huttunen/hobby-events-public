"""iCal fetcher — downloads .ics feeds."""

from __future__ import annotations

import re
from datetime import date, datetime
from urllib.parse import parse_qsl, unquote, urlencode, urlsplit, urlunsplit

import httpx
import structlog
from icalendar import Calendar

from events.config import user_agent
from events.models import SourceConfig

from .base import FetchResult
from .gate import ResponseTooLargeError, RobotsDisallowed, RobotsUnreachable, UnsafeUrlError, gate

logger = structlog.get_logger()

# The Events Calendar (WordPress) writes "ECPv<version>" into PRODID. Its feed
# lists at most 30 events (the tribe_ical_feed_posts_per_page default) and
# takes `tribe-bar-date=YYYY-MM-DD` to list from that date on.
_TEC_PRODID = re.compile(r"^PRODID:.*\bECPv\d", re.MULTILINE)
TEC_FEED_PAGE_SIZE = 30
_TEC_DATE_PARAM = "tribe-bar-date"


def http_url(url: str) -> str:
    """webcal:// and webcals:// are iCal over HTTP(S); httpx knows only http and https."""
    scheme, sep, rest = url.partition("://")
    if sep and scheme.lower() in ("webcal", "webcals"):
        return "https://" + rest
    return url


# A Google Calendar public iCal address: a feed the calendar's owner published
# for other applications, like an API. calendar.google.com's robots.txt speaks
# to crawlers of Google's web pages, so this one address shape is fetched
# without the robots.txt check (decided 2026-12-01). Anything else on the host
# (the embed page, a private address with a token) keeps the check.
# One calendar id segment. Percent-decoded, it must not be "." or ".." (which
# resolve to another path) and must not hold "/" or a backslash.
_GOOGLE_PUBLIC_ICAL_PATH = re.compile(r"/calendar/ical/([^/]+)/public/basic\.ics")


def _is_google_public_ical(url: str) -> bool:
    parts = urlsplit(url)
    path = _GOOGLE_PUBLIC_ICAL_PATH.fullmatch(parts.path)
    calendar_id = unquote(path.group(1)) if path else ""
    return (
        parts.scheme == "https"
        and parts.netloc.lower() == "calendar.google.com"
        and calendar_id not in ("", ".", "..")
        and "/" not in calendar_id
        and "\\" not in calendar_id
        and not parts.query
        and not parts.fragment
    )


def _with_date(url: str, day: date) -> str:
    """`url` with tribe-bar-date set to `day` (any earlier value replaced)."""
    parts = urlsplit(url)
    query = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if k != _TEC_DATE_PARAM]
    query.append((_TEC_DATE_PARAM, day.isoformat()))
    return urlunsplit(parts._replace(query=urlencode(query)))


def _event_key(component) -> tuple[str, str]:
    uid = str(component.get("UID", "") or "")
    rec_id = str(component.get("RECURRENCE-ID", "") or "")
    if uid:
        return uid, rec_id
    dtstart = component.get("DTSTART")
    if isinstance(dtstart, list):
        dtstart = dtstart[0] if dtstart else None
    dt_val = str(getattr(dtstart, "dt", dtstart) or "")
    summary = str(component.get("SUMMARY", "") or "")
    return f"__no_uid__:{dt_val}", summary


def _start_day(component) -> date | None:
    start = component.get("DTSTART")
    if isinstance(start, list):
        start = start[0] if start else None
    if start is None or not hasattr(start, "dt"):
        return None
    value = start.dt
    return value.date() if isinstance(value, datetime) else value


class IcalFetcher:
    """Fetch iCal (.ics) feeds over HTTP. webcal:// and webcals:// URLs are fetched over https.

    A feed of The Events Calendar that lists a full page (30 events) is fetched
    again from the date of its last event, up to `fetch.max_pages` feeds in all,
    and the events are merged by UID. A later page that is refused, fails or
    brings no new event ends the paging and keeps what came before it.
    """

    def __init__(self, timeout: float = 30.0):
        self.timeout = timeout

    async def _get(
        self, client: httpx.AsyncClient, url: str, extra_headers: dict[str, str] | None = None,
    ) -> httpx.Response:
        headers = {
            "User-Agent": user_agent(),
            "Accept": "text/calendar,text/plain",
            **(extra_headers or {}),
        }
        resp = await gate.get(
            client,
            url,
            check_robots=not _is_google_public_ical(url),
            headers=headers,
        )
        resp.raise_for_status()
        return resp

    async def fetch(self, config: SourceConfig) -> FetchResult:
        url = http_url(config.url)
        try:
            async with httpx.AsyncClient(timeout=self.timeout, follow_redirects=True) as client:
                resp = await self._get(client, url, config.fetch.headers)

                content = resp.text.lstrip("\ufeff")
                if not content.strip():
                    # The Events Calendar (WordPress) answers an empty 200 body when
                    # no event is upcoming: a feed without events, not a broken one.
                    logger.info("ical_empty_feed", source=config.id)
                    return FetchResult(content="", content_type="text/calendar", url=url)
                if not content.lstrip().upper().startswith("BEGIN:VCALENDAR"):
                    logger.warning(
                        "ical_not_ical_data",
                        source=config.id,
                        content_type=resp.headers.get("content-type", ""),
                        size=len(content),
                    )
                    return FetchResult(
                        content="",
                        url=url,
                        status_code=resp.status_code,
                        error="ical_parse_error: response is not valid iCal data",
                    )

                pages = [content]
                if _TEC_PRODID.search(content) and config.fetch.max_pages > 1:
                    content, pages = await self._tec_pages(client, url, content, config)

                logger.info(
                    "ical_fetch_ok",
                    source=config.id,
                    size=len(content),
                    pages=len(pages),
                )
                return FetchResult(
                    content=content,
                    content_type="text/calendar",
                    url=url,
                    pages=pages,
                )

        except (RobotsDisallowed, RobotsUnreachable, UnsafeUrlError, ResponseTooLargeError) as e:
            logger.warning("ical_fetch_refused", source=config.id, error=str(e))
            return FetchResult(content="", url=url, status_code=0, error=str(e))

        except Exception as e:
            error = f"{type(e).__name__}: {e}"
            logger.error("ical_fetch_error", source=config.id, error=error)
            status = getattr(getattr(e, "response", None), "status_code", 0) or 0
            return FetchResult(content="", url=url, status_code=status, error=error)

    async def _tec_pages(
        self, client: httpx.AsyncClient, url: str, first: str, config: SourceConfig,
    ) -> tuple[str, list[str]]:
        """Page through a The Events Calendar feed; the merged feed and the raw pages.

        A first page that icalendar cannot read is returned as it came, so the
        extractor reports the parse error as before.
        """
        try:
            merged = Calendar.from_ical(first)
        except ValueError:
            return first, [first]
        events = list(merged.walk("VEVENT"))
        seen = {_event_key(e) for e in events}
        pages = [first]
        page_events = events
        window: date | None = None
        while len(pages) < config.fetch.max_pages and len(page_events) >= TEC_FEED_PAGE_SIZE:
            days = [d for d in map(_start_day, page_events) if d is not None]
            if not days or (window is not None and max(days) <= window):
                break  # a full page on one day: the next window would be the same
            window = max(days)
            next_url = _with_date(url, window)
            try:
                text = (await self._get(client, next_url, config.fetch.headers)).text.lstrip("\ufeff")
                page_events = list(Calendar.from_ical(text).walk("VEVENT")) if text.strip() else []
            except (
                httpx.HTTPError,
                RobotsDisallowed,
                RobotsUnreachable,
                UnsafeUrlError,
                ResponseTooLargeError,
                ValueError,
                AttributeError,
                TypeError,
                KeyError,
                IndexError,
            ) as e:
                logger.warning(
                    "ical_page_stopped", source=config.id, url=next_url,
                    error=f"{type(e).__name__}: {str(e)[:200]}",
                )
                break
            new = [e for e in page_events if _event_key(e) not in seen]
            if not new:
                break
            pages.append(text)
            for component in new:
                seen.add(_event_key(component))
                merged.add_component(component)
        if len(pages) == 1:
            return first, pages
        return merged.to_ical().decode(), pages

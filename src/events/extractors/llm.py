"""LLM-based extractor — sends HTML to Claude and gets structured events back."""

from __future__ import annotations

import json
import structlog

from anthropic import AnthropicError, AsyncAnthropic
from anthropic.types import Message

from events.config import NO_EFFORT_MODEL_PREFIXES, llm_effort, llm_max_tokens, llm_model
from events.models import RawEvent, SourceConfig
from events.fetchers.base import FetchResult
from events.extractors.html_clean import DATE_RE as _DATE_RE, build_date_re, clean_html

logger = structlog.get_logger()

# The extraction prompt — this is the core of the LLM approach.
# It must be strict about output format and flexible about input.
SYSTEM_PROMPT = """\
You are an event extraction engine. You receive HTML content from a website \
and extract structured event data.

RULES:
- Extract ONLY actual events (camps, courses, workshops, competitions, classes, seminars, \
  meetups, performances, exhibitions).
- Do NOT extract news articles, blog posts, general announcements, or product listings \
  unless they describe a specific event with a date.
- Dates should be in ISO 8601 format (YYYY-MM-DD). Times in HH:MM (24h).
- If a date range is given (e.g. "15.-17.6.2026"), set start_date and end_date separately.
- Prices in euros. If "free" or "maksuton", set price to "0".
- Use local city names as given on the page.
- Only extract FUTURE events (today or later). Skip past events entirely.
- Output valid JSON only. No markdown, no explanation, no preamble.

OUTPUT FORMAT — a JSON array of objects:
[
  {
    "title": "Event name",
    "description": "Brief description if available",
    "start_date": "2026-06-15",
    "end_date": "2026-06-17",
    "start_time": "10:00",
    "end_time": "16:00",
    "location_name": "Venue name",
    "address": "Street address",
    "city": "City",
    "price": "25€" or "0",
    "registration_url": "https://...",
    "categories": ["martial_arts", "fitness"],
    "age_group": "adults" or "kids" or "all" or null,
    "organizer": "Organization name",
    "image_url": "https://..."
  }
]

If no events are found, return an empty array: []
"""


class LlmError(Exception):
    """The LLM call failed or its answer could not be used.

    The message always starts with ``llm_error:`` so the health check files it
    under its own category. ``response`` is the answer when there was one (a
    refusal, a cut-off answer), so a caller can still count its tokens.
    """

    def __init__(self, message: str, response: Message | None = None):
        super().__init__(message)
        self.response = response


# Stop reasons that cut the answer short.
_CUT_OFF = ("max_tokens", "model_context_window_exceeded")


def response_text(response) -> str:
    """The answer's text: every text block joined, thinking blocks skipped."""
    return "".join(
        block.text for block in response.content if getattr(block, "type", None) == "text"
    )


def effort_kwargs(model: str, effort: str | None = None) -> dict:
    """`output_config` for a request: the effort (None: EVENTS_LLM_EFFORT), never
    for Haiku 4.5, which rejects the argument."""
    if effort is None:
        effort = llm_effort()
    if not effort or model.startswith(NO_EFFORT_MODEL_PREFIXES):
        return {}
    return {"output_config": {"effort": effort}}


def _describe(e: Exception) -> str:
    """`<error type>: <message>`, e.g. `authentication_error: Error code: 401 - ...`."""
    kind = getattr(e, "type", None) or type(e).__name__
    return f"{kind}: {str(e)[:200]}"


class LlmExtractor:
    """Extract events from HTML using Claude."""

    def __init__(
        self,
        model: str | None = None,
        max_tokens: int | None = None,
        max_html_chars: int = 40_000,
        effort: str | None = None,
    ):
        self.client = AsyncAnthropic()  # Uses ANTHROPIC_API_KEY env var
        self.model = model  # None: EVENTS_LLM_MODEL, read at each call
        self.effort = effort  # None: EVENTS_LLM_EFFORT, read at each call
        self.max_tokens = max_tokens  # None: EVENTS_LLM_MAX_TOKENS, read at each call
        self.max_html_chars = max_html_chars

    async def extract(
        self,
        fetch_result: FetchResult,
        config: SourceConfig,
    ) -> list[RawEvent]:
        if not fetch_result.ok:
            return []

        # Count dates on the full page before any scoping
        date_re = build_date_re(config.location.country) if config.location.country else _DATE_RE
        full_date_count = len(date_re.findall(fetch_result.content))

        # Pre-process: strip noise, scope to dated elements
        cleaned = clean_html(
            fetch_result.content,
            config.extract.css_selector,
            country_id=config.location.country,
        )

        # Truncate if too large
        if len(cleaned) > self.max_html_chars:
            logger.debug("html_truncated", source=config.id, original=len(cleaned), limit=self.max_html_chars)
            cleaned = cleaned[:self.max_html_chars]

        # Extract from scoped content
        events = await self._call_llm(cleaned, config)

        # Self-healing: detect if scoping lost events
        # If the page had many dates but we found few events, re-run without scoping
        if full_date_count >= 5 and len(events) <= 1:
            unscoped = clean_html(fetch_result.content, config.extract.css_selector, scope_to_dates=False)
            if len(unscoped) > len(cleaned) * 1.5:  # Only retry if meaningfully more content
                if len(unscoped) > self.max_html_chars:
                    unscoped = unscoped[:self.max_html_chars]
                logger.info(
                    "llm_scoping_retry",
                    source=config.id,
                    scoped_events=len(events),
                    full_dates=full_date_count,
                    scoped_chars=len(cleaned),
                    unscoped_chars=len(unscoped),
                )
                try:
                    retry_events = await self._call_llm(unscoped, config)
                except LlmError as e:
                    # The retry is optional: keep what the first call found.
                    logger.warning("llm_scoping_retry_failed", source=config.id, error=str(e))
                    return events
                if len(retry_events) > len(events):
                    logger.info(
                        "llm_scoping_healed",
                        source=config.id,
                        scoped_events=len(events),
                        unscoped_events=len(retry_events),
                    )
                    return retry_events

        return events

    async def _call_llm(self, cleaned_html: str, config: SourceConfig) -> list[RawEvent]:
        """Send cleaned HTML to Claude and parse the response into RawEvents."""
        events, _ = await self.call(cleaned_html, config)
        return events

    def _user_prompt(self, cleaned_html: str, config: SourceConfig) -> str:
        from datetime import date

        user_prompt = f"Extract all FUTURE events (from {date.today().isoformat()} onwards) from this page.\n"
        if config.extract.hint:
            user_prompt += f"ADDITIONAL INSTRUCTIONS: {config.extract.hint}\n"
        user_prompt += f"SOURCE URL: {config.url}\n"
        user_prompt += f"DEFAULT CITY (if not specified on page): {config.location.default_city or 'unknown'}\n"

        # Add country context so the LLM understands locale-specific dates and terms
        country_id = config.location.country
        if country_id:
            try:
                from events.country import load_country
                country = load_country(country_id)
                user_prompt += f"COUNTRY: {country.name}\n"
                if country.months:
                    sample = list(country.months.keys())[:12]
                    user_prompt += f"LOCAL MONTH NAMES: {', '.join(sample)}\n"
            except Exception:
                pass

        user_prompt += f"\n---HTML CONTENT---\n{cleaned_html}\n---END---"
        return user_prompt

    async def call(self, cleaned_html: str, config: SourceConfig) -> tuple[list[RawEvent], Message]:
        """One extraction call: the events and the raw response.

        Raises LlmError when the call fails, is refused, or is cut off before
        any complete event, and when EVENTS_LLM_MAX_TOKENS is above the model's
        output limit. Passing faults (connection errors, 408, 409, 429, 5xx)
        are retried with backoff by the SDK client itself (`max_retries`, 2 by
        default) while the stream opens; an error event in the middle of the
        stream is not retried. Whatever still fails reaches here and raises at
        once. An answer that is not JSON, or not an array of objects, raises
        LlmError (`llm_error: unreadable answer ...`) unless it was cut off with
        complete events before the cut; only an answer of `[]` gives no events.

        The call streams: the SDK refuses a non-streaming call whose max_tokens
        could take over 10 minutes (above 21,333 tokens).
        """
        model = self.model or llm_model()
        user_prompt = self._user_prompt(cleaned_html, config)

        try:
            max_tokens = self.max_tokens or llm_max_tokens(model)
        except ValueError as e:
            # The setting is wrong, not the source.
            logger.error("llm_config_error", source=config.id, error=str(e))
            raise LlmError(f"llm_error: {e}") from e

        try:
            async with self.client.messages.stream(
                model=model,
                max_tokens=max_tokens,
                system=SYSTEM_PROMPT,
                messages=[{"role": "user", "content": user_prompt}],
                **effort_kwargs(model, self.effort),
            ) as stream:
                response = await stream.get_final_message()
        except AnthropicError as e:
            logger.error("llm_extract_error", source=config.id, error=str(e))
            raise LlmError(f"llm_error: {_describe(e)}") from e

        stop_reason = response.stop_reason
        if stop_reason == "refusal":
            details = getattr(response, "stop_details", None)
            category = getattr(details, "category", None)
            raise LlmError(f"llm_error: refusal (category {category})", response)

        text = response_text(response).strip()
        cut_off = stop_reason in _CUT_OFF
        if cut_off:
            logger.warning("llm_stop_reason", source=config.id, stop_reason=stop_reason, chars=len(text))
            if not text:
                raise LlmError(f"llm_error: {stop_reason} before any answer text", response)

        try:
            events_data = self._parse_json_response(text)
        except json.JSONDecodeError as e:
            logger.error("llm_json_error", source=config.id, error=str(e), raw_text=text[:200] if text else "empty")
            if not cut_off:
                # Not "no events": the page was not read. As an error the run
                # fails and the page hash is cleared, so the page is read again.
                raise LlmError(f"llm_error: unreadable answer: {str(e)[:100]}", response) from e
            events_data = []
        if not all(isinstance(item, dict) for item in events_data):
            logger.error("llm_json_error", source=config.id, error="not an array of objects", raw_text=text[:200])
            raise LlmError("llm_error: unreadable answer: not an array of objects", response)

        events = []
        for item in events_data:
            try:
                event = RawEvent(**item, source_url=config.url)
                events.append(event)
            except Exception as e:
                logger.warning("event_parse_error", source=config.id, error=str(e), item=item)

        if cut_off and not events:
            # Cut off before one complete event: the page was not read, so it must
            # not pass as a page without events (its hash would then stay).
            raise LlmError(f"llm_error: {stop_reason} before any complete event", response)

        logger.info(
            "llm_extract_ok",
            source=config.id,
            model=model,
            events=len(events),
            stop_reason=stop_reason,
            tokens_in=response.usage.input_tokens,
            tokens_out=response.usage.output_tokens,
        )
        return events, response

    @staticmethod
    def _parse_json_response(text: str) -> list[dict]:
        """Parse LLM response text into a list of event dicts, handling common issues."""
        # Strip markdown code fences
        if text.startswith("```"):
            text = text.split("\n", 1)[1].rsplit("```", 1)[0]

        # Strip leading prose before the JSON array
        bracket_pos = text.find("[")
        if bracket_pos > 0:
            text = text[bracket_pos:]

        # Try parsing as-is
        try:
            data = json.loads(text)
            return data if isinstance(data, list) else [data]
        except json.JSONDecodeError:
            pass

        # Try fixing truncated JSON by closing open brackets
        fixed = text.rstrip()
        if not fixed.endswith("]"):
            # Find the last complete object (ending with })
            last_brace = fixed.rfind("}")
            if last_brace > 0:
                fixed = fixed[:last_brace + 1] + "]"
                try:
                    data = json.loads(fixed)
                    return data if isinstance(data, list) else [data]
                except json.JSONDecodeError:
                    pass

        # Give up — raise for the caller to handle
        raise json.JSONDecodeError("Could not parse LLM response as JSON", text[:100], 0)

    # HTML cleaning is now in events.extractors.html_clean (shared with adapter)

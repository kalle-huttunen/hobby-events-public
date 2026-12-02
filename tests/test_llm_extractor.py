"""Tests for the LLM extractor and the other Claude callers: answers read by
block type, failures raised as LlmError, model and effort from the environment."""

from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, MagicMock, patch

import httpx2
import pytest
from anthropic import (
    APIConnectionError,
    AsyncAnthropic,
    AuthenticationError,
    InternalServerError,
    RateLimitError,
)
from anthropic.types import Message, TextBlock, ThinkingBlock, Usage

from events.config import llm_max_tokens
from events.discovery.classifier import EventPageClassifier
from events.discovery.models import SeedSource, URLCandidate
from events.discovery.orchestrator import DiscoveryOrchestrator
from events.extractors.llm import LlmError, LlmExtractor, response_text
from events.extractors.quality import QualityGate
from events.extractors.smart import SmartExtractor
from events.fetchers.base import FetchResult
from events.healing.detector import HEALABLE_CATEGORIES
from events.maintenance import categorize_error
from events.models import ExtractMethod, SourceConfig

PAGE = "<html><body><article><h2>Kesäleiri</h2><p>15.7.2026 klo 10</p></article></body></html>"
ONE_EVENT = '[{"title": "Kesäleiri", "start_date": "2026-07-15"}]'

# Five dated articles plus a long undated block: the scoped text is much shorter
# than the unscoped one, so a scoped answer with one event triggers the retry.
_ARTICLES = "".join(
    f"<article><h2>Tapahtuma {i}</h2><p>{i}.7.2026 klo 18 " + "kuvaus " * 20 + "</p></article>"
    for i in range(1, 6)
)
_FILLER = "<div><p>" + "Seuran historia ja yleistä tietoa. " * 100 + "</p></div>"
MANY_DATES_PAGE = f"<html><body>{_ARTICLES}{_FILLER}</body></html>"

_MODEL_VARS = (
    "EVENTS_LLM_MODEL", "EVENTS_CLASSIFIER_MODEL", "EVENTS_LLM_EFFORT", "EVENTS_LLM_MAX_TOKENS",
)


@pytest.fixture(autouse=True)
def no_model_settings(monkeypatch):
    """Defaults apply unless a test sets a variable (a local .env may set them)."""
    for name in _MODEL_VARS:
        monkeypatch.delenv(name, raising=False)


def text(value: str) -> TextBlock:
    return TextBlock(type="text", text=value)


def thinking() -> ThinkingBlock:
    return ThinkingBlock(type="thinking", thinking="", signature="sig")


def message(*blocks, stop_reason: str = "end_turn") -> Message:
    return Message(
        id="msg_test",
        type="message",
        role="assistant",
        model="claude-haiku-5-5",
        content=list(blocks),
        stop_reason=stop_reason,
        usage=Usage(input_tokens=100, output_tokens=20),
    )


def auth_error() -> AuthenticationError:
    request = httpx2.Request("POST", "https://api.anthropic.com/v1/messages")
    body = {"type": "error", "error": {"type": "authentication_error", "message": "invalid x-api-key"}}
    return AuthenticationError(
        "Error code: 401 - invalid x-api-key",
        response=httpx2.Response(401, request=request),
        body=body,
    )


def _request() -> httpx2.Request:
    return httpx2.Request("POST", "https://api.anthropic.com/v1/messages")


def rate_limit_error() -> RateLimitError:
    body = {"type": "error", "error": {"type": "rate_limit_error", "message": "slow down"}}
    return RateLimitError(
        "Error code: 429 - slow down", response=httpx2.Response(429, request=_request()), body=body,
    )


def overloaded_error() -> InternalServerError:
    body = {"type": "error", "error": {"type": "overloaded_error", "message": "Overloaded"}}
    return InternalServerError(
        "Error code: 529 - Overloaded", response=httpx2.Response(529, request=_request()), body=body,
    )


def connection_error() -> APIConnectionError:
    return APIConnectionError(request=_request())


@pytest.fixture
def no_sleep(monkeypatch):
    """asyncio.sleep replaced by a mock, so a retry pause would be seen, not waited."""
    fake = AsyncMock()
    monkeypatch.setattr(asyncio, "sleep", fake)
    return fake


class StreamingMessages:
    """`messages` of the client with only `stream`, so a non-streaming call fails.

    Each stream's final message comes from the AsyncMock `answer`, called with
    the request's arguments; its side_effect raises when the stream is opened,
    where the SDK raises an HTTP error.
    """

    def __init__(self, answer: AsyncMock):
        self.answer = answer

    def stream(self, **kwargs):
        answer = self.answer

        @asynccontextmanager
        async def manager():
            final = await answer(**kwargs)
            opened = MagicMock()
            opened.get_final_message = AsyncMock(return_value=final)
            yield opened

        return manager()


@pytest.fixture
def client():
    """The AsyncAnthropic client the extractor builds, with messages.stream mocked."""
    fake = MagicMock()
    fake.messages = StreamingMessages(AsyncMock(return_value=message(text("[]"))))
    with patch("events.extractors.llm.AsyncAnthropic", return_value=fake):
        yield fake


@pytest.fixture
def config() -> SourceConfig:
    return SourceConfig(
        id="club",
        name="Club",
        url="https://club.example/events",
        fetch={"method": "http"},
        extract={"method": "llm"},
        location={"default_city": "Kuopio", "geocode": False},
    )


def fetched(content: str = PAGE) -> FetchResult:
    return FetchResult(content=content, url="https://club.example/events")


def sent(client, call: int = -1) -> dict:
    return client.messages.answer.await_args_list[call].kwargs


# ---------------------------------------------------------------------------
# Reading the answer
# ---------------------------------------------------------------------------

def test_response_text_skips_thinking_blocks():
    response = message(thinking(), text("[{\"title\": "), text("\"A\"}]"))
    assert response_text(response) == '[{"title": "A"}]'


@pytest.mark.asyncio
async def test_extract_reads_events_after_a_thinking_block(client, config):
    client.messages.answer.return_value = message(thinking(), text(ONE_EVENT))
    events = await LlmExtractor().extract(fetched(), config)
    assert [e.title for e in events] == ["Kesäleiri"]


@pytest.mark.asyncio
async def test_event_with_null_categories_is_kept(client, config):
    answer = '[{"title": "Kesäleiri", "start_date": "2026-07-15", "categories": null}]'
    client.messages.answer.return_value = message(text(answer))
    events = await LlmExtractor().extract(fetched(), config)
    assert [(e.title, e.categories) for e in events] == [("Kesäleiri", [])]


@pytest.mark.asyncio
async def test_max_tokens_answer_keeps_complete_objects(client, config):
    cut = (
        '[{"title": "A", "start_date": "2026-07-01"}, '
        '{"title": "B", "start_date": "2026-07-02"}, '
        '{"title": "C", "start_da'
    )
    client.messages.answer.return_value = message(thinking(), text(cut), stop_reason="max_tokens")
    events = await LlmExtractor().extract(fetched(), config)
    assert [e.title for e in events] == ["A", "B"]


@pytest.mark.asyncio
async def test_max_tokens_without_any_text_raises_llm_error(client, config):
    client.messages.answer.return_value = message(thinking(), stop_reason="max_tokens")
    with pytest.raises(LlmError) as info:
        await LlmExtractor().extract(fetched(), config)
    assert str(info.value).startswith("llm_error:")


@pytest.mark.asyncio
@pytest.mark.parametrize("stop_reason", ["max_tokens", "model_context_window_exceeded"])
async def test_cut_off_answer_without_a_complete_object_raises_llm_error(client, config, stop_reason):
    cut = '[{"title": "A", "start_da'
    client.messages.answer.return_value = message(text(cut), stop_reason=stop_reason)
    with pytest.raises(LlmError) as info:
        await LlmExtractor().extract(fetched(), config)
    assert str(info.value).startswith("llm_error:")
    assert stop_reason in str(info.value)


@pytest.mark.asyncio
async def test_context_window_cut_off_keeps_complete_objects(client, config):
    cut = '[{"title": "A", "start_date": "2026-07-01"}, {"title": "B", "start_da'
    client.messages.answer.return_value = message(
        text(cut), stop_reason="model_context_window_exceeded",
    )
    events = await LlmExtractor().extract(fetched(), config)
    assert [e.title for e in events] == ["A"]


@pytest.mark.asyncio
@pytest.mark.parametrize("answer", [
    "Sivulla ei ole tapahtumia.",          # prose, not JSON
    '"no events"',                         # JSON, but not an array of objects
    '["Kesäleiri 15.7."]',                 # an array, but of strings
])
async def test_unreadable_answer_is_an_llm_error_not_an_empty_page(client, config, answer):
    # Read as "no events", the page hash would stay and the page would not be
    # extracted again until it changes: events lost without an error.
    client.messages.answer.return_value = message(text(answer))
    with pytest.raises(LlmError) as info:
        await LlmExtractor().extract(fetched(), config)
    assert str(info.value).startswith("llm_error: unreadable answer")
    assert info.value.response is not None  # tokens can still be counted


def test_unreadable_answer_is_its_own_category_and_switches_off_after_three():
    # "llm" (API or key failures) never switches a source off; a page the model
    # keeps answering badly must, or it costs a paid call on every run.
    from events.maintenance import _KEEP_ENABLED_CATEGORIES

    category = categorize_error("llm_error: unreadable answer: Expecting value")
    assert category == "llm_answer"
    assert category not in _KEEP_ENABLED_CATEGORIES
    assert categorize_error("llm_error: authentication_error: invalid x-api-key") == "llm"


@pytest.mark.asyncio
async def test_empty_array_answer_is_no_events_and_no_error(client, config):
    client.messages.answer.return_value = message(thinking(), text("[]"))
    assert await LlmExtractor().extract(fetched(), config) == []


# ---------------------------------------------------------------------------
# Failures are errors, not "no events"
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_authentication_error_raises_llm_error(client, config):
    client.messages.answer.side_effect = auth_error()
    with pytest.raises(LlmError) as info:
        await LlmExtractor().extract(fetched(), config)
    assert str(info.value).startswith("llm_error:")
    assert "authentication_error" in str(info.value)
    assert client.messages.answer.await_count == 1   # not retried


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error", "described"),
    [
        (rate_limit_error, "llm_error: rate_limit_error: Error code: 429"),
        (overloaded_error, "llm_error: overloaded_error: Error code: 529"),
        (connection_error, "llm_error: APIConnectionError: Connection error."),
    ],
)
async def test_passing_api_fault_raises_at_once_without_retries_of_its_own(
    client, config, no_sleep, error, described,
):
    # The SDK client already retries these with backoff; the extractor adds no layer.
    client.messages.answer.side_effect = error()
    with pytest.raises(LlmError) as info:
        await LlmExtractor().extract(fetched(), config)
    assert str(info.value).startswith(described)
    assert client.messages.answer.await_count == 1
    no_sleep.assert_not_awaited()


@pytest.mark.asyncio
async def test_refusal_raises_llm_error(client, config):
    client.messages.answer.return_value = message(stop_reason="refusal")
    with pytest.raises(LlmError) as info:
        await LlmExtractor().extract(fetched(), config)
    assert str(info.value).startswith("llm_error:")


@pytest.mark.asyncio
async def test_failed_scoping_retry_keeps_first_result(client, config):
    client.messages.answer.side_effect = [message(text(ONE_EVENT)), auth_error()]
    events = await LlmExtractor().extract(fetched(MANY_DATES_PAGE), config)
    assert [e.title for e in events] == ["Kesäleiri"]
    assert client.messages.answer.await_count == 2   # the retry did run and fail


@pytest.mark.asyncio
async def test_smart_extractor_lets_llm_error_through(config):
    llm = MagicMock()
    llm.extract = AsyncMock(side_effect=LlmError("llm_error: authentication_error"))
    smart = SmartExtractor(extractors={ExtractMethod.LLM: llm}, quality_gate=QualityGate())
    with pytest.raises(LlmError):
        await smart.extract(fetched(), config)


def test_llm_errors_are_their_own_category():
    assert categorize_error("llm_error: authentication_error") == "llm" and "llm" not in HEALABLE_CATEGORIES


# ---------------------------------------------------------------------------
# Model and effort from the environment
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_default_model_is_haiku_5_5(client, config):
    await LlmExtractor().extract(fetched(), config)
    assert sent(client)["model"] == "claude-haiku-5-5"


@pytest.mark.asyncio
async def test_model_is_read_from_environment_at_call_time(client, config, monkeypatch):
    extractor = LlmExtractor()
    monkeypatch.setenv("EVENTS_LLM_MODEL", "claude-haiku-4-5-20251001")
    await extractor.extract(fetched(), config)
    assert sent(client)["model"] == "claude-haiku-4-5-20251001"


@pytest.mark.asyncio
async def test_effort_is_sent_only_when_configured(client, config, monkeypatch):
    extractor = LlmExtractor()
    await extractor.extract(fetched(), config)
    assert sent(client)["output_config"] == {"effort": "low"}

    monkeypatch.setenv("EVENTS_LLM_EFFORT", "")
    await extractor.extract(fetched(), config)
    assert "output_config" not in sent(client)


@pytest.mark.asyncio
async def test_answer_limit_leaves_room_for_thinking_and_many_events(client, config):
    # 8,192 cut off a page of 33 events once Haiku 5.5 thought before answering;
    # 54 events took 14,448 tokens. The call streams, so the SDK's non-streaming
    # cap of 21,333 no longer applies, and the default fits Haiku 4.5 as well.
    await LlmExtractor().extract(fetched(), config)
    assert 21_333 < sent(client)["max_tokens"] <= 64_000


@pytest.mark.asyncio
async def test_answer_limit_is_read_from_environment_at_call_time(client, config, monkeypatch):
    extractor = LlmExtractor()
    monkeypatch.setenv("EVENTS_LLM_MAX_TOKENS", "12000")
    await extractor.extract(fetched(), config)
    assert sent(client)["max_tokens"] == 12000
    await LlmExtractor(max_tokens=2000).extract(fetched(), config)
    assert sent(client)["max_tokens"] == 2000


@pytest.mark.parametrize(
    ("model", "limit"),
    [("claude-haiku-5-5", 128_000), ("claude-haiku-4-5-20251001", 64_000), ("claude-sonnet-5-5", 128_000)],
)
def test_answer_limit_is_bounded_by_the_models_output_limit(monkeypatch, model, limit):
    monkeypatch.setenv("EVENTS_LLM_MODEL", model)
    monkeypatch.setenv("EVENTS_LLM_MAX_TOKENS", str(limit))
    assert llm_max_tokens() == limit
    monkeypatch.setenv("EVENTS_LLM_MAX_TOKENS", str(limit + 1))
    with pytest.raises(ValueError, match=f"EVENTS_LLM_MAX_TOKENS.*{limit}"):
        llm_max_tokens()
    monkeypatch.setenv("EVENTS_LLM_MAX_TOKENS", "0")
    with pytest.raises(ValueError, match="EVENTS_LLM_MAX_TOKENS"):
        llm_max_tokens()


@pytest.mark.asyncio
async def test_answer_limit_above_the_model_limit_is_an_llm_error(client, config, monkeypatch):
    monkeypatch.setenv("EVENTS_LLM_MODEL", "claude-haiku-4-5-20251001")
    monkeypatch.setenv("EVENTS_LLM_MAX_TOKENS", "100000")
    with pytest.raises(LlmError) as info:
        await LlmExtractor().extract(fetched(), config)
    # The setting is wrong, not the source: never healed, never switched off.
    assert categorize_error(str(info.value)) == "llm"
    assert "EVENTS_LLM_MAX_TOKENS" in str(info.value)
    client.messages.answer.assert_not_awaited()


def _sse(*events: dict) -> bytes:
    return b"".join(
        f"event: {e['type']}\ndata: {json.dumps(e)}\n\n".encode() for e in events
    )


def _streamed_answer(answer: str) -> bytes:
    start = {
        "id": "msg_test", "type": "message", "role": "assistant", "model": "claude-haiku-5-5",
        "content": [], "stop_reason": None, "stop_sequence": None,
        "usage": {"input_tokens": 100, "output_tokens": 1},
    }
    return _sse(
        {"type": "message_start", "message": start},
        {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
        {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": answer}},
        {"type": "content_block_stop", "index": 0},
        {"type": "message_delta", "delta": {"stop_reason": "end_turn", "stop_sequence": None},
         "usage": {"output_tokens": 30000}},
        {"type": "message_stop"},
    )


def _sdk_client(body: bytes, requests: list[dict]) -> AsyncAnthropic:
    """The real SDK client; its HTTP transport answers every request with `body`."""
    def handle(request: httpx2.Request) -> httpx2.Response:
        requests.append(json.loads(request.content))
        return httpx2.Response(200, headers={"content-type": "text/event-stream"}, content=body)

    return AsyncAnthropic(
        api_key="test", max_retries=0,
        http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(handle)),
    )


@pytest.mark.asyncio
async def test_answer_limit_above_the_sdk_non_streaming_cap_goes_through_the_sdk(config, monkeypatch):
    # Without streaming the SDK raised ValueError above 21,333 tokens.
    monkeypatch.setenv("EVENTS_LLM_MAX_TOKENS", "64000")
    requests: list[dict] = []
    sdk = _sdk_client(_streamed_answer(ONE_EVENT), requests)
    with patch("events.extractors.llm.AsyncAnthropic", return_value=sdk):
        events = await LlmExtractor().extract(fetched(), config)
    assert [e.title for e in events] == ["Kesäleiri"]
    assert requests[0]["stream"] is True and requests[0]["max_tokens"] == 64000


@pytest.mark.asyncio
async def test_error_in_the_middle_of_the_stream_is_an_llm_error(config):
    overloaded = {"type": "error", "error": {"type": "overloaded_error", "message": "Overloaded"}}
    body = _streamed_answer(ONE_EVENT).split(b"event: content_block_delta")[0] + _sse(overloaded)
    sdk = _sdk_client(body, [])
    with patch("events.extractors.llm.AsyncAnthropic", return_value=sdk), pytest.raises(LlmError) as info:
        await LlmExtractor().extract(fetched(), config)
    assert str(info.value).startswith("llm_error: overloaded_error")


@pytest.mark.asyncio
async def test_haiku_4_5_never_gets_the_effort_argument(client, config, monkeypatch):
    monkeypatch.setenv("EVENTS_LLM_MODEL", "claude-haiku-4-5-20251001")
    monkeypatch.setenv("EVENTS_LLM_EFFORT", "medium")
    await LlmExtractor().extract(fetched(), config)
    assert "output_config" not in sent(client)


@pytest.mark.asyncio
async def test_classifier_leaves_room_for_thinking():
    fake = MagicMock()
    fake.messages.create = AsyncMock(
        return_value=message(thinking(), text('{"has_events": true, "confidence": 0.9}'))
    )
    with patch("events.discovery.classifier.AsyncAnthropic", return_value=fake):
        classifier = EventPageClassifier()
        result = await classifier._llm_classify(
            URLCandidate(url="https://club.example/", seed_source=SeedSource.MANUAL),
            "URL: https://club.example/\nHeadings: Tapahtumat",
            [],
        )
    kwargs = fake.messages.create.await_args.kwargs
    assert kwargs["max_tokens"] >= 2000
    assert kwargs["model"] == "claude-haiku-5-5"
    assert result.has_events is True   # read from the text block after the thinking block


@pytest.mark.asyncio
async def test_orchestrator_passes_a_concrete_model_to_the_onboarder(monkeypatch, tmp_path):
    with patch("events.discovery.classifier.AsyncAnthropic", return_value=MagicMock()):
        orch = DiscoveryOrchestrator(
            config_dir=tmp_path / "sources", state_file=tmp_path / "state.json",
        )
    assert orch.onboarder.extractor_model == "claude-haiku-5-5"
    assert orch.classifier.model == "claude-haiku-5-5"

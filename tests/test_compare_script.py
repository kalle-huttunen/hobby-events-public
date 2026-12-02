"""Tests for scripts/compare_llm_models.py: prices, summaries, agreement counts and
token counting of failed calls. Fake data only: no network, no Anthropic call."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from types import SimpleNamespace

import pytest
import structlog

from events.extractors.llm import LlmError

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "compare_llm_models.py"


@pytest.fixture(scope="module")
def compare():
    """The script loaded by path; the logging set-up it does on import is undone."""
    saved = structlog.get_config()
    spec = importlib.util.spec_from_file_location("compare_llm_models", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    try:
        spec.loader.exec_module(module)
    finally:
        structlog.configure(**saved)
    return module


def entry(events=(), tokens_in=0, tokens_out=0, seconds=1.0, error=None) -> dict:
    return {
        "events": [list(e) for e in events],
        "tokens_in": tokens_in,
        "tokens_out": tokens_out,
        "seconds": seconds,
        "error": error,
    }


# ---------------------------------------------------------------------------
# price_of
# ---------------------------------------------------------------------------

def test_price_of_matches_the_model_id_by_prefix(compare):
    assert compare.price_of("claude-haiku-4-5-20251001") == (1.00, 5.00)
    assert compare.price_of("claude-haiku-5-5") == (0.10, 0.50)
    assert compare.price_of("claude-opus-4-1") is None


def test_price_of_prefers_the_longest_prefix(compare, monkeypatch):
    monkeypatch.setattr(compare, "PRICES", {"claude-haiku": (9.0, 9.0), "claude-haiku-5-5": (0.10, 0.50)})
    assert compare.price_of("claude-haiku-5-5") == (0.10, 0.50)
    assert compare.price_of("claude-haiku-4-5") == (9.0, 9.0)


# ---------------------------------------------------------------------------
# summarize
# ---------------------------------------------------------------------------

def test_summarize_counts_tokens_cost_and_failures(compare):
    results = {
        "a": entry([("Leiri", "2026-07-01"), ("Kurssi", "2026-07-02")], 1000, 200, seconds=2.0),
        "b": entry([], 500, 100, seconds=4.0),
        "c": entry([], 300, 0, seconds=30.0, error="llm_error: max_tokens before any answer text"),
    }
    s = compare.summarize("claude-haiku-5-5", results)
    assert (s["calls"], s["failed"], s["sources_with_events"], s["events"]) == (3, 1, 1, 2)
    assert (s["tokens_in"], s["tokens_out"]) == (1800, 300)
    assert s["cost_usd"] == pytest.approx(0.00033)   # 1800 * 0.10 + 300 * 0.50 per million
    assert s["mean_seconds"] == 3.0                  # over the two successful calls only


def test_summarize_without_a_successful_call_has_no_mean_seconds(compare):
    results = {"a": entry(seconds=5.0, error="llm_error: APIConnectionError: Connection error.")}
    s = compare.summarize("claude-haiku-5-5", results)
    assert s["failed"] == 1
    assert s["mean_seconds"] is None


def test_summarize_of_an_unpriced_model_has_no_cost(compare):
    s = compare.summarize("claude-unknown-1", {"a": entry([], 100, 10)})
    assert s["cost_usd"] is None and s["cost_per_source_usd"] is None


# ---------------------------------------------------------------------------
# agreement
# ---------------------------------------------------------------------------

def test_agreement_counts_exact_and_fuzzy_and_leaves_out_failed_calls(compare):
    base = {
        "s1": entry([
            ("Kesäleiri", "2026-07-15"),
            ("Syksyn alkeiskurssi aikuisille", "2026-09-01"),
            ("Joulunäyttely", "2026-12-05"),
        ]),
        "s2": entry([("Talvileiri", "2027-01-10")]),
        "s3": entry([("Kevätkonsertti", "2027-04-20")]),            # the other model's call failed
        "s4": entry(error="llm_error: refusal (category None)"),     # the base model's call failed
        "s5": entry([]),
    }
    other = {
        "s1": entry([
            (" kesäleiri ", "2026-07-15"),                              # exact after lowercasing and trimming
            ("Syksyn alkeiskurssi aikuisille ja nuorille", "2026-09-01"),  # fuzzy only (Jaccard 0.75)
            ("Joulunäyttely", "2026-12-06"),                            # other date: no match
        ]),
        "s2": entry([]),
        "s3": entry(error="llm_error: overloaded_error: Error code: 529"),
        "s4": entry([("Jotain", "2027-02-02")]),
        "s5": entry([("Uusi tapahtuma", "2027-03-03")]),
    }
    a = compare.agreement(base, other)
    assert (a["base_events"], a["exact"], a["fuzzy"]) == (4, 1, 2)
    assert (a["exact_pct"], a["fuzzy_pct"]) == (25.0, 50.0)
    assert a["sources_only_base"] == ["s2"]
    assert a["sources_only_other"] == ["s5"]
    assert a["sources_left_out"] == ["s3", "s4"]


# ---------------------------------------------------------------------------
# run_model: tokens of a failed call
# ---------------------------------------------------------------------------

def _response(tokens_in: int, tokens_out: int) -> SimpleNamespace:
    return SimpleNamespace(usage=SimpleNamespace(input_tokens=tokens_in, output_tokens=tokens_out))


class FakeExtractor:
    """Stands in for LlmExtractor: one answer per source id, no network."""

    def __init__(self, model=None, effort=None):
        self.model, self.effort = model, effort

    async def call(self, cleaned, config):
        if config.id == "ok":
            return [SimpleNamespace(title="Leiri", start_date="2026-07-01")], _response(1000, 50)
        if config.id == "refused":
            raise LlmError("llm_error: refusal (category None)", _response(400, 30))
        raise LlmError("llm_error: APIConnectionError: Connection error.")


@pytest.mark.asyncio
async def test_run_model_counts_tokens_of_a_failed_call_that_has_a_response(compare, monkeypatch):
    monkeypatch.setattr(compare, "LlmExtractor", FakeExtractor)
    configs = [SimpleNamespace(id=sid) for sid in ("ok", "refused", "down", "unfetched")]
    pages = {sid: {"cleaned": "<p>x</p>"} for sid in ("ok", "refused", "down")}
    pages["unfetched"] = {"error": "HTTP 404"}

    results = await compare.run_model("claude-haiku-5-5:low", configs, pages)

    assert set(results) == {"ok", "refused", "down"}
    assert (results["ok"]["tokens_in"], results["ok"]["tokens_out"]) == (1000, 50)
    assert results["ok"]["events"] == [["Leiri", "2026-07-01"]] and results["ok"]["error"] is None
    assert (results["refused"]["tokens_in"], results["refused"]["tokens_out"]) == (400, 30)
    assert results["refused"]["error"].startswith("llm_error: refusal")
    assert (results["down"]["tokens_in"], results["down"]["tokens_out"]) == (0, 0)
    assert results["down"]["error"].startswith("llm_error: APIConnectionError")

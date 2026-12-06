"""Compare Claude models and effort levels on the same live pages.

    .venv/bin/python scripts/compare_llm_models.py --sample 40 --seed 20261129 \\
        --models claude-haiku-4-5-20251001 claude-haiku-5-5:low claude-haiku-5-5:medium \\
        --out /tmp/compare.json

Picks a random sample of enabled sources with fetch method `http` and extract
method `llm` or `smart`, fetches each page once through the request gate, cleans
it as LlmExtractor does (scoped to dated elements, truncated), and sends the same
text to every listed model in one extraction call each. The extractor's optional
second, unscoped call is not made, so every model sees exactly the same input.
A model without `:<effort>` is called without an effort argument.

Prints per model: failed calls, sources with events, events, tokens (a failed
call that still got an answer counts its tokens), cost and mean seconds of the
successful calls; and for every model after the first, how many of the first
model's events it found too (exact and fuzzy), leaving out the sources where
either call failed. Writes everything, per source, to --out. This makes live
Claude calls and costs money.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import random
import time
from pathlib import Path

import httpx
import structlog
import yaml

from events.config import user_agent
from events.extractors.html_clean import clean_html
from events.extractors.llm import LlmError, LlmExtractor
from events.fetchers.gate import RobotsDisallowed, RobotsUnreachable, gate
from events.fetchers.http import DEFAULT_HEADERS
from events.models import ExtractMethod, FetchMethod, SourceConfig
from events.pipeline.dedup import Deduplicator

structlog.configure(wrapper_class=structlog.make_filtering_bound_logger(30))  # warnings and up

# USD per million tokens (input, output), first-party API, prompts up to 100K tokens.
# Matched by prefix of the model id. Checked 2026-11-29.
PRICES: dict[str, tuple[float, float]] = {
    "claude-haiku-5-5": (0.10, 0.50),
    "claude-haiku-4-5": (1.00, 5.00),
}

FUZZY_THRESHOLD = Deduplicator().fuzzy_threshold  # the deduplicator's title threshold (0.6)


def price_of(model: str) -> tuple[float, float] | None:
    matches = [key for key in PRICES if model.startswith(key)]
    return PRICES[max(matches, key=len)] if matches else None


def parse_spec(spec: str) -> tuple[str, str]:
    """`model[:effort]` -> (model, effort); effort is "" when not given."""
    model, _, effort = spec.partition(":")
    return model, effort


def load_sample(config_dir: Path, size: int, seed: int | None) -> list[SourceConfig]:
    candidates = []
    for path in sorted(config_dir.glob("*.yaml")):
        config = SourceConfig(**yaml.safe_load(path.read_text()))
        if (
            config.enabled
            and config.fetch.method == FetchMethod.HTTP
            and config.extract.method in (ExtractMethod.LLM, ExtractMethod.SMART)
        ):
            candidates.append(config)
    return random.Random(seed).sample(candidates, min(size, len(candidates)))


async def fetch_pages(configs: list[SourceConfig], max_chars: int) -> dict[str, dict]:
    """source id -> {"url", "cleaned" or "error"}; one gated request per page."""
    pages: dict[str, dict] = {}
    async with httpx.AsyncClient(timeout=30.0, follow_redirects=True) as client:
        for config in configs:
            headers = {"User-Agent": user_agent(), **DEFAULT_HEADERS, **config.fetch.headers}
            entry: dict = {"url": config.url}
            try:
                resp = await gate.get(client, config.url, headers=headers)
                if resp.status_code >= 400:
                    entry["error"] = f"HTTP {resp.status_code}"
                else:
                    cleaned = clean_html(resp.text, config.extract.css_selector)
                    entry["cleaned"] = cleaned[:max_chars]
            except (RobotsDisallowed, RobotsUnreachable, httpx.HTTPError) as e:
                entry["error"] = f"{type(e).__name__}: {e}"
            pages[config.id] = entry
            print(f"fetched {config.id}: {entry.get('error') or str(len(entry['cleaned'])) + ' chars'}")
    return pages


async def run_model(
    spec: str, configs: list[SourceConfig], pages: dict[str, dict],
) -> dict[str, dict]:
    """source id -> {"events": [[title, start_date], ...], "tokens_in", "tokens_out", "seconds", "error"}."""
    model, effort = parse_spec(spec)
    extractor = LlmExtractor(model=model, effort=effort)
    results: dict[str, dict] = {}
    try:
        for config in configs:
            page = pages[config.id]
            if "cleaned" not in page:
                continue
            start = time.monotonic()
            entry: dict = {"events": [], "tokens_in": 0, "tokens_out": 0, "error": None}
            try:
                events, response = await extractor.call(page["cleaned"], config)
                entry["events"] = [[e.title, e.start_date] for e in events]
            except LlmError as e:
                entry["error"] = str(e)
                response = e.response  # a refusal or a cut-off answer still cost tokens
            usage = getattr(response, "usage", None)
            if usage is not None:
                entry["tokens_in"] = usage.input_tokens
                entry["tokens_out"] = usage.output_tokens
            entry["seconds"] = round(time.monotonic() - start, 2)
            results[config.id] = entry
            print(f"{spec} {config.id}: {entry['error'] or str(len(entry['events'])) + ' events'}")
    finally:
        if hasattr(extractor, "close"):
            await extractor.close()
    return results


def summarize(model: str, results: dict[str, dict]) -> dict:
    tokens_in = sum(r["tokens_in"] for r in results.values())
    tokens_out = sum(r["tokens_out"] for r in results.values())
    price = price_of(model)
    cost = None if price is None else tokens_in / 1e6 * price[0] + tokens_out / 1e6 * price[1]
    calls = len(results)
    ok_seconds = [r["seconds"] for r in results.values() if not r["error"]]
    return {
        "calls": calls,
        "failed": sum(1 for r in results.values() if r["error"]),
        "sources_with_events": sum(1 for r in results.values() if r["events"]),
        "events": sum(len(r["events"]) for r in results.values()),
        "tokens_in": tokens_in,
        "tokens_out": tokens_out,
        "cost_usd": None if cost is None else round(cost, 5),
        "cost_per_source_usd": None if cost is None or not calls else round(cost / calls, 5),
        # Successful calls only: a failed call's time says nothing about the model.
        "mean_seconds": round(sum(ok_seconds) / len(ok_seconds), 2) if ok_seconds else None,
    }


def _norm(title: str | None) -> str:
    return (title or "").lower().strip()


def agreement(base: dict[str, dict], other: dict[str, dict]) -> dict:
    """How many of the base model's events the other model found too.

    A source where either model's call failed is left out of every count: a
    failure is not "no events"."""
    total = exact = fuzzy = 0
    only_base, only_other, left_out = [], [], []
    for sid, b in base.items():
        o = other.get(sid, {"events": [], "error": None})
        if b["error"] or o["error"]:
            left_out.append(sid)
            continue
        if b["events"] and not o["events"]:
            only_base.append(sid)
        if o["events"] and not b["events"]:
            only_other.append(sid)
        theirs = {(_norm(t), d) for t, d in o["events"]}
        for title, day in b["events"]:
            total += 1
            if (_norm(title), day) in theirs:
                exact += 1
            if any(
                d == day and Deduplicator._title_similarity(title or "", t or "") >= FUZZY_THRESHOLD
                for t, d in o["events"]
            ):
                fuzzy += 1
    return {
        "base_events": total,
        "exact": exact,
        "fuzzy": fuzzy,
        "exact_pct": round(100 * exact / total, 1) if total else None,
        "fuzzy_pct": round(100 * fuzzy / total, 1) if total else None,
        "sources_only_base": only_base,
        "sources_only_other": only_other,
        "sources_left_out": left_out,
    }


async def main(args: argparse.Namespace) -> None:
    configs = load_sample(Path(args.config_dir), args.sample, args.seed)
    print(f"sample: {len(configs)} sources")
    pages = await fetch_pages(configs, LlmExtractor().max_html_chars)

    per_model = {spec: await run_model(spec, configs, pages) for spec in args.models}
    summaries = {spec: summarize(parse_spec(spec)[0], res) for spec, res in per_model.items()}
    base_spec = args.models[0]
    agreements = {
        spec: agreement(per_model[base_spec], per_model[spec]) for spec in args.models[1:]
    }

    print("\nmodel | failed | sources w/ events | events | tokens in | tokens out | cost $ | mean s")
    for spec, s in summaries.items():
        print(
            f"{spec} | {s['failed']} | {s['sources_with_events']} | {s['events']} | "
            f"{s['tokens_in']} | {s['tokens_out']} | {s['cost_usd']} | {s['mean_seconds']}"
        )
    for spec, a in agreements.items():
        print(
            f"{spec} found {a['exact']}/{a['base_events']} of {base_spec}'s events exactly, "
            f"{a['fuzzy']}/{a['base_events']} fuzzy; events only from {base_spec}: "
            f"{a['sources_only_base']}; only from {spec}: {a['sources_only_other']}; "
            f"{len(a['sources_left_out'])} sources left out because a call failed"
        )

    out = {
        "args": vars(args),
        "sources": {sid: {k: v for k, v in p.items() if k != "cleaned"} for sid, p in pages.items()},
        "models": {spec: {"summary": summaries[spec], "per_source": per_model[spec]} for spec in args.models},
        "agreement_with": base_spec,
        "agreement": agreements,
    }
    Path(args.out).write_text(json.dumps(out, ensure_ascii=False, indent=2))
    print(f"\nwritten: {args.out}")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--sample", type=int, default=40, help="sources to sample (default 40)")
    parser.add_argument(
        "--models", nargs="+", required=True, metavar="MODEL[:EFFORT]",
        help="model ids, each optionally with :effort; the first is the baseline",
    )
    parser.add_argument("--seed", type=int, default=None, help="random seed for the sample")
    parser.add_argument("--out", required=True, help="JSON file for the full results")
    parser.add_argument("--config-dir", default="config/sources", help="source configs")
    return parser.parse_args()


if __name__ == "__main__":
    asyncio.run(main(parse_args()))

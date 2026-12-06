"""Run smart extraction cascade on real sites and track which stage wins."""

from __future__ import annotations

import asyncio
import random
import time
from pathlib import Path

import structlog
import yaml
from rich.console import Console
from rich.table import Table

from events.adapter import AdapterRegistry
from events.models import ExtractMethod

# Capture smart extractor log events
cascade_results = []

def capture_processor(logger, method_name, event_dict):
    event = event_dict.get("event", "")
    if event in ("smart_method_used", "smart_llm_fallback", "smart_skip_llm_no_dates"):
        cascade_results.append({
            "source": event_dict.get("source", ""),
            "event": event,
            "method": event_dict.get("method", "llm" if "fallback" in event else "skip_no_dates"),
            "events": event_dict.get("events", 0),
        })
    if event in ("llm_scoping_retry", "llm_scoping_healed"):
        cascade_results.append({
            "source": event_dict.get("source", ""),
            "event": event,
            "method": "self_heal",
            "events": event_dict.get("unscoped_events", 0),
        })
    return event_dict

structlog.configure(
    processors=[
        capture_processor,
        structlog.dev.ConsoleRenderer(),
    ],
    wrapper_class=structlog.make_filtering_bound_logger(20),  # INFO+ so capture_processor receives stage events
)

console = Console()


async def main():
    config_dir = Path("config/sources")

    # Collect all enabled HTTP+LLM sources
    all_llm = []
    for path in sorted(config_dir.glob("*.yaml")):
        try:
            data = yaml.safe_load(path.read_text())
            if (data.get("enabled", True) and
                data.get("fetch", {}).get("method") == "http" and
                data.get("extract", {}).get("method") == "llm"):
                all_llm.append(data["id"])
        except Exception:
            continue

    # Random sample of 100
    random.seed(123)
    sample = random.sample(all_llm, min(100, len(all_llm)))

    console.print(f"\n[bold]Running smart cascade on {len(sample)} sources (method temporarily overridden to smart)[/bold]\n")

    # Load registry but override extract method to smart for our sample
    registry = AdapterRegistry(config_dir=str(config_dir))
    try:
        registry.load_configs()

        # Override method to smart for the sample sources
        for sid in sample:
            if sid in registry.sources:
                registry.sources[sid].extract.method = ExtractMethod.SMART

        start = time.monotonic()
        results = []
        for i, sid in enumerate(sample):
            if sid not in registry.sources:
                continue
            console.print(f"  [{i+1}/{len(sample)}] {sid}...", end=" ")
            t = time.monotonic()
            result = await registry.run_source(sid)
            elapsed = time.monotonic() - t
            status = "OK" if not result.errors else "ERR"
            console.print(f"{status} {result.raw_count} events ({elapsed:.1f}s)")
            results.append(result)

        total_elapsed = time.monotonic() - start
    finally:
        await registry.close()

    # Analyze cascade results
    method_counts = {}
    method_events = {}
    healed = 0

    for cr in cascade_results:
        m = cr["method"]
        if cr["event"] == "llm_scoping_healed":
            healed += 1
            continue
        if cr["event"] == "llm_scoping_retry":
            continue
        method_counts[m] = method_counts.get(m, 0) + 1
        method_events[m] = method_events.get(m, 0) + cr.get("events", 0)

    total_sources = len(results)
    total_events = sum(r.raw_count for r in results)
    sources_with_events = sum(1 for r in results if r.raw_count > 0)

    # Display
    console.print(f"\n[bold]Smart Cascade Results ({total_sources} sources, {total_elapsed:.0f}s)[/bold]\n")

    table = Table(title="Cascade Stage Results")
    table.add_column("Stage", style="bold")
    table.add_column("Sources won", justify="right")
    table.add_column("%", justify="right")
    table.add_column("Events", justify="right")
    table.add_column("Cost")

    stage_order = [
        ("jsonld", "1. JSON-LD", "Free"),
        ("css_template", "2. CSS Template", "Free"),
        ("auto_css", "3. Auto-detect CSS", "Free"),
        ("llm", "4. LLM (Haiku)", "~$0.008/page"),
        ("skip_no_dates", "Skipped (no dates)", "Free"),
    ]

    for key, label, cost in stage_order:
        count = method_counts.get(key, 0)
        events = method_events.get(key, 0)
        pct = f"{count/total_sources*100:.0f}%" if total_sources > 0 else "0%"
        table.add_row(label, str(count), pct, str(events), cost)

    table.add_row("", "", "", "", "")
    table.add_row("Self-healed", str(healed), "", "", "extra retry")

    no_events = total_sources - sources_with_events
    no_events_pct = f"{no_events/total_sources*100:.0f}%" if total_sources > 0 else "0%"
    table.add_row("No events found", str(no_events), no_events_pct, "0", "")

    console.print(table)

    # Summary
    free_sources = method_counts.get("jsonld", 0) + method_counts.get("css_template", 0) + method_counts.get("auto_css", 0)
    free_events = method_events.get("jsonld", 0) + method_events.get("css_template", 0) + method_events.get("auto_css", 0)
    llm_sources = method_counts.get("llm", 0)
    llm_events = method_events.get("llm", 0)
    with_events_pct = (sources_with_events / total_sources * 100) if total_sources else 0.0
    per_source = (total_elapsed / total_sources) if total_sources else 0.0

    console.print("\n[bold]Summary:[/bold]")
    console.print(f"  Total sources: {total_sources}")
    console.print(f"  Total events: {total_events}")
    console.print(f"  Sources with events: {sources_with_events} ({with_events_pct:.0f}%)")
    console.print(f"  Free extraction won: {free_sources} sources, {free_events} events")
    console.print(f"  LLM needed: {llm_sources} sources, {llm_events} events")
    console.print(f"  Self-healed: {healed} sources")
    console.print(f"  Wall time: {total_elapsed:.0f}s ({per_source:.1f}s/source)")


if __name__ == "__main__":
    asyncio.run(main())

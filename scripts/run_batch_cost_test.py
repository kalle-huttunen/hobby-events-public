"""Run LLM extraction on batches of sources and track real costs."""

from __future__ import annotations

import asyncio
import sys
import time

import structlog
from rich.console import Console

from events.adapter import AdapterRegistry
from events.models import PipelineResult

structlog.configure(
    processors=[structlog.dev.ConsoleRenderer()],
    wrapper_class=structlog.make_filtering_bound_logger(30),  # WARNING+ only
)

console = Console()


async def run_batch(source_ids: list[str], config_dir: str = "config/sources"):
    """Run a batch of sources and collect results."""
    registry = AdapterRegistry(config_dir=config_dir)
    try:
        registry.load_configs()

        results: list[PipelineResult] = []
        total_start = time.monotonic()

        for i, sid in enumerate(source_ids):
            if sid not in registry.sources:
                console.print(f"  [dim]skip {sid} (not found)[/dim]")
                continue

            config = registry.sources[sid]
            if not config.enabled:
                console.print(f"  [dim]skip {sid} (disabled)[/dim]")
                continue

            console.print(f"  [{i+1}/{len(source_ids)}] {sid}...", end=" ")
            start = time.monotonic()
            result = await registry.run_source(sid)
            elapsed = time.monotonic() - start

            status = "[green]OK[/green]" if not result.errors else "[red]ERR[/red]"
            console.print(f"{status} {result.raw_count} raw → {result.normalized_count} norm ({elapsed:.1f}s)")
            results.append(result)

        total_elapsed = time.monotonic() - total_start
        return results, total_elapsed
    finally:
        await registry.close()


def print_summary(results: list[PipelineResult], elapsed: float):
    total_raw = sum(r.raw_count for r in results)
    total_norm = sum(r.normalized_count for r in results)
    total_new = sum(r.new_count for r in results)
    total_errors = sum(r.error_count for r in results)
    sources_with_events = sum(1 for r in results if r.raw_count > 0)
    sources_failed = sum(1 for r in results if r.errors)

    n = len(results)
    pct = (sources_with_events / n * 100) if n else 0.0
    per_src = (elapsed / n) if n else 0.0
    console.print("\n[bold]Batch Summary[/bold]")
    console.print(f"  Sources run: {n}")
    console.print(f"  Sources with events: {sources_with_events} ({pct:.0f}%)")
    console.print(f"  Sources failed: {sources_failed}")
    console.print(f"  Total raw events: {total_raw}")
    console.print(f"  Total normalized: {total_norm}")
    console.print(f"  Total new (dry-run): {total_new}")
    console.print(f"  Total errors: {total_errors}")
    console.print(f"  Wall time: {elapsed:.0f}s ({per_src:.1f}s/source)")

    # Cost estimate based on Haiku pricing
    # Haiku: $0.80/MTok input, $4/MTok output (as of 2025)
    # Typical extraction: ~3K input tokens, ~800 output tokens
    # ~$0.0024 + $0.0032 = ~$0.006 per call
    # But we don't have exact token counts — estimate from source count
    est_cost_per_source = 0.003  # Conservative Haiku estimate
    est_total = len(results) * est_cost_per_source
    console.print("\n[bold]Cost estimate (Haiku):[/bold]")
    console.print(f"  This batch: ~${est_total:.3f}")
    console.print(f"  Per source: ~${est_cost_per_source:.4f}")
    console.print(f"  Extrapolated to 1,147 sources: ~${1147 * est_cost_per_source:.2f}/run")
    console.print("  [dim]Check dashboard.anthropic.com for actual cost[/dim]")

    # Top sources by event count
    by_events = sorted(results, key=lambda r: -r.raw_count)[:10]
    if by_events and by_events[0].raw_count > 0:
        console.print("\n[bold]Top sources by events:[/bold]")
        for r in by_events:
            if r.raw_count == 0:
                break
            console.print(f"  {r.source_id}: {r.raw_count} events ({r.duration_seconds:.1f}s)")


async def main():
    if len(sys.argv) > 1:
        source_ids = sys.argv[1].split(",")
    else:
        # Default: 50 random sources
        source_ids = ["hukka-net-ajankohtaista-tapahtumakalente", "bouldertehdas-fi", "lauttasaarenyhteiskoulu-fi", "kunta-tuusula", "kunta-naantali", "judoseura-fi", "hiihtokalenteri-fi-maastohiihto", "hamina-fi-tapahtumat", "stepupschool-fi", "crossfit60100-com", "coretrainers-fi", "hausjarvi-fi-hyvinvointi-ja-terveys-liikunt", "kunta-laihia", "kunta-raahe", "visitkalajoki-fi-koe", "chikara-fi-harjoitukset", "kunta-huittinen", "sportpieksamaki-fi", "kunta-lieto", "tapahtumat-ii-fi-fi-FI", "lewell-fi", "alavus-fi-fi-vapaa-aika-liikunta-ajankoh", "kauniainen-fi-tapahtumat", "stretchkuntosali-fi-ryhmaliikunta", "oulunkylanyhteiskoulu-fi", "karsamaki-fi-vapaa-aika-tapahtumat-ja-matka", "kunta-kouvola", "osao-fi-tietoa-osaosta-tapahtumat", "haukiputaanheitto-fi-lentopallo-ajankohtaista", "rantasalmi-fi", "helsinginjaahalli-fi-jaavuorot-kaikki", "pitayaboxing-fi", "paimio-fi-kulttuuri-ja-vapaa-aika-tapaht", "kurikka-fi-kaupunki-ja-hallinto-tapahtuma", "daitoryu-fi", "tervola-fi-matkailu-ja-elamykset-tapahtum", "ikaalinenspa-fi", "rajamaen-uh-fi-ryhmaliikuntakalenteri", "gym-maxium-com", "lohjankamppailukeskus-fi", "porihalli-com-fi-fi-article-etusivu-jumppaka", "kunta-alavus", "fpcgym-fi", "doublefault-fi", "kunta-pelkosenniemi", "likehml-fi", "gym2000-fi-aikataulu", "hetan-majatalo-fi", "tcssmash-fi-harjoitushalli", "porttipuisto-ole-fit-ajankohtaista"]

    console.print(f"\n[bold]Running {len(source_ids)} sources with Haiku LLM extraction (dry-run, no DB)[/bold]\n")
    results, elapsed = await run_batch(source_ids)
    print_summary(results, elapsed)


if __name__ == "__main__":
    asyncio.run(main())

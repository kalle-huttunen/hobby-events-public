"""Test smart extraction against real sites — report which method wins and quality."""

from __future__ import annotations

import asyncio
import time
import sys
from pathlib import Path

import yaml
import structlog
from rich.console import Console
from rich.table import Table

# Suppress noisy logs during testing
structlog.configure(processors=[structlog.dev.ConsoleRenderer()], wrapper_class=structlog.make_filtering_bound_logger(40))

from events.models import SourceConfig, ExtractMethod
from events.fetchers.http import HttpFetcher
from events.fetchers.playwright import PlaywrightFetcher
from events.extractors.jsonld import JsonLdExtractor
from events.extractors.css_template import CssTemplateExtractor
from events.extractors.smart import SmartExtractor
from events.extractors.quality import QualityGate
from events.fetchers.base import FetchResult

console = Console()


async def test_site(url: str, name: str, city: str = "", category: str = "") -> dict:
    """Test smart extraction on a single site."""
    config = SourceConfig(
        id="test",
        name=name,
        url=url,
        fetch={"method": "http"},
        extract={"method": "smart"},
        location={"default_city": city, "geocode": False},
    )

    fetcher = HttpFetcher(timeout=15.0)
    quality_gate = QualityGate(min_events=1, min_score=0.0)

    # Build extractors (no LLM — we want to see what free methods find)
    extractors = {
        ExtractMethod.JSONLD: JsonLdExtractor(),
        ExtractMethod.CSS_TEMPLATE: CssTemplateExtractor(),
        # No LLM — we're testing free methods only
    }
    smart = SmartExtractor(extractors=extractors, quality_gate=quality_gate)

    start = time.monotonic()
    try:
        fetch_result = await fetcher.fetch(config)
        if not fetch_result.ok:
            return {"url": url, "name": name, "status": "fetch_failed", "error": fetch_result.error}

        events = await smart.extract(fetch_result, config)
        duration = time.monotonic() - start

        if events:
            method = events[0].raw_data.get("_extract_method", "?") if events[0].raw_data else "?"
            titles = [e.title for e in events[:3]]
            dates = [e.start_date for e in events if e.start_date][:3]
            report = quality_gate.check(events)
            return {
                "url": url,
                "name": name,
                "status": "ok",
                "method": method,
                "events": len(events),
                "quality_score": round(report.score, 2),
                "quality_passed": report.passed,
                "sample_titles": titles,
                "sample_dates": dates,
                "duration": round(duration, 1),
            }
        else:
            return {
                "url": url,
                "name": name,
                "status": "no_events",
                "method": "none",
                "events": 0,
                "duration": round(duration, 1),
            }

    except Exception as e:
        return {"url": url, "name": name, "status": "error", "error": str(e)[:80]}


async def main():
    # Collect test sites from existing configs
    test_sites = []

    # 1. Sample from existing HTTP+LLM configs (diverse categories)
    config_dir = Path("config/sources")
    llm_configs = []
    for path in sorted(config_dir.glob("*.yaml")):
        try:
            data = yaml.safe_load(path.read_text())
            if (data.get("enabled", True) and
                data.get("fetch", {}).get("method") == "http" and
                data.get("extract", {}).get("method") == "llm"):
                llm_configs.append(data)
        except Exception:
            continue

    # Pick a diverse sample
    import random
    random.seed(42)
    if len(llm_configs) > 30:
        sample = random.sample(llm_configs, 30)
    else:
        sample = llm_configs

    for cfg in sample:
        test_sites.append({
            "url": cfg["url"],
            "name": cfg.get("name", cfg["id"]),
            "city": cfg.get("location", {}).get("default_city", ""),
        })

    # 2. Add some known good sites for calibration
    known_sites = [
        {"url": "https://www.painiliitto.fi/tapahtumakalenteri/", "name": "Painiliitto", "city": "Helsinki"},
        {"url": "https://www.voimistelu.fi/tapahtumat/", "name": "Voimisteluliitto", "city": "Helsinki"},
        {"url": "https://tanssiurheilu.fi/kalenteri/", "name": "Tanssiurheiluliitto", "city": "Helsinki"},
        {"url": "https://www.dancesport.fi/kalenteri", "name": "Dancesport.fi", "city": "Helsinki"},
    ]
    test_sites.extend(known_sites)

    console.print(f"\n[bold]Testing smart extraction on {len(test_sites)} real sites[/bold]\n")

    # Run all tests (with concurrency limit)
    semaphore = asyncio.Semaphore(5)

    async def bounded_test(site):
        async with semaphore:
            return await test_site(**site)

    results = await asyncio.gather(*[bounded_test(s) for s in test_sites])

    # Display results
    table = Table(title=f"Smart Extraction Results ({len(results)} sites)")
    table.add_column("Site", style="bold", max_width=30)
    table.add_column("Status")
    table.add_column("Method", style="cyan")
    table.add_column("Events", justify="right")
    table.add_column("Quality", justify="right")
    table.add_column("Sample Title", max_width=40)
    table.add_column("Time", justify="right")

    method_counts = {}
    status_counts = {}

    for r in results:
        status = r["status"]
        status_counts[status] = status_counts.get(status, 0) + 1

        if status == "ok":
            method = r["method"]
            method_counts[method] = method_counts.get(method, 0) + 1

            status_str = "[green]OK[/green]"
            quality_str = f"{r['quality_score']:.2f}"
            if not r["quality_passed"]:
                quality_str += " [yellow]![/yellow]"
            sample = r["sample_titles"][0][:40] if r["sample_titles"] else "-"
            table.add_row(
                r["name"][:30], status_str, method,
                str(r["events"]), quality_str, sample, f"{r['duration']}s",
            )
        elif status == "no_events":
            table.add_row(
                r["name"][:30], "[yellow]0 events[/yellow]", "-",
                "0", "-", "-", f"{r.get('duration', '?')}s",
            )
        else:
            err = r.get("error", "")[:30]
            table.add_row(
                r["name"][:30], f"[red]{status}[/red]", "-",
                "-", "-", err, "-",
            )

    console.print(table)

    # Summary
    console.print(f"\n[bold]Summary:[/bold]")
    console.print(f"  Sites tested: {len(results)}")
    for status, count in sorted(status_counts.items(), key=lambda x: -x[1]):
        console.print(f"  {status}: {count}")

    if method_counts:
        console.print(f"\n[bold]Free extraction methods that worked:[/bold]")
        for method, count in sorted(method_counts.items(), key=lambda x: -x[1]):
            pct = count / len(results) * 100
            console.print(f"  {method}: {count} sites ({pct:.0f}%)")

        free_methods = sum(v for k, v in method_counts.items() if k != "llm")
        total_ok = sum(method_counts.values())
        console.print(f"\n[bold green]Free extraction success rate: {free_methods}/{len(results)} ({free_methods/len(results)*100:.0f}%)[/bold green]")
        console.print(f"[bold]Would need LLM: {len(results) - free_methods}/{len(results)} ({(len(results) - free_methods)/len(results)*100:.0f}%)[/bold]")


if __name__ == "__main__":
    asyncio.run(main())

"""Broader smart extraction test — focus on sites likely to have structured data."""

from __future__ import annotations

import asyncio
import time
from pathlib import Path

import yaml
import structlog
from rich.console import Console
from rich.table import Table

structlog.configure(processors=[structlog.dev.ConsoleRenderer()], wrapper_class=structlog.make_filtering_bound_logger(40))

from events.models import SourceConfig, ExtractMethod
from events.fetchers.http import HttpFetcher
from events.extractors.jsonld import JsonLdExtractor
from events.extractors.css_template import CssTemplateExtractor
from events.extractors.smart import SmartExtractor
from events.extractors.quality import QualityGate
from events.fetchers.base import FetchResult

console = Console()


async def test_site(url: str, name: str, city: str = "") -> dict:
    config = SourceConfig(
        id="test", name=name, url=url,
        fetch={"method": "http"},
        extract={"method": "smart"},
        location={"default_city": city, "geocode": False},
    )

    fetcher = HttpFetcher(timeout=15.0)
    quality_gate = QualityGate(min_events=1, min_score=0.0)
    extractors = {
        ExtractMethod.JSONLD: JsonLdExtractor(),
        ExtractMethod.CSS_TEMPLATE: CssTemplateExtractor(),
    }
    smart = SmartExtractor(extractors=extractors, quality_gate=quality_gate)

    start = time.monotonic()
    try:
        fetch_result = await fetcher.fetch(config)
        if not fetch_result.ok:
            return {"name": name, "status": "fetch_fail", "method": "-", "events": 0, "quality": 0, "title": "-", "time": 0}

        events = await smart.extract(fetch_result, config)
        duration = time.monotonic() - start

        if events:
            method = events[0].raw_data.get("_extract_method", "?") if events[0].raw_data else "?"
            report = quality_gate.check(events)
            # Filter: check if results look like real events (have dates)
            dated = [e for e in events if e.start_date]
            return {
                "name": name,
                "status": "ok",
                "method": method,
                "events": len(events),
                "dated": len(dated),
                "quality": round(report.score, 2),
                "title": events[0].title[:45],
                "time": round(duration, 1),
            }
        return {"name": name, "status": "empty", "method": "-", "events": 0, "dated": 0, "quality": 0, "title": "-", "time": round(time.monotonic() - start, 1)}

    except Exception as e:
        return {"name": name, "status": "error", "method": "-", "events": 0, "dated": 0, "quality": 0, "title": str(e)[:40], "time": 0}


async def main():
    # Collect diverse test URLs
    sites = []

    # Municipality /tapahtumat pages (many use WordPress with JSON-LD)
    config_dir = Path("config/sources")
    seen_domains = set()

    for path in sorted(config_dir.glob("*.yaml")):
        try:
            data = yaml.safe_load(path.read_text())
            if not data.get("enabled", True):
                continue
            url = data.get("url", "")
            method = data.get("extract", {}).get("method", "")
            fetch = data.get("fetch", {}).get("method", "")

            # Only HTTP + LLM sources
            if method != "llm" or fetch != "http":
                continue

            from urllib.parse import urlparse
            domain = urlparse(url).netloc
            if domain in seen_domains:
                continue
            seen_domains.add(domain)

            tags = data.get("tags", [])
            city = data.get("location", {}).get("default_city", "")
            name = data.get("name", data.get("id", ""))

            # Prioritize municipality sites, WordPress sites, bigger orgs
            priority = 0
            if "municipality" in tags or "tapahtumat" in url:
                priority = 3
            elif any(t in tags for t in ["sports", "culture", "nationwide"]):
                priority = 2
            elif "seed_federation" in tags:
                priority = 1

            sites.append({"url": url, "name": name, "city": city, "priority": priority})
        except Exception:
            continue

    # Sort by priority, take top 60
    sites.sort(key=lambda x: -x["priority"])
    sites = sites[:60]

    console.print(f"\n[bold]Testing smart extraction on {len(sites)} real sites (no LLM)[/bold]\n")

    semaphore = asyncio.Semaphore(8)
    async def bounded(s):
        async with semaphore:
            return await test_site(s["url"], s["name"], s["city"])

    results = await asyncio.gather(*[bounded(s) for s in sites])

    # Results table
    table = Table(title=f"Results ({len(results)} sites)")
    table.add_column("Site", style="bold", max_width=25)
    table.add_column("Method", style="cyan")
    table.add_column("Events", justify="right")
    table.add_column("Dated", justify="right")
    table.add_column("Score", justify="right")
    table.add_column("Sample Title", max_width=35)
    table.add_column("Time", justify="right")

    method_counts = {"jsonld": 0, "auto_css": 0, "none": 0, "error": 0}
    real_events = {"jsonld": 0, "auto_css": 0}

    for r in sorted(results, key=lambda x: (x["method"] == "-", -x.get("dated", 0))):
        m = r["method"]
        if r["status"] == "ok":
            method_counts[m] = method_counts.get(m, 0) + 1
            real_events[m] = real_events.get(m, 0) + r.get("dated", 0)
            style = "[green]" if r.get("dated", 0) > 0 else "[yellow]"
            table.add_row(
                r["name"][:25], m,
                str(r["events"]), str(r.get("dated", 0)),
                f"{r['quality']:.2f}", r["title"][:35],
                f"{r['time']}s",
            )
        elif r["status"] in ("empty", "fetch_fail"):
            method_counts["none"] += 1
        else:
            method_counts["error"] += 1

    console.print(table)

    # Summary
    total = len(results)
    jsonld = method_counts.get("jsonld", 0)
    auto_css = method_counts.get("auto_css", 0)
    free_total = jsonld + auto_css

    console.print(f"\n[bold]Summary ({total} sites tested):[/bold]")
    console.print(f"  JSON-LD extraction: [green]{jsonld}[/green] sites ({jsonld/total*100:.0f}%) → {real_events.get('jsonld', 0)} events with dates")
    console.print(f"  Auto-CSS extraction: [cyan]{auto_css}[/cyan] sites ({auto_css/total*100:.0f}%) → {real_events.get('auto_css', 0)} events with dates")
    console.print(f"  No free extraction: {total - free_total} sites ({(total-free_total)/total*100:.0f}%) → would need LLM")
    console.print(f"\n[bold]Free extraction rate: {free_total}/{total} ({free_total/total*100:.0f}%)[/bold]")

    if jsonld > 0:
        console.print(f"\n[bold green]JSON-LD is the high-quality win — structured data, proper dates.[/bold green]")


if __name__ == "__main__":
    asyncio.run(main())

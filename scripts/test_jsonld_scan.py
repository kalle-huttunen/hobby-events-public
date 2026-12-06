"""Scan all HTTP+LLM source URLs for JSON-LD Event data — find free extraction candidates."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from urllib.parse import urlparse

import httpx
import yaml
from bs4 import BeautifulSoup
from rich.console import Console
from rich.table import Table

from events.config import user_agent
from events.fetchers.gate import gate

console = Console()


async def check_jsonld(client: httpx.AsyncClient, url: str, name: str) -> dict | None:
    """Check a URL for JSON-LD Event data."""
    try:
        resp = await gate.get(client, url, headers={"User-Agent": user_agent()})
        if resp.status_code >= 400:
            return None

        soup = BeautifulSoup(resp.text, "lxml")
        scripts = soup.find_all("script", {"type": "application/ld+json"})
        if not scripts:
            return None

        event_count = 0
        sample_names = []

        for script in scripts:
            try:
                data = json.loads(script.string or "")
                events = _find_events(data)
                event_count += len(events)
                for e in events[:2]:
                    sample_names.append(e.get("name", "?")[:40])
            except (json.JSONDecodeError, TypeError):
                continue

        if event_count > 0:
            return {
                "url": url,
                "name": name,
                "events": event_count,
                "samples": sample_names[:3],
            }
    except Exception:
        pass
    return None


def _find_events(data) -> list[dict]:
    if isinstance(data, list):
        results = []
        for item in data:
            results.extend(_find_events(item))
        return results
    if not isinstance(data, dict):
        return []
    results = []
    if "@graph" in data:
        results.extend(_find_events(data["@graph"]))
    obj_type = data.get("@type", "")
    if isinstance(obj_type, list):
        obj_type = " ".join(obj_type)
    if "Event" in obj_type:
        results.append(data)
    return results


async def main():
    config_dir = Path("config/sources")
    urls = []
    seen = set()

    for path in sorted(config_dir.glob("*.yaml")):
        try:
            data = yaml.safe_load(path.read_text())
            if not data.get("enabled", True):
                continue
            if data.get("extract", {}).get("method") != "llm":
                continue
            if data.get("fetch", {}).get("method") not in ("http", "playwright"):
                continue

            url = data.get("url", "")
            domain = urlparse(url).netloc
            if domain in seen:
                continue
            seen.add(domain)
            urls.append({"url": url, "name": data.get("name", data.get("id", "?"))})
        except Exception:
            continue

    console.print(f"\n[bold]Scanning {len(urls)} unique domains for JSON-LD Event data...[/bold]\n")

    hits = []
    checked = 0
    semaphore = asyncio.Semaphore(15)

    async with httpx.AsyncClient(
        timeout=10.0, follow_redirects=True,
        headers={"User-Agent": "HobbyEventsFI/0.1"},
    ) as client:
        async def bounded(entry):
            async with semaphore:
                return await check_jsonld(client, entry["url"], entry["name"])

        results = await asyncio.gather(*[bounded(u) for u in urls])
        hits = [r for r in results if r]
        checked = len(urls)

    # Display
    if hits:
        table = Table(title=f"JSON-LD Event Sources Found ({len(hits)})")
        table.add_column("Site", style="bold", max_width=30)
        table.add_column("Events", justify="right", style="green")
        table.add_column("Sample Events", max_width=50)
        table.add_column("URL", max_width=40)

        hits.sort(key=lambda x: -x["events"])
        for h in hits:
            table.add_row(
                h["name"][:30],
                str(h["events"]),
                ", ".join(h["samples"]),
                h["url"][:40],
            )

        console.print(table)

    total_events = sum(h["events"] for h in hits)
    hit_rate = (len(hits) / checked * 100) if checked else 0.0
    console.print(f"\n[bold]Scanned:[/bold] {checked} domains")
    console.print(f"[bold green]Found JSON-LD:[/bold green] {len(hits)} sites with {total_events} events")
    console.print(f"[bold]Hit rate:[/bold] {hit_rate:.1f}%")


if __name__ == "__main__":
    asyncio.run(main())

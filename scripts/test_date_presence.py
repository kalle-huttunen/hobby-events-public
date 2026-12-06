"""Check how many HTTP+LLM sources actually have date patterns on their pages."""

from __future__ import annotations

import asyncio
from pathlib import Path
from urllib.parse import urlparse

import httpx
import yaml
from rich.console import Console

from events.config import user_agent
from events.extractors.html_clean import DATE_RE as DATE_PATTERN
from events.fetchers.gate import gate

console = Console()


async def check_dates(client: httpx.AsyncClient, url: str) -> int | None:
    try:
        resp = await gate.get(client, url, headers={"User-Agent": user_agent()})
        if resp.status_code >= 400:
            return None
        return len(DATE_PATTERN.findall(resp.text))
    except Exception:
        return None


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
            urls.append(url)
        except Exception:
            continue

    console.print(f"\n[bold]Checking {len(urls)} LLM source URLs for date patterns...[/bold]\n")

    semaphore = asyncio.Semaphore(20)
    results = {"0_dates": 0, "1-2_dates": 0, "3+_dates": 0, "error": 0}

    async with httpx.AsyncClient(
        timeout=10.0, follow_redirects=True,
        headers={"User-Agent": "HobbyEventsFI/0.1"},
    ) as client:
        async def bounded(url):
            async with semaphore:
                return await check_dates(client, url)

        counts = await asyncio.gather(*[bounded(u) for u in urls])

    for c in counts:
        if c is None:
            results["error"] += 1
        elif c == 0:
            results["0_dates"] += 1
        elif c <= 2:
            results["1-2_dates"] += 1
        else:
            results["3+_dates"] += 1

    total = len(urls)
    if total == 0:
        console.print("[yellow]No matching LLM sources found.[/yellow]")
        return
    console.print(f"[bold]Results ({total} unique domains):[/bold]")
    console.print(f"  0 dates (skip LLM):     [green]{results['0_dates']}[/green] ({results['0_dates']/total*100:.0f}%)")
    console.print(f"  1-2 dates (borderline):  {results['1-2_dates']} ({results['1-2_dates']/total*100:.0f}%)")
    console.print(f"  3+ dates (worth LLM):    {results['3+_dates']} ({results['3+_dates']/total*100:.0f}%)")
    console.print(f"  Unreachable/error:       {results['error']} ({results['error']/total*100:.0f}%)")

    no_llm = results["0_dates"] + results["error"]
    console.print(f"\n[bold]LLM calls saved by date check: {no_llm}/{total} ({no_llm/total*100:.0f}%)[/bold]")
    console.print(f"[bold]Estimated cost saving: ${no_llm * 0.01:.2f}-${no_llm * 0.05:.2f} per full run[/bold]")


if __name__ == "__main__":
    asyncio.run(main())

"""CLI interface for the hobby events pipeline."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import typer
import structlog
from rich.console import Console
from rich.table import Table

from events.config import CONFIG_DIR, COUNTRY_DIR, get_dsn, time_ago  # Shared config (loads .env on import)

structlog.configure(
    processors=[
        structlog.dev.ConsoleRenderer(),
    ],
)

app = typer.Typer(
    name="events",
    help="Hobby Events — aggregate hobby events from multiple countries into one database.",
)
console = Console()


@app.command()
def run(
    source: str = typer.Option(None, "--source", "-s", help="Run a specific source by ID"),
    tags: str = typer.Option(None, "--tags", "-t", help="Filter sources by comma-separated tags"),
    config_dir: str = typer.Option("config/sources", "--config", "-c", help="Config directory"),
    dry_run: bool = typer.Option(False, "--dry-run", help="Fetch and extract, but don't write to DB"),
    output_json: bool = typer.Option(False, "--json", help="Output results as JSON"),
    dsn: str = typer.Option(
        None, "--dsn", help="PostgreSQL DSN (default: DATABASE_URL env var)",
    ),
    scheduled: bool = typer.Option(False, "--scheduled", help="Only run sources whose schedule is due"),
    concurrency: int = typer.Option(
        None, "--concurrency", "-j",
        help="Sources fetched and extracted at once (default: EVENTS_CONCURRENCY, 5)",
    ),
):
    """Run the event pipeline for one or all sources."""
    asyncio.run(_run(source, tags, config_dir, dry_run, output_json, dsn, scheduled, concurrency))


async def _run(
    source: str | None,
    tags: str | None,
    config_dir: str,
    dry_run: bool,
    output_json: bool,
    dsn: str | None,
    scheduled: bool = False,
    concurrency: int | None = None,
):
    from events.adapter import AdapterRegistry
    from events.db import EventDatabase

    # Connect to DB unless dry-run
    db = None
    if not dry_run:
        db = EventDatabase(dsn=get_dsn(dsn))
        await db.connect()

    try:
        registry = AdapterRegistry(config_dir=config_dir, db=db)
        count = registry.load_configs()

        if count == 0:
            console.print("[red]No source configs found.[/red]")
            console.print(f"Add YAML files to [bold]{config_dir}/[/bold]")
            raise typer.Exit(1)

        console.print(f"Loaded [bold]{count}[/bold] source configs")
        if dry_run:
            console.print("[yellow]Dry run — events will not be saved to database[/yellow]")

        if source:
            if source not in registry.sources:
                console.print(f"[red]Unknown source: {source}[/red]")
                console.print(f"Available: {', '.join(registry.sources.keys())}")
                raise typer.Exit(1)
            results = [await registry.run_source(source)]
        elif scheduled and db:
            due = await _get_due_sources(registry, db)
            if not due:
                console.print("[yellow]No sources are due to run.[/yellow]")
                return
            console.print(f"Running [bold]{len(due)}[/bold] due source(s)")
            results = await registry.run_many(due, concurrency=concurrency)
        else:
            tag_list = [t.strip() for t in tags.split(",")] if tags else None
            results = await registry.run_all(tags=tag_list, concurrency=concurrency)

        # Display results
        if output_json:
            console.print_json(json.dumps([r.model_dump(mode="json") for r in results], default=str))
        else:
            _print_results_table(results)

        # Summary
        total_new = sum(r.new_count for r in results)
        total_dups = sum(r.duplicate_count for r in results)
        total_errors = sum(r.error_count for r in results)
        console.print(
            f"\n[bold]Summary:[/bold] {total_new} new events, "
            f"{total_dups} duplicates, {total_errors} errors"
        )
    finally:
        if db:
            await db.close()


def _print_results_table(results):
    table = Table(title="Pipeline Results")
    table.add_column("Source", style="bold")
    table.add_column("Raw", justify="right")
    table.add_column("Normalized", justify="right")
    table.add_column("New", justify="right", style="green")
    table.add_column("Dups", justify="right", style="yellow")
    table.add_column("Errors", justify="right", style="red")
    table.add_column("Time", justify="right")

    for r in results:
        error_str = str(r.error_count)
        if r.errors:
            error_str += f" ({r.errors[0][:30]}...)" if len(r.errors[0]) > 30 else f" ({r.errors[0]})"

        table.add_row(
            r.source_id,
            str(r.raw_count),
            str(r.normalized_count),
            str(r.new_count),
            str(r.duplicate_count),
            error_str,
            f"{r.duration_seconds:.1f}s",
        )

    console.print(table)


@app.command()
def list_sources(
    config_dir: str = typer.Option("config/sources", "--config", "-c"),
):
    """List all configured sources."""
    from events.adapter import AdapterRegistry

    registry = AdapterRegistry(config_dir=config_dir)
    count = registry.load_configs()

    table = Table(title=f"Sources ({count})")
    table.add_column("ID", style="bold")
    table.add_column("Name")
    table.add_column("Fetch")
    table.add_column("Extract")
    table.add_column("Schedule")
    table.add_column("Tags")
    table.add_column("Enabled")

    for config in registry.sources.values():
        table.add_row(
            config.id,
            config.name,
            config.fetch.method.value,
            config.extract.method.value,
            config.schedule,
            ", ".join(config.tags),
            "[green]Yes[/green]" if config.enabled else "[red]No[/red]",
        )

    console.print(table)


@app.command()
def validate(
    config_dir: str = typer.Option("config/sources", "--config", "-c"),
    countries_dir: str = typer.Option(str(COUNTRY_DIR), "--countries", help="Country config directory"),
):
    """Validate all source and country configs without running them."""
    import yaml

    from events.country import CountryConfig

    errors = 0

    for path in sorted(Path(countries_dir).glob("*.yaml")):
        try:
            data = yaml.safe_load(path.read_text())
            CountryConfig(**data)
            if "timezone" not in data:
                # The model defaults to UTC, and the iCal extractor moves zoned times into this zone.
                raise ValueError("timezone is missing (an IANA name such as Europe/Helsinki)")
            console.print(f"  [green]OK[/green]  countries/{path.name}")
        except (OSError, TypeError, ValueError, yaml.YAMLError) as e:  # ValidationError is a ValueError
            console.print(f"  [red]ERR[/red] countries/{path.name}: {e}")
            errors += 1

    for path in sorted(Path(config_dir).glob("*.yaml")):
        try:
            import yaml
            from events.models import SourceConfig
            with open(path) as f:
                data = yaml.safe_load(f)
            SourceConfig(**data)
            console.print(f"  [green]OK[/green]  {path.name}")
        except Exception as e:
            console.print(f"  [red]ERR[/red] {path.name}: {e}")
            errors += 1

    if errors:
        console.print(f"\n[red]{errors} config(s) have errors[/red]")
        raise typer.Exit(1)
    else:
        console.print("\n[green]All configs valid[/green]")


@app.command()
def init_db(
    dsn: str = typer.Option(
        None,
        "--dsn",
        help="PostgreSQL DSN (default: DATABASE_URL env var)",
    ),
    # Absolute, because deploy/setup.sh runs init-db from any directory.
    config_dir: str = typer.Option(str(CONFIG_DIR), "--config", "-c", help="Config directory"),
):
    """Initialize the database schema, or bring an existing one up to date."""
    asyncio.run(_init_db(dsn, config_dir))


async def _init_db(dsn: str | None, config_dir: str = str(CONFIG_DIR)):
    from events.adapter import AdapterRegistry
    from events.country import fts_config
    from events.db import EventDatabase

    # Rows stored before the fts_config column get their source's country's
    # configuration. Without the source configs every such row would get the
    # default country's, so stop instead.
    registry = AdapterRegistry(config_dir=config_dir)
    if not registry.load_configs():
        console.print(f"[red]No source configs in {config_dir}[/red]")
        raise typer.Exit(1)
    fts_by_source = {sid: fts_config(c.location.country) for sid, c in registry.sources.items()}

    db = EventDatabase(dsn=get_dsn(dsn))
    await db.connect()
    await db.init_schema(fts_by_source=fts_by_source)
    await db.close()
    console.print("[green]Database schema initialized[/green]")


@app.command()
def recompute_dedup_keys(
    timezone_name: str = typer.Option(
        ..., "--timezone",
        help="IANA zone of the process that runs `events run` (its TZ, else its host's zone), "
        "e.g. Europe/Helsinki or UTC: the zone the pipeline wrote the stored start times in. "
        "See docs/DEPLOYMENT.md.",
    ),
    dry_run: bool = typer.Option(False, "--dry-run", help="Count what would change; write nothing"),
    confirm_timezone: bool = typer.Option(
        False, "--confirm-timezone",
        help="Write the keys although no stored row can show a wrong --timezone; only after "
        "checking the dry run's sample rows",
    ),
    dsn: str = typer.Option(
        None, "--dsn", help="PostgreSQL DSN (default: DATABASE_URL env var)",
    ),
):
    """Give every stored event the dedup key with the start time (once after 2026-12-02)."""
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

    try:
        zone = ZoneInfo(timezone_name)
    except (ZoneInfoNotFoundError, ValueError):
        console.print(f"[red]--timezone {timezone_name!r} is not an IANA time zone name[/red]")
        raise typer.Exit(2)
    asyncio.run(_recompute_dedup_keys(dry_run, zone, confirm_timezone, dsn))


async def _recompute_dedup_keys(dry_run: bool, zone, confirm_timezone: bool, dsn: str | None):
    from events.db import ZONE_CHECK_HOURS, EventDatabase

    db = EventDatabase(dsn=get_dsn(dsn))
    await db.connect()
    try:
        result = await db.recompute_dedup_keys(
            apply=not dry_run, zone=zone, confirm_zone=confirm_timezone,
        )
    finally:
        await db.close()

    keep = result.rows - len(result.changes) - len(result.unreproducible)
    verb = "changed" if result.applied else "would get the key with the start time"
    console.print(
        f"{result.rows} rows read in {result.zone}: {len(result.changes)} {verb}, {keep} keep "
        f"their key, {len(result.collisions)} collide, {len(result.unreproducible)} have a key "
        "of neither form"
    )
    if result.samples:
        console.print("Sample rows (stored instant -> wall clock read in the zone, title):")
        for sample in result.samples:
            console.print(
                f"  id {sample.id}: {sample.stored.isoformat()} -> "
                f"{sample.wall.strftime('%Y-%m-%d %H:%M')}  {sample.title}",
                markup=False, highlight=False, soft_wrap=True,
            )
    if result.collisions:
        _print_collisions(result)
    if result.unreproducible:
        console.print(
            f"[red]Rows whose key neither form gives from their columns (ids "
            f"{result.unreproducible[:10]}). Pass the --timezone of the process that "
            "runs the pipeline; rows written outside the pipeline must be fixed or "
            "deleted first.[/red]"
        )
    if result.zone_unverified:
        console.print(
            f"[red]No stored row can show whether {result.zone} is the pipeline's zone (none "
            f"would change its key read {ZONE_CHECK_HOURS} hours east, or none read "
            f"{ZONE_CHECK_HOURS} hours west, of it). Check that the sample rows show the "
            "wall clock the events have at their sources, then run again with "
            "--confirm-timezone.[/red]"
        )
    elif result.changes and not result.zone_checked:
        console.print(f"[yellow]{result.zone} confirmed by --confirm-timezone, not by the data.[/yellow]")
    if result.refused:
        console.print("[red]Nothing was changed.[/red]")
        raise typer.Exit(1)
    if result.applied:
        console.print("[green]Stored dedup keys recomputed[/green]")


_KEY_FORMS = {"old": "old-form key", "new": "new-form key", "neither": "key of neither form"}


def _print_collisions(result) -> None:
    """The rows that would share a key, by key, and what to do about them."""
    console.print("[red]Rows that would share a key (id, form of the present key, stored instant "
                  "-> wall clock, title):[/red]")
    previous = None
    for row in result.collision_rows:
        if row.key != previous:
            console.print(f"  key {row.key}:", markup=False, highlight=False, soft_wrap=True)
            previous = row.key
        console.print(
            f"    id {row.id} ({_KEY_FORMS[row.form]}): {row.stored.isoformat()} -> "
            f"{row.wall.strftime('%Y-%m-%d %H:%M')}  {row.title}",
            markup=False, highlight=False, soft_wrap=True,
        )
    duplicates = result.old_form_duplicates
    if duplicates:
        console.print(
            "[red]An old-form row beside a new-form row of the same title, day, minute and city "
            "is the same event written twice: a pipeline on the code from before 2026-12-02 ran "
            "after an earlier recompute. Make sure every host that runs the pipeline has the new "
            "code and no pipeline is running, delete the old-form rows (the new-form row stays and "
            "the next run updates it), then run this command again (see docs/DEPLOYMENT.md):[/red]"
        )
        console.print(f"  DELETE FROM events WHERE id IN ({', '.join(map(str, duplicates))});",
                      markup=False, highlight=False, soft_wrap=True)
    if len(duplicates) * 2 < len(result.collisions):
        console.print(
            "[red]The other rows were not written by the pipeline as the command expects (a key "
            "of neither form, or more than two rows on one key): fix or delete them by hand, then "
            "run this command again.[/red]"
        )


@app.command()
def recompute_embeddings(
    dry_run: bool = typer.Option(False, "--dry-run", help="Count the rows that would change; write nothing"),
    batch_size: int = typer.Option(
        None, "--batch-size", min=1,
        help="Rows read, embedded and written per transaction (default: EVENTS_EMBED_BATCH_SIZE, 1000)",
    ),
    dsn: str = typer.Option(
        None, "--dsn", help="PostgreSQL DSN (default: DATABASE_URL env var)",
    ),
):
    """Give every stored event the embedding of the current Embedder (see docs/DEPLOYMENT.md)."""
    from events.config import embed_batch_size

    if batch_size is None:
        try:
            batch_size = embed_batch_size()
        except ValueError as e:
            console.print(f"[red]{e}[/red]")
            raise typer.Exit(2)
    asyncio.run(_recompute_embeddings(dry_run, batch_size, dsn))


async def _recompute_embeddings(dry_run: bool, batch_size: int, dsn: str | None):
    import asyncpg

    from events.db import EventDatabase

    db = EventDatabase(dsn=get_dsn(dsn))
    await db.connect()
    try:
        result = await db.recompute_embeddings(apply=not dry_run, batch_size=batch_size)
    except asyncpg.UndefinedColumnError:
        console.print("[red]The events table has no embedding column: pgvector is not installed "
                      "in this database, so there is nothing to recompute.[/red]")
        raise typer.Exit(1)
    finally:
        await db.close()

    verb = "changed" if result.applied else "would get the current embedding"
    console.print(
        f"{result.rows} rows read: {result.changed} {verb} ({result.empty} had none), "
        f"{result.rows - result.changed} already have it"
    )
    if result.applied:
        console.print("[green]Stored embeddings recomputed[/green]")


@app.command()
def status(
    dsn: str = typer.Option(
        None, "--dsn", help="PostgreSQL DSN (default: DATABASE_URL env var)",
    ),
):
    """Show source health dashboard — last run stats per source."""
    asyncio.run(_status(dsn))


async def _status(dsn: str | None):
    from events.db import EventDatabase

    db = EventDatabase(dsn=get_dsn(dsn))
    await db.connect()

    try:
        rows = await db.get_source_status()
        if not rows:
            console.print("[yellow]No run history yet. Run some sources first.[/yellow]")
            return

        table = Table(title="Source Health")
        table.add_column("Source", style="bold")
        table.add_column("Last Run")
        table.add_column("Duration", justify="right")
        table.add_column("Raw", justify="right")
        table.add_column("New", justify="right", style="green")
        table.add_column("Errors", justify="right")
        table.add_column("Status")

        for row in rows:
            ago = time_ago(row["started_at"])
            status_str = "[green]OK[/green]" if row["success"] else "[red]FAIL[/red]"
            table.add_row(
                row["source_id"],
                ago,
                f"{row['duration_secs']:.1f}s" if row["duration_secs"] else "-",
                str(row["raw_count"]),
                str(row["new_count"]),
                str(row["error_count"]),
                status_str,
            )

        console.print(table)
    finally:
        await db.close()


@app.command()
def sources(
    config_dir: str = typer.Option("config/sources", "--config", "-c"),
    dsn: str = typer.Option(None, "--dsn"),
):
    """Sync source configs to DB and show full inventory dashboard."""
    asyncio.run(_sources(config_dir, dsn))


async def _sources(config_dir: str, dsn: str | None):
    import yaml
    from events.db import EventDatabase

    db = EventDatabase(dsn=get_dsn(dsn))
    await db.connect()

    try:
        # Sync YAML configs to inventory table
        configs = []
        for path in sorted(Path(config_dir).glob("*.yaml")):
            try:
                data = yaml.safe_load(path.read_text())
                configs.append({
                    "id": data["id"],
                    "name": data.get("name", ""),
                    "url": data.get("url", ""),
                    "fetch": data.get("fetch", {}).get("method", ""),
                    "extract": data.get("extract", {}).get("method", ""),
                    "city": data.get("location", {}).get("default_city", ""),
                    "enabled": data.get("enabled", True),
                    "tags": data.get("tags", []),
                    "schedule": data.get("schedule", ""),
                })
            except Exception:
                pass

        await db.sync_source_inventory(configs)

        # Get dashboard
        rows = await db.get_source_dashboard()

        # Summary stats
        total = len(rows)
        enabled = sum(1 for r in rows if r["enabled"])
        with_events = sum(1 for r in rows if r.get("event_count") and r["event_count"] > 0)
        total_events = sum(r.get("future_count") or 0 for r in rows)

        console.print(f"\n[bold]Source Inventory[/bold]: {total} total, {enabled} enabled, {with_events} producing events")
        console.print(f"[bold]Events[/bold]: {total_events} future events from {with_events} sources")
        console.print()

        # By fetch method
        methods = {}
        for r in rows:
            m = r.get("fetch_method") or "?"
            methods[m] = methods.get(m, 0) + 1
        console.print("[bold]By fetch method:[/bold] " + ", ".join(f"{k}: {v}" for k, v in sorted(methods.items(), key=lambda x: -x[1])))

        # By tag
        tag_counts = {}
        for r in rows:
            for t in r.get("tags") or []:
                tag_counts[t] = tag_counts.get(t, 0) + 1
        top_tags = sorted(tag_counts.items(), key=lambda x: -x[1])[:10]
        console.print("[bold]Top tags:[/bold] " + ", ".join(f"{k}: {v}" for k, v in top_tags))
        console.print()

        # Table of sources with events
        table = Table(title=f"Sources with events ({with_events})")
        table.add_column("Source", style="bold", max_width=30)
        table.add_column("City", max_width=15)
        table.add_column("Method")
        table.add_column("Future", justify="right", style="green")
        table.add_column("Last Run")
        table.add_column("Status")

        for r in rows:
            if not r.get("future_count") or r["future_count"] == 0:
                continue
            ago = time_ago(r["last_run"]) if r.get("last_run") else "never"
            status = "[green]OK[/green]" if r.get("last_success") else ("[red]FAIL[/red]" if r.get("last_run") else "[dim]-[/dim]")
            table.add_row(
                r["source_id"][:30],
                (r.get("default_city") or "")[:15],
                r.get("fetch_method", "?"),
                str(r["future_count"]),
                ago,
                status,
            )

        console.print(table)

    finally:
        await db.close()


async def _get_due_sources(registry, db) -> list[str]:
    """Determine which sources are due based on cron schedule and last run time."""
    from datetime import datetime, timezone
    from croniter import croniter

    # Get last run times
    runs = await db.get_source_status()
    last_run_map = {r["source_id"]: r["started_at"] for r in runs}

    now = datetime.now(timezone.utc)
    due = []

    for source_id, config in registry.sources.items():
        if not config.enabled:
            continue

        last_run = last_run_map.get(source_id)
        if last_run is None:
            # Never run — it's due
            due.append(source_id)
            continue

        if last_run.tzinfo is None:
            last_run = last_run.replace(tzinfo=timezone.utc)

        # Check if a cron tick has passed since last run
        try:
            cron = croniter(config.schedule, last_run)
            next_run = cron.get_next(datetime)
            if next_run.tzinfo is None:
                next_run = next_run.replace(tzinfo=timezone.utc)
            if next_run <= now:
                due.append(source_id)
        except (ValueError, KeyError):
            # Invalid cron expression — skip
            pass

    return due


@app.command()
def generate_config(
    url: str = typer.Argument(..., help="URL of the event source"),
    name: str = typer.Option(None, "--name", "-n", help="Source name"),
    output: str = typer.Option(None, "--output", "-o", help="Output file path"),
):
    """
    Generate a source config YAML from a URL.

    Fetches the page, analyzes its structure, and produces a starter config.
    In the future this could use an LLM to auto-detect the best strategy.
    """
    from urllib.parse import urlparse

    parsed = urlparse(url)
    source_id = parsed.netloc.replace(".", "-").replace("www-", "")
    source_name = name or parsed.netloc.replace("www.", "")

    # Detect likely fetch/extract method from URL patterns
    fetch_method = "http"
    extract_method = "llm"

    if url.endswith(".ics") or "calendar" in url.lower():
        fetch_method = "ical"
        extract_method = "ical"
    elif "/api/" in url or url.endswith("/json") or "api." in parsed.netloc:
        fetch_method = "api"
        extract_method = "json_map"

    config_yaml = f"""# Auto-generated config for {source_name}
# Review and adjust before using!

id: {source_id}
name: "{source_name}"
url: "{url}"

fetch:
  method: {fetch_method}
  max_pages: 5

extract:
  method: {extract_method}
  hint: ""
  # css_selector: "main .events-list"  # Uncomment and adjust to scope extraction

location:
  default_city: ""  # Set the default city
  geocode: true

schedule: "0 8 * * *"
enabled: true
tags: []
"""

    if output:
        Path(output).write_text(config_yaml)
        console.print(f"Config written to [bold]{output}[/bold]")
    else:
        console.print(config_yaml)


# ---------------------------------------------------------------------------
# Discovery commands
# ---------------------------------------------------------------------------

discover_app = typer.Typer(name="discover", help="Automated source discovery pipeline.")
app.add_typer(discover_app)


@discover_app.command("seeds")
def discover_seeds(
    lipas: bool = typer.Option(True, help="Collect from Lipas sports facility database"),
    federations: bool = typer.Option(True, help="Crawl federation member lists"),
    search: bool = typer.Option(False, help="Run web search for event sources (requires BRAVE_API_KEY)"),
    cities: str = typer.Option(None, help="Comma-separated list of cities to filter results"),
    country: str = typer.Option("finland", "--country", help="Country ID (e.g. finland, estonia)"),
    config_dir: str = typer.Option("config/sources", "--config", "-c"),
):
    """Collect seed URLs from Lipas, federations, and web search."""
    asyncio.run(_discover_seeds(lipas, federations, search, cities, country, config_dir))


async def _discover_seeds(lipas: bool, federations: bool, search: bool, cities: str | None, country: str, config_dir: str):
    from events.discovery.orchestrator import DiscoveryOrchestrator

    city_list = [c.strip() for c in cities.split(",")] if cities else None
    orch = DiscoveryOrchestrator(config_dir=config_dir, country_id=country)
    count = await orch.collect_seeds(use_lipas=lipas, use_federations=federations, use_search=search, cities=city_list)
    console.print(f"\n[bold]{count}[/bold] new seed URLs collected ({country})")
    _print_discovery_status(orch)


@discover_app.command("classify")
def discover_classify(
    limit: int = typer.Option(None, help="Max candidates to classify"),
    concurrency: int = typer.Option(5, help="Parallel classification requests"),
    country: str = typer.Option("finland", "--country", help="Country ID (e.g. finland, estonia)"),
    config_dir: str = typer.Option("config/sources", "--config", "-c"),
):
    """Classify seed URLs — determine which have event pages."""
    asyncio.run(_discover_classify(limit, concurrency, country, config_dir))


async def _discover_classify(limit: int | None, concurrency: int, country: str, config_dir: str):
    from events.discovery.orchestrator import DiscoveryOrchestrator

    orch = DiscoveryOrchestrator(config_dir=config_dir, country_id=country)
    has_events, no_events = await orch.classify_new(limit=limit, concurrency=concurrency)
    console.print(
        f"\n[green]{has_events}[/green] have events, [yellow]{no_events}[/yellow] do not, "
        f"[red]{orch.classify_failures}[/red] failed"
    )
    if orch.classify_stopped:
        console.print(f"[red bold]Run stopped calling Claude:[/red bold] {orch.classify_stopped}")
    _print_discovery_status(orch)


@discover_app.command("onboard")
def discover_onboard(
    limit: int = typer.Option(None, help="Max candidates to onboard"),
    country: str = typer.Option("finland", "--country", help="Country ID (e.g. finland, estonia)"),
    config_dir: str = typer.Option("config/sources", "--config", "-c"),
):
    """Generate configs and test classified candidates."""
    asyncio.run(_discover_onboard(limit, country, config_dir))


async def _discover_onboard(limit: int | None, country: str, config_dir: str):
    from events.discovery.orchestrator import DiscoveryOrchestrator

    orch = DiscoveryOrchestrator(config_dir=config_dir, country_id=country)
    results = await orch.onboard_classified(limit=limit)

    if not results:
        console.print("No candidates to onboard. Run [bold]discover classify[/bold] first.")
        return

    table = Table(title="Onboarding results")
    table.add_column("URL", max_width=40)
    table.add_column("Status", style="bold")
    table.add_column("Events", justify="right")
    table.add_column("Config")

    for r in results:
        status_style = {
            "auto_enabled": "[green]auto-enabled[/green]",
            "needs_tuning": "[yellow]needs tuning[/yellow]",
            "skipped": "[dim]skipped[/dim]",
        }.get(r.status.value, r.status.value)

        table.add_row(
            r.candidate_url[:40],
            status_style,
            str(r.events_found),
            Path(r.config_path).name if r.config_path else "-",
        )

    console.print(table)
    _print_discovery_status(orch)


@discover_app.command("run")
def discover_run(
    lipas: bool = typer.Option(True, help="Collect from Lipas"),
    federations: bool = typer.Option(True, help="Crawl federations"),
    search: bool = typer.Option(False, help="Run web search (requires BRAVE_API_KEY)"),
    cities: str = typer.Option(None, help="Comma-separated city filter"),
    classify_limit: int = typer.Option(None, help="Max candidates to classify"),
    onboard_limit: int = typer.Option(None, help="Max candidates to onboard"),
    concurrency: int = typer.Option(5, help="Parallel requests"),
    country: str = typer.Option("finland", "--country", help="Country ID (e.g. finland, estonia)"),
    config_dir: str = typer.Option("config/sources", "--config", "-c"),
):
    """Run the full discovery pipeline: seed → classify → onboard."""
    asyncio.run(_discover_run(
        lipas, federations, search, cities, classify_limit, onboard_limit, concurrency, country, config_dir,
    ))


async def _discover_run(
    lipas: bool, federations: bool, search: bool, cities: str | None,
    classify_limit: int | None, onboard_limit: int | None,
    concurrency: int, country: str, config_dir: str,
):
    from events.discovery.orchestrator import DiscoveryOrchestrator

    city_list = [c.strip() for c in cities.split(",")] if cities else None
    orch = DiscoveryOrchestrator(config_dir=config_dir, country_id=country)
    stats = await orch.run_full_discovery(
        use_lipas=lipas,
        use_federations=federations,
        use_search=search,
        cities=city_list,
        classify_limit=classify_limit,
        onboard_limit=onboard_limit,
        concurrency=concurrency,
    )

    console.print(f"\n[bold]Discovery complete[/bold] in {stats.duration_seconds:.0f}s")
    console.print(f"  Seeds collected: {stats.seeds_collected}")
    console.print(f"  Classified: {stats.candidates_classified} ({stats.has_events} have events)")
    console.print(f"  Classification failed: {orch.classify_failures}")
    if orch.classify_stopped:
        console.print(f"  [red bold]Classification stopped calling Claude:[/red bold] {orch.classify_stopped}")
    console.print(f"  [green]Auto-enabled: {stats.auto_enabled}[/green]")
    console.print(f"  [yellow]Needs tuning: {stats.needs_tuning}[/yellow]")
    console.print(f"  Skipped: {stats.skipped}")


@discover_app.command("status")
def discover_status(
    country: str = typer.Option("finland", "--country", help="Country ID (e.g. finland, estonia)"),
    config_dir: str = typer.Option("config/sources", "--config", "-c"),
):
    """Show discovery pipeline status."""
    from events.discovery.orchestrator import DiscoveryOrchestrator

    orch = DiscoveryOrchestrator(config_dir=config_dir, country_id=country)
    _print_discovery_status(orch)


@discover_app.command("reset-failed")
def discover_reset_failed(
    country: str = typer.Option("finland", "--country", help="Country ID (e.g. finland, estonia)"),
    config_dir: str = typer.Option("config/sources", "--config", "-c"),
):
    """Put classify_failed candidates back to new, so the next classify tries them again."""
    from events.discovery.orchestrator import DiscoveryOrchestrator

    orch = DiscoveryOrchestrator(config_dir=config_dir, country_id=country)
    count = orch.reset_classify_failed()
    console.print(f"Reset [bold]{count}[/bold] classify_failed candidate(s) to new ({country})")
    _print_discovery_status(orch)


@discover_app.command("add-urls")
def discover_add_urls(
    file: str = typer.Argument(..., help="Text file with one URL per line"),
    source: str = typer.Option("manual", help="Source label for these URLs"),
    country: str = typer.Option("finland", "--country", help="Country ID (e.g. finland, estonia)"),
    config_dir: str = typer.Option("config/sources", "--config", "-c"),
):
    """Add URLs from a text file to the candidate pool."""
    from events.discovery.orchestrator import DiscoveryOrchestrator

    urls = [line.strip() for line in Path(file).read_text().splitlines() if line.strip()]
    orch = DiscoveryOrchestrator(config_dir=config_dir, country_id=country)
    count = orch.add_urls(urls, source=source)
    console.print(f"Added [bold]{count}[/bold] new URLs from {file}")


def _print_discovery_status(orch):
    """Print a status summary table."""

    counts = orch.get_status_counts()
    total = sum(counts.values())

    table = Table(title=f"Discovery pool ({total} total)")
    table.add_column("Status")
    table.add_column("Count", justify="right")

    status_order = [
        "new", "has_events", "no_events", "classify_failed",
        "configured", "auto_enabled", "needs_tuning", "skipped",
    ]
    for status in status_order:
        count = counts.get(status, 0)
        if count > 0:
            table.add_row(status, str(count))

    console.print(table)


# ---------------------------------------------------------------------------
# Health commands
# ---------------------------------------------------------------------------


@app.command()
def health(
    auto_fix: bool = typer.Option(False, "--auto-fix", help="Auto-disable sources with 3+ consecutive failures"),
    history: str = typer.Option(None, "--history", help="Show run history for a specific source ID"),
    report: bool = typer.Option(False, "--report", help="Output JSON health report to stdout"),
    check_urls: bool = typer.Option(False, "--check-urls", help="Check URL reachability for all enabled sources"),
    limit: int = typer.Option(10, "--limit", help="Number of entries to show / URLs to check"),
    silent_days: int = typer.Option(
        30, "--silent-days", min=1,
        help="Report enabled sources whose runs brought no event for this many days",
    ),
    config_dir: str = typer.Option("config/sources", "--config", "-c"),
    dsn: str = typer.Option(None, "--dsn"),
):
    """Source health dashboard — show failing, stale, silent and degrading sources."""
    asyncio.run(_health(auto_fix, history, report, check_urls, limit, config_dir, dsn, silent_days))


def _print_silent(silent: list[dict], days: int) -> None:
    """Table of the sources that brought no event for `days` days (report only)."""
    if not silent:
        return
    console.print()
    table = Table(title=f"Silent sources: no event in {days} days ({len(silent)}, not switched off)")
    table.add_column("Source", style="bold", max_width=35)
    table.add_column("Extract")
    table.add_column("Last event seen")
    table.add_column(f"Runs in {days} d", justify="right")
    for r in silent:
        table.add_row(
            r["source_id"][:35],
            r.get("extract_method", ""),
            time_ago(r["last_events_at"]) if r.get("last_events_at") else "never",
            str(r.get("recent_runs", 0)),
        )
    console.print(table)


async def _health(
    auto_fix: bool, history: str | None, report: bool, check_urls: bool, limit: int,
    config_dir: str, dsn: str | None, silent_days: int = 30,
):
    from events.db import EventDatabase
    from events.maintenance import HealthChecker

    db = EventDatabase(dsn=get_dsn(dsn))
    await db.connect()

    try:
        checker = HealthChecker(db=db, config_dir=config_dir, silent_days=silent_days)

        # Mode: show history for a specific source
        if history:
            runs = await checker.get_source_history(history, limit=limit)
            if not runs:
                console.print(f"[yellow]No run history for source: {history}[/yellow]")
                return

            table = Table(title=f"Run history: {history} (last {len(runs)})")
            table.add_column("Time")
            table.add_column("Duration", justify="right")
            table.add_column("Raw", justify="right")
            table.add_column("New", justify="right", style="green")
            table.add_column("Dups", justify="right")
            table.add_column("Errors", justify="right", style="red")
            table.add_column("Status")

            for r in runs:
                ago = time_ago(r["started_at"])
                status_str = "[green]OK[/green]" if r["success"] else "[red]FAIL[/red]"
                err_detail = ""
                if r.get("errors"):
                    err_detail = f" ({r['errors'][0][:40]}...)" if len(r['errors'][0]) > 40 else f" ({r['errors'][0]})"
                table.add_row(
                    ago,
                    f"{r['duration_secs']:.1f}s" if r["duration_secs"] else "-",
                    str(r["raw_count"]),
                    str(r["new_count"]),
                    str(r["duplicate_count"]),
                    str(r["error_count"]) + err_detail,
                    status_str,
                )

            console.print(table)
            return

        # Mode: auto-fix chronic failures
        if auto_fix:
            disabled = await checker.disable_chronic_failures()
            if disabled:
                console.print(f"[yellow]Disabled {len(disabled)} chronic failure(s):[/yellow]")
                for sid in disabled:
                    console.print(f"  - {sid}")
            else:
                console.print("[green]No chronic failures to fix.[/green]")
            # The scheduled health run is this mode: name the silent sources here
            # too, so a feed that keeps answering nothing shows up in its log.
            _print_silent(await checker.get_silent_sources(), silent_days)
            return

        # Mode: JSON health report
        if report:
            stats = await checker.check_all()
            report_data = checker.generate_report(stats)
            print(json.dumps(report_data, indent=2, ensure_ascii=False))
            return

        # Mode: URL reachability check
        if check_urls:
            console.print(f"Checking source URLs (limit={limit})...")
            results = await checker.check_urls(limit=limit)
            table = Table(title=f"URL Reachability ({len(results)} checked)")
            table.add_column("Source", style="bold", max_width=35)
            table.add_column("URL", max_width=40)
            table.add_column("Status", justify="right")
            table.add_column("Result")

            for r in results:
                if r["reachable"]:
                    result_str = "[green]OK[/green]"
                else:
                    result_str = f"[red]{r.get('error', 'HTTP ' + str(r.get('status_code', '?')))}[/red]"
                table.add_row(
                    r["source_id"][:35],
                    r["url"][:40],
                    str(r.get("status_code") or "-"),
                    result_str,
                )

            reachable = sum(1 for r in results if r["reachable"])
            console.print(table)
            console.print(f"\n  Reachable: [green]{reachable}[/green]  Unreachable: [red]{len(results) - reachable}[/red]")
            return

        # Default mode: health dashboard
        stats = await checker.check_all()
        summary = stats["summary"]

        # Overall stats
        console.print("\n[bold]Source Health[/bold]")
        console.print(
            f"  Healthy: [green]{stats['healthy']}[/green]  "
            f"Failing: [red]{stats['failing']}[/red]  "
            f"Stale: [yellow]{stats['stale']}[/yellow]  "
            f"Silent: [yellow]{stats['silent_count']}[/yellow]  "
            f"Total: {stats['total_sources']}"
        )

        if stats["chronic_failures"] > 0:
            console.print(f"  [red bold]Chronic failures ({stats['chronic_failures']})[/red bold] — run with --auto-fix to disable")

        # Failing sources table
        failing = [r for r in summary if r.get("consecutive_failures", 0) > 0]
        if failing:
            console.print()
            table = Table(title=f"Failing sources ({len(failing)})")
            table.add_column("Source", style="bold", max_width=35)
            table.add_column("Consecutive", justify="right", style="red")
            table.add_column("Success %", justify="right")
            table.add_column("Avg raw", justify="right")
            table.add_column("Last run")
            table.add_column("Last error", max_width=50)

            for r in failing:
                err_text = ""
                if r.get("last_errors"):
                    err_text = r["last_errors"][0][:50]
                table.add_row(
                    r["source_id"][:35],
                    str(r["consecutive_failures"]),
                    f"{r['success_pct']}%",
                    str(r["avg_raw"]),
                    time_ago(r["last_run"]),
                    err_text,
                )

            console.print(table)

        _print_silent(stats["silent"], silent_days)

        # Top healthy sources (by volume)
        healthy_sources = [r for r in summary if r.get("consecutive_failures", 0) == 0 and r.get("avg_raw", 0) > 0]
        if healthy_sources:
            top = sorted(healthy_sources, key=lambda r: float(r.get("avg_new", 0)), reverse=True)[:10]
            console.print()
            table = Table(title="Top 10 sources by avg new events")
            table.add_column("Source", style="bold", max_width=35)
            table.add_column("Success %", justify="right", style="green")
            table.add_column("Avg raw", justify="right")
            table.add_column("Avg new", justify="right", style="green")
            table.add_column("Runs", justify="right")

            for r in top:
                table.add_row(
                    r["source_id"][:35],
                    f"{r['success_pct']}%",
                    str(r["avg_raw"]),
                    str(r["avg_new"]),
                    str(r["total_runs"]),
                )

            console.print(table)

    finally:
        await db.close()


# ---------------------------------------------------------------------------
# Self-healing commands
# ---------------------------------------------------------------------------


@app.command()
def heal(
    source: list[str] = typer.Option(None, "--source", "-s", help="Heal specific source ID(s)"),
    dry_run: bool = typer.Option(False, "--dry-run", help="Diagnose and validate but don't apply changes"),
    max_sources: int = typer.Option(10, "--max", help="Max sources to heal"),
    config_dir: str = typer.Option("config/sources", "--config", "-c"),
    dsn: str = typer.Option(None, "--dsn"),
    report: bool = typer.Option(False, "--report", help="Output JSON report to stdout"),
    timeout: int = typer.Option(120, "--timeout", help="Claude Code diagnosis timeout (seconds)"),
):
    """Self-healing — detect failing sources, diagnose via Claude Code, and auto-repair."""
    asyncio.run(_heal(source, dry_run, max_sources, config_dir, dsn, report, timeout))


async def _heal(
    source_ids: list[str] | None,
    dry_run: bool,
    max_sources: int,
    config_dir: str,
    dsn: str | None,
    report: bool,
    timeout: int,
):
    from events.db import EventDatabase
    from events.healing.healer import SourceHealer

    db = EventDatabase(dsn=get_dsn(dsn))
    await db.connect()

    try:
        healer = SourceHealer(
            db=db,
            config_dir=config_dir,
            max_heal=max_sources,
            claude_timeout=timeout,
        )

        if dry_run:
            console.print("[yellow]Dry-run mode — will diagnose and validate but not apply changes[/yellow]\n")

        healing_report = await healer.run(source_ids=source_ids, dry_run=dry_run)

        # JSON report mode
        if report:
            report_data = {
                "started_at": healing_report.started_at.isoformat(),
                "completed_at": healing_report.completed_at.isoformat(),
                "candidates_found": healing_report.candidates_found,
                "healed": [r.model_dump(mode="json") for r in healing_report.healed],
                "failed": [r.model_dump(mode="json") for r in healing_report.failed],
                "flagged": [r.model_dump(mode="json") for r in healing_report.flagged],
                "skipped": [r.model_dump(mode="json") for r in healing_report.skipped],
            }
            print(json.dumps(report_data, indent=2, ensure_ascii=False, default=str))
            return

        # Rich console output
        console.print("[bold]Self-Healing Report[/bold]")
        console.print(f"  Candidates found: {healing_report.candidates_found}")

        if healing_report.healed:
            console.print(f"\n[green bold]Healed ({len(healing_report.healed)}):[/green bold]")
            for r in healing_report.healed:
                console.print(f"  [green]✓[/green] {r.source_id} — {r.reason} ({r.dry_run_events} events)")

        if healing_report.flagged:
            console.print(f"\n[yellow bold]Flagged for human review ({len(healing_report.flagged)}):[/yellow bold]")
            for r in healing_report.flagged:
                console.print(f"  [yellow]?[/yellow] {r.source_id} — {r.reason}")

        if healing_report.failed:
            console.print(f"\n[red bold]Failed ({len(healing_report.failed)}):[/red bold]")
            for r in healing_report.failed:
                console.print(f"  [red]✗[/red] {r.source_id} — {r.reason}")

        if healing_report.skipped:
            console.print(f"\n[dim]Skipped ({len(healing_report.skipped)}):[/dim]")
            for r in healing_report.skipped:
                console.print(f"  [dim]-[/dim] {r.source_id} — {r.reason}")

        if healing_report.candidates_found == 0:
            console.print("\n[green]No sources need healing.[/green]")

    finally:
        await db.close()


# ---------------------------------------------------------------------------
# Expand commands — country expansion tools
# ---------------------------------------------------------------------------

expand_app = typer.Typer(name="expand", help="Country expansion tools — scan, probe, and onboard new countries.")
app.add_typer(expand_app)


@expand_app.command("scan-municipalities")
def expand_scan_municipalities(
    country: str = typer.Option(..., "--country", help="Country ID (e.g., 'estonia')"),
    limit: int = typer.Option(None, help="Max municipalities to scan"),
    add_to_pool: bool = typer.Option(True, help="Add found URLs to discovery pool"),
    config_dir: str = typer.Option("config/sources", "--config", "-c"),
):
    """Scan municipality websites for event pages in a given country."""
    asyncio.run(_expand_scan_municipalities(country, limit, add_to_pool, config_dir))


async def _expand_scan_municipalities(
    country_id: str, limit: int | None, add_to_pool: bool, config_dir: str
):
    from events.expansion.municipality_scanner import MunicipalityScanner

    scanner = MunicipalityScanner(country_id=country_id)
    report = await scanner.scan_all(limit=limit)

    # Display results
    table = Table(title=f"Municipality scan: {country_id} ({report.total_municipalities} scanned)")
    table.add_column("Municipality", style="bold")
    table.add_column("URLs found", justify="right")
    table.add_column("Event pages")

    for r in report.results:
        if r.urls_found:
            table.add_row(
                r.municipality,
                str(len(r.urls_found)),
                "\n".join(r.urls_found[:3]) + ("..." if len(r.urls_found) > 3 else ""),
            )

    console.print(table)
    console.print(f"\n[bold]{report.total_urls_found}[/bold] event page URLs found across {report.total_municipalities} municipalities")

    # Add to discovery pool
    if add_to_pool and report.total_urls_found > 0:
        from events.discovery.orchestrator import DiscoveryOrchestrator

        all_urls = []
        for r in report.results:
            all_urls.extend(r.urls_found)

        orch = DiscoveryOrchestrator(config_dir=config_dir)
        count = orch.add_urls(all_urls, source=f"municipality-scan-{country_id}")
        console.print(f"[green]{count}[/green] new URLs added to discovery pool")


@expand_app.command("list-countries")
def expand_list_countries():
    """List available country configurations."""
    from events.config import COUNTRY_DIR

    table = Table(title="Available countries")
    table.add_column("ID", style="bold")
    table.add_column("Name")
    table.add_column("Languages")
    table.add_column("Municipalities")
    table.add_column("Event paths")
    table.add_column("Categories")

    for path in sorted(COUNTRY_DIR.glob("*.yaml")):
        try:
            from events.country import load_country
            c = load_country(path.stem)
            table.add_row(
                c.id,
                c.name,
                ", ".join(c.languages),
                str(len(c.discovery.municipalities)),
                str(len(c.discovery.event_paths)),
                str(len(c.category_keywords)),
            )
        except Exception as e:
            table.add_row(path.stem, f"[red]Error: {e}[/red]", "", "", "", "")

    console.print(table)


# ---------------------------------------------------------------------------
# Outreach commands — contact orgs for API/iCal access
# ---------------------------------------------------------------------------

outreach_app = typer.Typer(name="outreach", help="Contact orgs to request API/iCal access.")
app.add_typer(outreach_app)


@outreach_app.command("targets")
def outreach_targets(
    country: str = typer.Option(None, "--country", help="Filter by country ID (e.g., 'FI')"),
    limit: int = typer.Option(50, "--limit", "-n"),
    dsn: str = typer.Option(None, "--dsn"),
):
    """List LLM/smart sources that haven't been contacted yet."""
    asyncio.run(_outreach_targets(country, limit, dsn))


async def _outreach_targets(country: str | None, limit: int, dsn: str | None):
    from events.db import EventDatabase

    db = EventDatabase(dsn=get_dsn(dsn))
    await db.connect()

    try:
        rows = await db.get_llm_sources_for_outreach(country_id=country, limit=limit)

        if not rows:
            console.print("[yellow]No LLM/smart sources without outreach found.[/yellow]")
            return

        table = Table(title=f"Outreach targets ({len(rows)})")
        table.add_column("Source ID", style="bold")
        table.add_column("Name")
        table.add_column("Extract")
        table.add_column("City")
        table.add_column("URL", max_width=50)

        for row in rows:
            table.add_row(
                row["source_id"],
                row["name"] or "",
                row["extract_method"] or "",
                row["default_city"] or "",
                row["url"] or "",
            )

        console.print(table)
    finally:
        await db.close()


@outreach_app.command("research")
def outreach_research(
    source: list[str] = typer.Option(None, "--source", "-s", help="Specific source ID(s)"),
    country: str = typer.Option(None, "--country", help="Research targets for this country"),
    limit: int = typer.Option(5, "--limit", "-n"),
    dry_run: bool = typer.Option(False, "--dry-run", help="Research only, don't draft emails"),
    timeout: int = typer.Option(120, "--timeout", help="Claude Code timeout (seconds)"),
    dsn: str = typer.Option(None, "--dsn"),
):
    """Research organizations and draft outreach emails."""
    asyncio.run(_outreach_research(source, country, limit, dry_run, timeout, dsn))


async def _outreach_research(
    source_ids: list[str] | None,
    country: str | None,
    limit: int,
    dry_run: bool,
    timeout: int,
    dsn: str | None,
):
    from events.db import EventDatabase
    from events.outreach.researcher import research_org
    from events.outreach.drafter import draft_email

    db = EventDatabase(dsn=get_dsn(dsn))
    await db.connect()

    try:
        # Get targets
        if source_ids:
            targets = []
            for sid in source_ids:
                async with db._pool.acquire() as conn:
                    row = await conn.fetchrow(
                        "SELECT source_id, name, url, extract_method, default_city, tags "
                        "FROM source_inventory WHERE source_id = $1", sid,
                    )
                    if row:
                        targets.append(dict(row))
        else:
            targets = await db.get_llm_sources_for_outreach(country_id=country, limit=limit)

        if not targets:
            console.print("[yellow]No targets found.[/yellow]")
            return

        console.print(f"Researching {len(targets)} target(s)...\n")

        for target in targets:
            sid = target["source_id"]
            console.print(f"[bold]{sid}[/bold] — {target.get('name', '')}")

            # Step 1: Research
            result = await research_org(
                source_id=sid,
                source_url=target.get("url", ""),
                org_name=target.get("name", sid),
                country_id=country or "FI",
                timeout=timeout,
            )
            console.print(f"  Contact: {result.contact_email or '[not found]'}")
            console.print(f"  Platform: {result.platform or '[unknown]'}")
            if result.research_notes:
                console.print(f"  Notes: {result.research_notes[:100]}")

            if dry_run:
                console.print("  [yellow]Dry-run — skipping draft and DB write[/yellow]\n")
                continue

            # Step 2: Draft email
            subject, body = await draft_email(
                target=result,
                timeout=timeout,
            )
            console.print(f"  Draft: {subject}")

            # Step 3: Save to DB
            outreach_id = await db.record_outreach(
                source_id=sid,
                org_name=result.org_name,
                org_url=result.org_url,
                contact_email=result.contact_email,
                platform=result.platform,
                country_id=result.country_id,
                subject=subject,
                body=body,
                language=_country_language(result.country_id),
                status="drafted",
                research_notes=result.research_notes,
            )
            console.print(f"  [green]Saved as outreach #{outreach_id}[/green]\n")

    finally:
        await db.close()


@outreach_app.command("drafts")
def outreach_drafts(
    country: str = typer.Option(None, "--country"),
    limit: int = typer.Option(20, "--limit", "-n"),
    dsn: str = typer.Option(None, "--dsn"),
):
    """Show pending email drafts."""
    asyncio.run(_outreach_drafts(country, limit, dsn))


async def _outreach_drafts(country: str | None, limit: int, dsn: str | None):
    from events.db import EventDatabase

    db = EventDatabase(dsn=get_dsn(dsn))
    await db.connect()

    try:
        rows = await db.get_outreach(status="drafted", country_id=country, limit=limit)

        if not rows:
            console.print("[yellow]No pending drafts.[/yellow]")
            return

        for row in rows:
            console.print(f"\n[bold]#{row['id']}[/bold] — {row['source_id']}")
            console.print(f"  To: {row['contact_email'] or '[no contact]'}")
            console.print(f"  Subject: {row['subject']}")
            console.print(f"  Body preview: {(row['body'] or '')[:200]}...")
    finally:
        await db.close()


@outreach_app.command("send")
def outreach_send(
    source: list[str] = typer.Option(None, "--source", "-s", help="Send draft for specific source(s)"),
    limit: int = typer.Option(10, "--limit", "-n"),
    dsn: str = typer.Option(None, "--dsn"),
):
    """Send drafted emails to your inbox for review and forwarding."""
    asyncio.run(_outreach_send(source, limit, dsn))


async def _outreach_send(source_ids: list[str] | None, limit: int, dsn: str | None):
    import os
    from events.db import EventDatabase
    from events.outreach.mailer import send_draft_to_user

    db = EventDatabase(dsn=get_dsn(dsn))
    await db.connect()

    user_email = os.environ.get("OUTREACH_USER_EMAIL")
    if not user_email:
        console.print("[red]Set OUTREACH_USER_EMAIL in .env[/red]")
        return

    try:
        rows = await db.get_outreach(status="drafted", limit=limit)
        if source_ids:
            rows = [r for r in rows if r["source_id"] in source_ids]

        if not rows:
            console.print("[yellow]No drafts to send.[/yellow]")
            return

        from events.outreach.mailer import get_smtp_config
        smtp_config = get_smtp_config()

        sent = 0
        for row in rows:
            try:
                await send_draft_to_user(row, user_email, smtp_config)
                from datetime import datetime, timezone
                await db.update_outreach(
                    row["id"],
                    status="sent_to_user",
                    sent_at=datetime.now(timezone.utc),
                )
                console.print(f"[green]Sent[/green] #{row['id']} ({row['source_id']}) → {user_email}")
                sent += 1
            except Exception as e:
                console.print(f"[red]Failed[/red] #{row['id']}: {e}")

        console.print(f"\n{sent}/{len(rows)} drafts sent to {user_email}")
    finally:
        await db.close()


@outreach_app.command("check-replies")
def outreach_check_replies(
    dsn: str = typer.Option(None, "--dsn"),
):
    """Poll IMAP inbox for forwarded org replies and process them."""
    asyncio.run(_outreach_check_replies(dsn))


async def _outreach_check_replies(dsn: str | None):
    from events.db import EventDatabase
    from events.outreach.mailer import poll_inbox, get_imap_config
    from events.outreach.reply_processor import process_reply

    db = EventDatabase(dsn=get_dsn(dsn))
    await db.connect()

    try:
        imap_config = get_imap_config()
        if not imap_config["user"]:
            console.print("[red]Set OUTREACH_IMAP_USER in .env[/red]")
            return

        replies = await poll_inbox(imap_config)

        if not replies:
            console.print("No new replies.")
            return

        console.print(f"Found {len(replies)} new reply(ies)\n")

        for reply in replies:
            result = await process_reply(reply, db)
            status = "[green]onboarded[/green]" if result.onboarded else "[yellow]replied[/yellow]"
            console.print(f"  {status} — {result.source_id}: {result.reply_summary[:80]}")
            if result.api_url:
                console.print(f"    API: {result.api_url}")
            if result.ical_url:
                console.print(f"    iCal: {result.ical_url}")
    finally:
        await db.close()


@outreach_app.command("status")
def outreach_status(
    dsn: str = typer.Option(None, "--dsn"),
):
    """Show outreach status dashboard."""
    asyncio.run(_outreach_status(dsn))


async def _outreach_status(dsn: str | None):
    from events.db import EventDatabase

    db = EventDatabase(dsn=get_dsn(dsn))
    await db.connect()

    try:
        stats = await db.get_outreach_stats()
        total_targets = await db.get_llm_sources_for_outreach(limit=9999)

        table = Table(title="Outreach Status")
        table.add_column("Stage", style="bold")
        table.add_column("Count", justify="right")

        table.add_row("Targets (not contacted)", str(len(total_targets)))
        for status in ["researched", "drafted", "sent_to_user", "replied", "onboarded", "declined"]:
            count = stats.get(status, 0)
            style = "green" if status == "onboarded" else ""
            table.add_row(status.replace("_", " ").title(), f"[{style}]{count}[/{style}]" if style else str(count))

        console.print(table)
    finally:
        await db.close()


def _country_language(country_id: str) -> str:
    """Get primary language for a country."""
    try:
        from events.country import load_country
        country = load_country(country_id.lower() if len(country_id) <= 3 else country_id)
        return country.languages[0] if country.languages else "en"
    except Exception:
        mapping = {"FI": "fi", "EE": "et", "SE": "sv", "NO": "no"}
        return mapping.get(country_id.upper(), "en")


@app.command()
def serve(
    host: str = typer.Option("0.0.0.0", "--host", help="Bind address"),
    port: int = typer.Option(8000, "--port", "-p", help="Port"),
    reload: bool = typer.Option(False, "--reload", help="Auto-reload on code changes"),
):
    """Start the REST API server."""
    import uvicorn
    console.print(f"Starting API server on [bold]{host}:{port}[/bold]")
    console.print(f"Docs at [link]http://localhost:{port}/docs[/link]")
    uvicorn.run(
        "events.api:app",
        host=host,
        port=port,
        reload=reload,
    )


if __name__ == "__main__":
    app()

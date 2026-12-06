"""Tests for CLI commands."""

from __future__ import annotations

from typing import ClassVar
from unittest.mock import patch

import pytest
import typer

from events.cli import _init_db


class FakeDb:
    instances: ClassVar[list[FakeDb]] = []

    def __init__(self, dsn: str) -> None:
        self.fts_by_source = None
        FakeDb.instances.append(self)

    async def connect(self) -> None: ...

    async def close(self) -> None: ...

    async def init_schema(self, fts_by_source=None) -> None:
        self.fts_by_source = fts_by_source


def _source(path, sid: str, country: str | None) -> None:
    location = f"location: {{country: {country}}}\n" if country else ""
    path.joinpath(f"{sid}.yaml").write_text(
        f"id: {sid}\nname: {sid}\nurl: https://{sid}.example/\n"
        f"fetch: {{method: http}}\nextract: {{method: llm}}\n{location}enabled: false\n"
    )


@pytest.mark.asyncio
async def test_init_db_hands_each_sources_country_configuration_to_the_backfill(tmp_path):
    # Disabled sources count too: their events are still in the table.
    _source(tmp_path, "ee-club", "estonia")
    _source(tmp_path, "fi-club", None)
    _source(tmp_path, "lv-club", "latvia")
    FakeDb.instances.clear()
    with patch("events.db.EventDatabase", FakeDb):
        await _init_db("postgresql://unused", str(tmp_path))
    assert FakeDb.instances[0].fts_by_source == {
        "ee-club": "simple", "fi-club": "finnish", "lv-club": "simple",
    }


@pytest.mark.asyncio
async def test_init_db_without_source_configs_stops_before_the_database(tmp_path):
    FakeDb.instances.clear()
    with patch("events.db.EventDatabase", FakeDb), pytest.raises(typer.Exit):
        await _init_db("postgresql://unused", str(tmp_path / "missing"))
    assert FakeDb.instances == []


def test_validate_refuses_a_country_without_a_time_zone(tmp_path):
    # Without the key the model's default "UTC" applies, and every iCal time that
    # carries a zone is then stored in UTC for that country's sources.
    from typer.testing import CliRunner

    from events.cli import app

    sources, countries = tmp_path / "sources", tmp_path / "countries"
    sources.mkdir()
    countries.mkdir()
    _source(sources, "fi-club", None)
    (countries / "finland.yaml").write_text("id: finland\nname: Finland\nfts_config: finnish\n")

    refused = CliRunner().invoke(app, ["validate", "--config", str(sources), "--countries", str(countries)])
    assert refused.exit_code == 1
    assert "finland.yaml" in refused.output
    assert "timezone" in refused.output


def test_validate_refuses_a_country_with_an_unknown_fts_config(tmp_path):
    from typer.testing import CliRunner

    from events.cli import app

    sources, countries = tmp_path / "sources", tmp_path / "countries"
    sources.mkdir()
    countries.mkdir()
    _source(sources, "fi-club", None)
    (countries / "finland.yaml").write_text(
        "id: finland\nname: Finland\ntimezone: Europe/Helsinki\nfts_config: finnish\n"
    )
    runner = CliRunner()

    ok = runner.invoke(app, ["validate", "--config", str(sources), "--countries", str(countries)])
    assert ok.exit_code == 0, ok.output

    (countries / "bogus.yaml").write_text(
        "id: bogus\nname: Bogus\ntimezone: Europe/Helsinki\nfts_config: bogus\n"
    )
    refused = runner.invoke(app, ["validate", "--config", str(sources), "--countries", str(countries)])
    assert refused.exit_code == 1
    assert "bogus.yaml" in refused.output


class RecomputeDb:
    result = None
    calls: ClassVar[list[dict]] = []

    def __init__(self, dsn: str) -> None:
        self.applies: list[bool] = []

    async def connect(self) -> None: ...

    async def close(self) -> None: ...

    async def recompute_dedup_keys(self, apply: bool, zone, confirm_zone: bool):
        RecomputeDb.calls.append({"apply": apply, "zone": zone.key, "confirm_zone": confirm_zone})
        RecomputeDb.result.zone = zone.key
        RecomputeDb.result.zone_confirmed = confirm_zone
        RecomputeDb.result.applied = apply and not RecomputeDb.result.refused
        return RecomputeDb.result


def _recompute(args: list[str], zone: list[str] | None = None, **found):
    from typer.testing import CliRunner

    from events.cli import app
    from events.db import DedupKeyRecompute

    found.setdefault("zone_checked", True)
    RecomputeDb.result = DedupKeyRecompute(**found)
    RecomputeDb.calls = []
    zone = ["--timezone", "Europe/Helsinki"] if zone is None else zone
    with patch("events.db.EventDatabase", RecomputeDb):
        return CliRunner().invoke(
            app,
            ["recompute-dedup-keys", "--dsn", "postgresql://unused", *zone, *args],
            env={"NO_COLOR": "1", "TERM": "dumb"},
        )


def test_recompute_dedup_keys_dry_run_reports_what_would_change():
    out = _recompute(["--dry-run"], rows=5, changes={1: "a", 2: "b"})
    assert out.exit_code == 0, out.output
    assert "5 rows" in out.output
    assert "2 would get the key with the start time" in out.output
    assert "0 collide" in out.output
    assert RecomputeDb.result.applied is False


def test_recompute_dedup_keys_real_run_reports_what_changed():
    out = _recompute([], rows=5, changes={1: "a", 2: "b"})
    assert out.exit_code == 0, out.output
    assert "2 changed" in out.output
    assert RecomputeDb.result.applied is True


def test_recompute_dedup_keys_stops_on_a_collision():
    out = _recompute([], rows=2, changes={1: "a"}, collisions=[1, 2])
    assert out.exit_code == 1
    assert "2 collide" in out.output
    assert "Nothing was changed" in out.output


def test_recompute_dedup_keys_needs_a_time_zone():
    out = _recompute([], zone=[], rows=5, changes={1: "a"})
    assert out.exit_code == 2
    assert "--timezone" in out.output
    assert RecomputeDb.calls == []


def test_recompute_dedup_keys_refuses_a_zone_that_is_not_iana():
    out = _recompute([], zone=["--timezone", "Europe/Kuopio"], rows=5, changes={1: "a"})
    assert out.exit_code == 2
    assert "not an IANA time zone name" in out.output
    assert RecomputeDb.calls == []


def test_recompute_dedup_keys_dry_run_prints_sample_rows():
    from datetime import UTC, datetime

    samples = [
        {"id": 7, "title": "Alkeiskurssi", "stored": datetime(2026, 12, 1, 16, tzinfo=UTC),
         "wall": datetime(2026, 12, 1, 18)},
    ]
    out = _recompute(["--dry-run"], rows=1, changes={7: "a"}, samples=samples)
    assert out.exit_code == 0, out.output
    assert "1 rows read in Europe/Helsinki" in out.output
    assert "id 7: 2026-12-01T16:00:00+00:00 -> 2026-12-01 18:00  Alkeiskurssi" in out.output
    assert RecomputeDb.calls == [{"apply": False, "zone": "Europe/Helsinki", "confirm_zone": False}]


def test_recompute_dedup_keys_stops_when_the_data_cannot_check_the_zone():
    out = _recompute([], rows=3, changes={1: "a"}, zone_checked=False)
    assert out.exit_code == 1
    assert "--confirm-timezone" in out.output
    assert "Nothing was changed" in out.output
    assert RecomputeDb.result.applied is False


def test_recompute_dedup_keys_writes_with_the_confirmation():
    out = _recompute(["--confirm-timezone"], rows=3, changes={1: "a"}, zone_checked=False)
    assert out.exit_code == 0, out.output
    assert "confirmed by --confirm-timezone, not by the data" in out.output
    assert RecomputeDb.calls == [{"apply": True, "zone": "Europe/Helsinki", "confirm_zone": True}]
    assert RecomputeDb.result.applied is True


def test_recompute_dedup_keys_lists_the_colliding_rows_and_the_remedy():
    from datetime import UTC, datetime

    stored, wall = datetime(2026, 12, 1, 16, tzinfo=UTC), datetime(2026, 12, 1, 18)
    rows = [
        {"id": 12, "title": "Alkeiskurssi", "stored": stored, "wall": wall, "key": "k", "form": "new"},
        {"id": 40, "title": "Alkeiskurssi", "stored": stored, "wall": wall, "key": "k", "form": "old"},
    ]
    out = _recompute([], rows=2, changes={40: "k"}, collisions=[12, 40], collision_rows=rows)
    assert out.exit_code == 1
    assert "id 12 (new-form key): 2026-12-01T16:00:00+00:00 -> 2026-12-01 18:00  Alkeiskurssi" in out.output
    assert "id 40 (old-form key): 2026-12-01T16:00:00+00:00 -> 2026-12-01 18:00  Alkeiskurssi" in out.output
    assert "DELETE FROM events WHERE id IN (40);" in out.output
    assert "docs/DEPLOYMENT.md" in out.output
    assert "Nothing was changed" in out.output


def test_recompute_dedup_keys_gives_no_delete_for_a_collision_it_cannot_explain():
    from datetime import UTC, datetime

    stored, wall = datetime(2026, 12, 1, 16, tzinfo=UTC), datetime(2026, 12, 1, 18)
    rows = [
        {"id": 3, "title": "Muu", "stored": stored, "wall": wall, "key": "k", "form": "new"},
        {"id": 4, "title": "Muu", "stored": stored, "wall": wall, "key": "k", "form": "neither"},
    ]
    out = _recompute([], rows=2, collisions=[3, 4], collision_rows=rows, unreproducible=[4])
    assert out.exit_code == 1
    assert "id 4 (key of neither form)" in out.output
    assert "DELETE" not in out.output


class EmbedDb:
    result = None
    calls: ClassVar[list[dict]] = []

    def __init__(self, dsn: str) -> None: ...

    async def connect(self) -> None: ...

    async def close(self) -> None: ...

    async def recompute_embeddings(self, apply: bool, batch_size: int):
        EmbedDb.calls.append({"apply": apply, "batch_size": batch_size})
        EmbedDb.result.applied = apply
        return EmbedDb.result


def _recompute_embeddings(args: list[str], **found):
    from typer.testing import CliRunner

    from events.cli import app
    from events.db import EmbeddingRecompute

    EmbedDb.result = EmbeddingRecompute(**found)
    EmbedDb.calls = []
    with patch("events.db.EventDatabase", EmbedDb):
        return CliRunner().invoke(app, ["recompute-embeddings", "--dsn", "postgresql://unused", *args])


def test_recompute_embeddings_dry_run_counts_and_writes_nothing(monkeypatch):
    monkeypatch.delenv("EVENTS_EMBED_BATCH_SIZE", raising=False)
    out = _recompute_embeddings(["--dry-run"], rows=5, changed=3, empty=1)
    assert out.exit_code == 0, out.output
    assert "5 rows read: 3 would get the current embedding (1 had none), 2 already have it" in out.output
    assert EmbedDb.calls == [{"apply": False, "batch_size": 1000}]


def test_recompute_embeddings_real_run_reports_the_rows_it_changed(monkeypatch):
    monkeypatch.delenv("EVENTS_EMBED_BATCH_SIZE", raising=False)
    out = _recompute_embeddings([], rows=5, changed=3, empty=1)
    assert out.exit_code == 0, out.output
    assert "5 rows read: 3 changed (1 had none), 2 already have it" in out.output
    assert EmbedDb.calls == [{"apply": True, "batch_size": 1000}]


def test_recompute_embeddings_takes_the_batch_size_from_the_environment(monkeypatch):
    monkeypatch.setenv("EVENTS_EMBED_BATCH_SIZE", "250")
    assert _recompute_embeddings([], rows=0).exit_code == 0
    assert EmbedDb.calls == [{"apply": True, "batch_size": 250}]


def test_recompute_embeddings_batch_size_option_wins_over_the_environment(monkeypatch):
    monkeypatch.setenv("EVENTS_EMBED_BATCH_SIZE", "250")
    assert _recompute_embeddings(["--batch-size", "10"], rows=0).exit_code == 0
    assert EmbedDb.calls == [{"apply": True, "batch_size": 10}]


def test_recompute_embeddings_refuses_a_batch_size_below_one():
    out = _recompute_embeddings(["--batch-size", "0"], rows=0)
    assert out.exit_code == 2
    assert EmbedDb.calls == []

"""Tests for the self-healing pipeline."""

from __future__ import annotations

import json
from datetime import datetime, timezone, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import pytest_asyncio

from events.healing.models import HealAction, HealCandidate, HealResult, HealingReport
from events.healing.detector import find_heal_candidates, HEALABLE_CATEGORIES, SITE_DOWN_CATEGORIES
from events.healing.validator import validate_config
from events.healing.healer import SourceHealer


# ---------------------------------------------------------------------------
# Models
# ---------------------------------------------------------------------------


class TestHealAction:
    def test_enum_values(self):
        assert HealAction.UPDATE_CONFIG == "update_config"
        assert HealAction.DISABLE == "disable"
        assert HealAction.FLAG_HUMAN == "flag_human"
        assert HealAction.NO_ACTION == "no_action"


class TestHealCandidate:
    def test_minimal(self, tmp_path):
        c = HealCandidate(
            source_id="test-src",
            consecutive_failures=3,
            config_path=tmp_path / "test.yaml",
            config_yaml="id: test-src\nurl: https://example.com",
        )
        assert c.source_id == "test-src"
        assert c.error_category == "unknown"
        assert c.page_hash_changed is False
        assert c.last_errors == []


class TestHealResult:
    def test_defaults(self):
        r = HealResult(
            source_id="test-src",
            action=HealAction.NO_ACTION,
        )
        assert r.reason == ""
        assert r.new_config_yaml is None
        assert r.dry_run_passed is None


class TestHealingReport:
    def test_empty_report(self):
        now = datetime.now(timezone.utc)
        report = HealingReport(started_at=now, completed_at=now)
        assert report.candidates_found == 0
        assert report.healed == []
        assert report.failed == []


# ---------------------------------------------------------------------------
# Detector
# ---------------------------------------------------------------------------


class TestDetectorCategories:
    def test_healable_vs_site_down_disjoint(self):
        assert HEALABLE_CATEGORIES & SITE_DOWN_CATEGORIES == set()

    def test_parse_is_healable(self):
        assert "parse" in HEALABLE_CATEGORIES

    def test_timeout_not_healable(self):
        assert "timeout" not in HEALABLE_CATEGORIES
        assert "timeout" in SITE_DOWN_CATEGORIES


class TestFindHealCandidates:
    @pytest.mark.asyncio
    async def test_no_chronic_failures(self, tmp_path):
        db = AsyncMock()
        db.get_health_summary = AsyncMock(return_value=[
            {"source_id": "ok-src", "consecutive_failures": 0},
        ])
        result = await find_heal_candidates(db, config_dir=tmp_path)
        assert result == []

    @pytest.mark.asyncio
    async def test_filters_non_healable_categories(self, tmp_path):
        db = AsyncMock()
        db.get_health_summary = AsyncMock(return_value=[
            {
                "source_id": "timeout-src",
                "consecutive_failures": 5,
                "last_errors": ["httpx.ReadTimeout: timed out"],
            },
        ])
        result = await find_heal_candidates(db, config_dir=tmp_path)
        assert result == []

    @pytest.mark.asyncio
    async def test_finds_parse_failure_candidate(self, tmp_path):
        # Create a config file
        config = tmp_path / "broken-src.yaml"
        config.write_text("id: broken-src\nurl: https://example.com\nenabled: true\n")

        db = AsyncMock()
        db.get_health_summary = AsyncMock(return_value=[
            {
                "source_id": "broken-src",
                "consecutive_failures": 5,
                "last_errors": ["Failed to extract events from HTML"],
            },
        ])
        db.get_page_hash_status = AsyncMock(return_value={})

        result = await find_heal_candidates(db, config_dir=tmp_path)
        assert len(result) == 1
        assert result[0].source_id == "broken-src"
        assert result[0].error_category == "parse"

    @pytest.mark.asyncio
    async def test_skips_disabled_sources(self, tmp_path):
        config = tmp_path / "disabled-src.yaml"
        config.write_text("id: disabled-src\nurl: https://example.com\nenabled: false\n")

        db = AsyncMock()
        db.get_health_summary = AsyncMock(return_value=[
            {
                "source_id": "disabled-src",
                "consecutive_failures": 4,
                "last_errors": ["JSONDecodeError: Expecting value"],
            },
        ])
        db.get_page_hash_status = AsyncMock(return_value={})

        result = await find_heal_candidates(db, config_dir=tmp_path)
        assert result == []

    @pytest.mark.asyncio
    async def test_prioritizes_hash_changed(self, tmp_path):
        for name in ["src-a", "src-b"]:
            (tmp_path / f"{name}.yaml").write_text(
                f"id: {name}\nurl: https://example.com\nenabled: true\n"
            )

        now = datetime.now(timezone.utc)
        db = AsyncMock()
        db.get_health_summary = AsyncMock(return_value=[
            {"source_id": "src-a", "consecutive_failures": 3, "last_errors": ["parse error"]},
            {"source_id": "src-b", "consecutive_failures": 5, "last_errors": ["parse error"]},
        ])
        db.get_page_hash_status = AsyncMock(return_value={
            "src-a": {"last_changed": now - timedelta(days=1)},  # recently changed
            "src-b": {"last_changed": now - timedelta(days=30)},  # old change
        })

        result = await find_heal_candidates(db, config_dir=tmp_path)
        assert len(result) == 2
        # src-a should be first (hash changed recently)
        assert result[0].source_id == "src-a"
        assert result[0].page_hash_changed is True
        assert result[1].source_id == "src-b"
        assert result[1].page_hash_changed is False


# ---------------------------------------------------------------------------
# Validator
# ---------------------------------------------------------------------------


class TestValidateConfig:
    @pytest.mark.asyncio
    async def test_invalid_yaml(self):
        passed, count, errors = await validate_config("{{invalid: yaml: :", "test")
        assert passed is False
        assert "Invalid YAML" in errors[0]

    @pytest.mark.asyncio
    async def test_non_dict_yaml(self):
        passed, count, errors = await validate_config("- just\n- a\n- list", "test")
        assert passed is False
        assert "dict" in errors[0]

    @pytest.mark.asyncio
    async def test_source_id_changed(self):
        config = (
            "id: different-id\nname: Test\nurl: https://example.com\n"
            "location:\n  city: Helsinki\n  country: finland\n"
            "fetch:\n  method: http\n"
            "extract:\n  method: smart\n"
        )
        passed, count, errors = await validate_config(config, "original-id")
        assert passed is False
        assert "Source ID changed" in errors[0]


# ---------------------------------------------------------------------------
# Healer orchestrator
# ---------------------------------------------------------------------------


class TestSourceHealer:
    @pytest.mark.asyncio
    async def test_no_candidates(self, tmp_path):
        db = AsyncMock()
        db.get_health_summary = AsyncMock(return_value=[])

        healer = SourceHealer(db=db, config_dir=tmp_path)
        report = await healer.run()

        assert report.candidates_found == 0
        assert report.healed == []

    @pytest.mark.asyncio
    async def test_apply_config_creates_backup(self, tmp_path):
        config_path = tmp_path / "test-src.yaml"
        config_path.write_text("id: test-src\nold: config\n")

        candidate = HealCandidate(
            source_id="test-src",
            consecutive_failures=3,
            config_path=config_path,
            config_yaml="id: test-src\nold: config\n",
        )
        result = HealResult(
            source_id="test-src",
            action=HealAction.UPDATE_CONFIG,
            new_config_yaml="id: test-src\nnew: config\n",
        )

        db = AsyncMock()
        healer = SourceHealer(db=db, config_dir=tmp_path)
        await healer._apply_config(candidate, result)

        assert config_path.read_text() == "id: test-src\nnew: config\n"
        assert (tmp_path / "test-src.yaml.bak").read_text() == "id: test-src\nold: config\n"

    @pytest.mark.asyncio
    async def test_disable_source(self, tmp_path):
        config_path = tmp_path / "dead-src.yaml"
        config_path.write_text("id: dead-src\nurl: https://dead.example.com\nenabled: true\n")

        candidate = HealCandidate(
            source_id="dead-src",
            consecutive_failures=10,
            config_path=config_path,
            config_yaml=config_path.read_text(),
        )
        result = HealResult(
            source_id="dead-src",
            action=HealAction.DISABLE,
            reason="Domain is dead",
        )

        db = AsyncMock()
        healer = SourceHealer(db=db, config_dir=tmp_path)
        await healer._disable_source(candidate, result)

        import yaml
        data = yaml.safe_load(config_path.read_text())
        assert data["enabled"] is False

    @pytest.mark.asyncio
    async def test_build_candidate_missing_config(self, tmp_path):
        db = AsyncMock()
        healer = SourceHealer(db=db, config_dir=tmp_path)
        result = await healer._build_candidate("nonexistent")
        assert result is None

    @pytest.mark.asyncio
    async def test_forced_source_id(self, tmp_path):
        """When source_ids are provided, include them even if not auto-detected."""
        config_path = tmp_path / "forced-src.yaml"
        config_path.write_text("id: forced-src\nurl: https://example.com\n")

        db = AsyncMock()
        db.get_health_summary = AsyncMock(return_value=[])
        db.get_run_history = AsyncMock(return_value=[
            {"success": False, "errors": ["parse error"]},
        ])
        db.record_heal_action = AsyncMock()

        healer = SourceHealer(db=db, config_dir=tmp_path)

        with patch("events.healing.healer.diagnose") as mock_diagnose:
            mock_diagnose.return_value = HealResult(
                source_id="forced-src",
                action=HealAction.FLAG_HUMAN,
                reason="Could not determine fix",
            )
            report = await healer.run(source_ids=["forced-src"])

        assert report.candidates_found == 1
        assert len(report.flagged) == 1
        assert report.flagged[0].source_id == "forced-src"

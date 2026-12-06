"""Data models for the self-healing pipeline."""

from __future__ import annotations

from datetime import UTC, datetime
from enum import Enum
from pathlib import Path

from pydantic import BaseModel, Field


class HealAction(str, Enum):
    UPDATE_CONFIG = "update_config"
    DISABLE = "disable"
    FLAG_HUMAN = "flag_human"
    NO_ACTION = "no_action"


class HealCandidate(BaseModel):
    """A source that may need healing."""
    source_id: str
    consecutive_failures: int
    last_errors: list[str] = Field(default_factory=list)
    error_category: str = "unknown"
    page_hash_changed: bool = False
    last_successful_run: datetime | None = None
    config_path: Path
    config_yaml: str
    source_url: str = ""


class HealResult(BaseModel):
    """Outcome of a single healing attempt."""
    source_id: str
    action: HealAction
    reason: str = ""
    new_config_yaml: str | None = None
    dry_run_passed: bool | None = None
    dry_run_events: int | None = None
    claude_output: str | None = None
    duration_seconds: float = 0.0
    timestamp: datetime = Field(default_factory=lambda: datetime.now(UTC))


class HealingReport(BaseModel):
    """Summary of a healing run."""
    started_at: datetime
    completed_at: datetime
    candidates_found: int = 0
    healed: list[HealResult] = Field(default_factory=list)
    disabled: list[HealResult] = Field(default_factory=list)
    failed: list[HealResult] = Field(default_factory=list)
    skipped: list[HealResult] = Field(default_factory=list)
    flagged: list[HealResult] = Field(default_factory=list)

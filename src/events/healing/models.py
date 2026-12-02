"""Data models for the self-healing pipeline."""

from __future__ import annotations

from datetime import datetime
from enum import Enum
from pathlib import Path
from typing import Optional

from pydantic import BaseModel


class HealAction(str, Enum):
    UPDATE_CONFIG = "update_config"
    DISABLE = "disable"
    FLAG_HUMAN = "flag_human"
    NO_ACTION = "no_action"


class HealCandidate(BaseModel):
    """A source that may need healing."""
    source_id: str
    consecutive_failures: int
    last_errors: list[str] = []
    error_category: str = "unknown"
    page_hash_changed: bool = False
    last_successful_run: Optional[datetime] = None
    config_path: Path
    config_yaml: str
    source_url: str = ""


class HealResult(BaseModel):
    """Outcome of a single healing attempt."""
    source_id: str
    action: HealAction
    reason: str = ""
    new_config_yaml: Optional[str] = None
    dry_run_passed: Optional[bool] = None
    dry_run_events: Optional[int] = None
    claude_output: Optional[str] = None
    duration_seconds: float = 0.0
    timestamp: datetime = datetime.now()


class HealingReport(BaseModel):
    """Summary of a healing run."""
    started_at: datetime
    completed_at: datetime
    candidates_found: int = 0
    healed: list[HealResult] = []
    failed: list[HealResult] = []
    skipped: list[HealResult] = []
    flagged: list[HealResult] = []

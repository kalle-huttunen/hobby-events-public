"""Self-healing orchestrator — detect, diagnose, validate, and apply fixes."""

from __future__ import annotations

import shutil
import time
from datetime import UTC, datetime
from pathlib import Path

import structlog
import yaml

from events.db import EventDatabase

from .detector import _build_config_index, find_heal_candidates
from .diagnoser import diagnose
from .models import HealAction, HealCandidate, HealingReport, HealResult
from .validator import validate_config

logger = structlog.get_logger()


class SourceHealer:
    """Orchestrates the full self-healing pipeline."""

    def __init__(
        self,
        db: EventDatabase,
        config_dir: str | Path = "config/sources",
        project_root: Path | None = None,
        min_failures: int = 3,
        max_heal: int = 10,
        claude_timeout: int = 120,
    ):
        self.db = db
        self.config_dir = Path(config_dir)
        self.project_root = project_root or Path.cwd()
        self.min_failures = min_failures
        self.max_heal = max_heal
        self.claude_timeout = claude_timeout

    async def run(
        self,
        source_ids: list[str] | None = None,
        dry_run: bool = False,
    ) -> HealingReport:
        """Run the full healing pipeline.

        If source_ids is provided, only heal those sources (still checks eligibility).
        If dry_run is True, diagnose and validate but don't apply changes.
        """
        start = time.monotonic()
        report = HealingReport(
            started_at=datetime.now(UTC),
            completed_at=datetime.now(UTC),
        )

        # Step 1: Detect candidates (don't pre-truncate when explicit source_ids are requested)
        candidates = await find_heal_candidates(
            db=self.db,
            config_dir=self.config_dir,
            min_failures=self.min_failures,
            max_candidates=10_000 if source_ids else self.max_heal,
        )

        # Filter to specific source_ids if requested
        if source_ids:
            candidates = [c for c in candidates if c.source_id in source_ids]
            # Also allow forcing heal on a specific source even if not auto-detected
            detected_ids = {c.source_id for c in candidates}
            for sid in source_ids:
                if sid not in detected_ids:
                    candidate = await self._build_candidate(sid)
                    if candidate:
                        candidates.append(candidate)

        report.candidates_found = len(candidates)

        if not candidates:
            logger.info("heal_no_candidates")
            report.completed_at = datetime.now(UTC)
            return report

        # Step 2-4: For each candidate: diagnose → validate → apply
        for candidate in candidates:
            result = await self._heal_one(candidate, dry_run=dry_run)

            if result.action == HealAction.UPDATE_CONFIG and result.dry_run_passed:
                report.healed.append(result)
            elif result.action == HealAction.DISABLE:
                report.disabled.append(result)
            elif result.action == HealAction.FLAG_HUMAN:
                report.flagged.append(result)
            elif result.action == HealAction.NO_ACTION:
                report.skipped.append(result)
            else:
                report.failed.append(result)

        report.completed_at = datetime.now(UTC)
        elapsed = time.monotonic() - start
        logger.info(
            "heal_complete",
            candidates=report.candidates_found,
            healed=len(report.healed),
            disabled=len(report.disabled),
            failed=len(report.failed),
            flagged=len(report.flagged),
            skipped=len(report.skipped),
            duration=f"{elapsed:.1f}s",
        )
        return report

    async def _heal_one(self, candidate: HealCandidate, dry_run: bool) -> HealResult:
        """Heal a single source: diagnose → validate → apply."""
        logger.info(
            "heal_attempting",
            source=candidate.source_id,
            category=candidate.error_category,
            failures=candidate.consecutive_failures,
            hash_changed=candidate.page_hash_changed,
        )

        # Step 2: Diagnose via Claude Code
        result = await diagnose(
            candidate,
            project_root=self.project_root,
            timeout=self.claude_timeout,
        )

        # Step 3: Validate if we got an update_config action
        if result.action == HealAction.UPDATE_CONFIG:
            if not result.new_config_yaml or not result.new_config_yaml.strip():
                result.dry_run_passed = False
                result.reason = (result.reason + " (missing config_yaml)").strip()
            else:
                passed, event_count, errors = await validate_config(
                    result.new_config_yaml,
                    candidate.source_id,
                )
                result.dry_run_passed = passed
                result.dry_run_events = event_count

                if passed and not dry_run:
                    # Step 4: Apply the fix
                    await self._apply_config(candidate, result)
                elif not passed:
                    result.reason += f" (validation failed: {'; '.join(errors)})"
                    logger.warning(
                        "heal_validation_failed",
                        source=candidate.source_id,
                        errors=errors,
                    )

        elif result.action == HealAction.DISABLE and not dry_run:
            await self._disable_source(candidate, result)

        # Log to DB
        try:
            await self.db.record_heal_action(
                source_id=candidate.source_id,
                action=result.action.value,
                reason=result.reason,
                events_after=result.dry_run_events,
                claude_output=result.claude_output,
            )
        except Exception as e:
            logger.warning("heal_log_error", error=str(e))

        return result

    async def _apply_config(self, candidate: HealCandidate, result: HealResult):
        """Write the new config, keeping a backup of the old one."""
        config_path = candidate.config_path
        backup_path = config_path.with_suffix(".yaml.bak")

        shutil.copy2(config_path, backup_path)
        config_path.write_text(result.new_config_yaml)

        logger.info(
            "heal_applied",
            source=candidate.source_id,
            events=result.dry_run_events,
            backup=str(backup_path),
        )

    async def _disable_source(self, candidate: HealCandidate, result: HealResult):
        """Set enabled: false in the source config."""
        config_path = candidate.config_path
        data = yaml.safe_load(config_path.read_text())
        data["enabled"] = False
        config_path.write_text(yaml.safe_dump(data, allow_unicode=True, sort_keys=False))

        logger.warning(
            "heal_disabled",
            source=candidate.source_id,
            reason=result.reason,
        )

    async def _build_candidate(self, source_id: str) -> HealCandidate | None:
        """Build a HealCandidate for a specific source (for forced healing)."""
        config_index = _build_config_index(self.config_dir)
        config_path = config_index.get(source_id) or (self.config_dir / f"{source_id}.yaml")
        if not config_path.exists():
            return None

        config_yaml = config_path.read_text()
        try:
            data = yaml.safe_load(config_yaml)
        except yaml.YAMLError:
            return None
        if not isinstance(data, dict):
            return None

        # Get recent errors from DB (count consecutive trailing failures)
        history = await self.db.get_run_history(source_id, limit=10)
        errors = []
        failures = 0
        for run in history:
            if not run.get("success"):
                failures += 1
                run_errors = run.get("errors") or []
                errors.extend(run_errors)
            else:
                break

        from events.maintenance import categorize_error
        category = categorize_error(errors[0]) if errors else "unknown"

        return HealCandidate(
            source_id=source_id,
            consecutive_failures=failures,
            last_errors=errors[:3],
            error_category=category,
            page_hash_changed=False,
            config_path=config_path,
            config_yaml=config_yaml,
            source_url=data.get("url", ""),
        )

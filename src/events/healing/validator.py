"""Validate proposed config fixes by dry-running them through the pipeline."""

from __future__ import annotations

import structlog
import yaml

from events.models import SourceConfig

logger = structlog.get_logger()


async def validate_config(
    config_yaml: str,
    original_source_id: str,
) -> tuple[bool, int, list[str]]:
    """Dry-run a proposed config fix.

    Returns (passed, event_count, errors).
    """
    errors: list[str] = []

    # Step 1: Parse YAML
    try:
        data = yaml.safe_load(config_yaml)
    except yaml.YAMLError as e:
        return False, 0, [f"Invalid YAML: {e}"]

    if not isinstance(data, dict):
        return False, 0, ["YAML did not produce a dict"]

    # Step 2: Validate with Pydantic
    try:
        config = SourceConfig(**data)
    except Exception as e:
        return False, 0, [f"Config validation failed: {e}"]

    # Step 3: Verify source_id wasn't changed
    if config.id != original_source_id:
        return False, 0, [f"Source ID changed: {config.id} != {original_source_id}"]

    # Step 4: Dry-run through pipeline (no DB)
    try:
        from events.adapter import AdapterRegistry

        registry = AdapterRegistry(config_dir="/dev/null", db=None)
        config.enabled = True  # Force enabled for dry-run
        registry.add_source(config)
        result = await registry.run_source(config.id)

        if result.errors:
            errors.extend(result.errors)
            return False, result.raw_count, errors

        if result.raw_count == 0:
            return False, 0, ["Dry-run extracted 0 events"]

        logger.info(
            "heal_validation_passed",
            source=config.id,
            raw=result.raw_count,
            normalized=result.normalized_count,
        )
        return True, result.raw_count, []

    except Exception as e:
        return False, 0, [f"Dry-run error: {e}"]

"""Validate proposed config fixes by dry-running them through the pipeline."""

from __future__ import annotations

import structlog
import yaml

from events.fetchers.gate import UnsafeUrlError, validate_public_url
from events.fetchers.ical import http_url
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

    # Step 3: Verify source_id wasn't changed and config is enabled with safe URLs
    if config.id != original_source_id:
        return False, 0, [f"Source ID changed: {config.id} != {original_source_id}"]
    if not config.enabled:
        return False, 0, ["Proposed config has enabled: false; use disable action instead"]
    try:
        validate_public_url(http_url(config.url), resolve_dns=False)
        if config.api:
            validate_public_url(config.api.base_url, resolve_dns=False)
    except UnsafeUrlError as e:
        return False, 0, [str(e)]

    # Step 4: Dry-run through pipeline (no DB, no live geocoding)
    registry = None
    try:
        from events.adapter import AdapterRegistry

        registry = AdapterRegistry(config_dir="/dev/null", db=None)
        dry_config = config.model_copy(deep=True)
        dry_config.location.geocode = False
        registry.add_source(dry_config)
        result = await registry.run_source(dry_config.id)

        if result.errors:
            errors.extend(result.errors)
            return False, result.normalized_count, errors

        if result.raw_count == 0:
            return False, 0, ["Dry-run extracted 0 events"]

        if result.normalized_count == 0:
            return False, 0, [f"Dry-run extracted {result.raw_count} raw items but 0 normalized events"]

        logger.info(
            "heal_validation_passed",
            source=config.id,
            raw=result.raw_count,
            normalized=result.normalized_count,
        )
        return True, result.normalized_count, []

    except Exception as e:
        return False, 0, [f"Dry-run error: {e}"]
    finally:
        if registry is not None:
            await registry.close()

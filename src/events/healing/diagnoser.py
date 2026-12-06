"""Diagnose failing sources using Claude Code headless."""

from __future__ import annotations

import asyncio
import json
import time
from datetime import datetime, timezone
from pathlib import Path

import structlog

from .models import HealAction, HealCandidate, HealResult

logger = structlog.get_logger()

HEAL_PROMPT_TEMPLATE = """\
CONTEXT: You are maintaining the Hobby Events platform.
Read README.md for project rules, particularly the Source Config structure.

PROBLEM: Source '{source_id}' has failed {consecutive_failures} consecutive runs.
Error category: {error_category}

EVIDENCE:
- Last error messages:
{error_logs}

- Current source config ({config_path}):
```yaml
{config_yaml}
```

- Page content has changed since last successful run: {hash_changed}
- Source URL: {source_url}

TASK:
1. Fetch the source URL with curl to see the current page content
2. Compare the page structure to what the current config expects
3. Diagnose the root cause of the failures

Then decide ONE action:

A) If the page structure changed and you can generate a working config:
   - Update CSS selectors, hints, or extraction method as needed
   - Keep the same source ID, name, location, tags, and schedule
   - Output action: "update_config" with the complete updated YAML

B) If the site is permanently gone (domain dead, page removed):
   - Output action: "disable" with reason

C) If you cannot determine the fix with confidence:
   - Output action: "flag_human" with a one-line summary

D) If the source should retry without changes (transient issue):
   - Output action: "no_action" with reason

OUTPUT: Write a JSON file to {output_path} with exactly these fields:
{{
  "action": "update_config" | "disable" | "flag_human" | "no_action",
  "reason": "One-line explanation of what you found",
  "config_yaml": "Complete YAML string (only if action is update_config, null otherwise)"
}}

Write ONLY the JSON file. Do not modify any source files directly.
"""


async def diagnose(
    candidate: HealCandidate,
    project_root: Path | None = None,
    timeout: int = 120,
) -> HealResult:
    """Invoke Claude Code headless to diagnose a failing source.

    Returns a HealResult with the recommended action.
    """
    if project_root is None:
        project_root = Path.cwd()

    output_path = Path(f"/tmp/heal-{candidate.source_id}.json")
    start = time.monotonic()

    # Format the prompt
    error_logs = "\n".join(f"  - {e}" for e in candidate.last_errors) or "  (no error details)"
    prompt = HEAL_PROMPT_TEMPLATE.format(
        source_id=candidate.source_id,
        consecutive_failures=candidate.consecutive_failures,
        error_category=candidate.error_category,
        error_logs=error_logs,
        config_path=candidate.config_path,
        config_yaml=candidate.config_yaml,
        hash_changed="YES" if candidate.page_hash_changed else "NO",
        source_url=candidate.source_url,
        output_path=output_path,
    )

    # Clean up any stale output file
    output_path.unlink(missing_ok=True)

    try:
        proc = await asyncio.create_subprocess_exec(
            "claude", "-p", prompt,
            "--allowedTools", "Read,Bash(curl *),Bash(cat *),Write",
            "--output-format", "json",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=str(project_root),
        )
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        elapsed = time.monotonic() - start

        # Parse the output file
        if output_path.exists():
            raw = output_path.read_text()
            output_path.unlink(missing_ok=True)
            data = json.loads(raw)
            action = HealAction(data.get("action", "flag_human"))
            return HealResult(
                source_id=candidate.source_id,
                action=action,
                reason=data.get("reason", ""),
                new_config_yaml=data.get("config_yaml"),
                claude_output=raw,
                duration_seconds=elapsed,
                timestamp=datetime.now(timezone.utc),
            )

        # No output file — try parsing stdout
        logger.warning("heal_no_output_file", source=candidate.source_id)
        return HealResult(
            source_id=candidate.source_id,
            action=HealAction.FLAG_HUMAN,
            reason="Claude Code produced no output file",
            claude_output=stdout.decode()[:2000] if stdout else None,
            duration_seconds=elapsed,
            timestamp=datetime.now(timezone.utc),
        )

    except asyncio.TimeoutError:
        elapsed = time.monotonic() - start
        logger.warning("heal_timeout", source=candidate.source_id, timeout=timeout)
        return HealResult(
            source_id=candidate.source_id,
            action=HealAction.FLAG_HUMAN,
            reason=f"Claude Code diagnosis timed out after {timeout}s",
            duration_seconds=elapsed,
            timestamp=datetime.now(timezone.utc),
        )

    except Exception as e:
        elapsed = time.monotonic() - start
        logger.error("heal_diagnose_error", source=candidate.source_id, error=str(e))
        return HealResult(
            source_id=candidate.source_id,
            action=HealAction.FLAG_HUMAN,
            reason=f"Diagnosis error: {e}",
            duration_seconds=elapsed,
            timestamp=datetime.now(timezone.utc),
        )
    finally:
        output_path.unlink(missing_ok=True)

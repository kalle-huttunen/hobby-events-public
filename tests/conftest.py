"""Shared test set-up: the request gate never waits for real in tests."""

from __future__ import annotations

import pytest

from events.fetchers.gate import gate


async def _no_sleep(_seconds: float) -> None:
    return None


@pytest.fixture(autouse=True)
def quiet_gate():
    """Fresh gate state per test, no per-host delay, and pauses that return at once."""
    saved_delay, saved_sleep = gate.min_delay, gate.sleep
    gate.reset()
    gate.min_delay = 0.0
    gate.sleep = _no_sleep
    yield
    gate.min_delay, gate.sleep = saved_delay, saved_sleep
    gate.reset()

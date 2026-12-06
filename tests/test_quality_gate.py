"""Tests for the quality gate."""

from __future__ import annotations

import pytest

from events.extractors.quality import QualityGate, QualityReport
from events.models import RawEvent


def _event(**kwargs) -> RawEvent:
    defaults = {
        "title": "Test Event",
        "start_date": "15.6.2026",
        "location_name": "Test Hall",
        "city": "Helsinki",
    }
    defaults.update(kwargs)
    return RawEvent(**defaults)


@pytest.fixture
def gate():
    return QualityGate(min_events=1, min_score=0.3)


def test_good_events_pass(gate):
    events = [
        _event(title="Concert", description="Live music", price="20€", start_time="18:00"),
        _event(title="Workshop", description="Learn Python", location_name="Lab", organizer="Org"),
    ]
    report = gate.check(events)
    assert report.passed is True
    assert report.event_count == 2
    assert report.valid_count == 2
    assert report.score > 0.3
    assert report.issues == []


def test_empty_list_fails(gate):
    report = gate.check([])
    assert report.passed is False
    assert report.event_count == 0
    assert "No events extracted" in report.issues[0]


def test_missing_title_invalid(gate):
    events = [_event(title=""), _event(title="Valid Event")]
    report = gate.check(events)
    assert report.valid_count == 1


def test_html_in_title_invalid(gate):
    events = [_event(title="<div class='event'>Bad</div>")]
    report = gate.check(events)
    assert report.valid_count == 0


def test_short_title_invalid(gate):
    events = [_event(title="Ab")]
    report = gate.check(events)
    assert report.valid_count == 0


def test_all_duplicate_titles(gate):
    events = [
        _event(title="Same Event"),
        _event(title="Same Event"),
        _event(title="Same Event"),
    ]
    report = gate.check(events)
    assert any("identical titles" in i for i in report.issues)


def test_two_duplicate_titles_ok(gate):
    """Two identical titles is plausible (recurring event)."""
    events = [_event(title="Weekly Run"), _event(title="Weekly Run")]
    report = gate.check(events)
    assert not any("identical titles" in i for i in report.issues)


def test_score_calculation(gate):
    # Event with many fields populated → high score
    rich_event = _event(
        description="Full desc", location_name="Place",
        address="Street 1", price="10€", start_time="14:00",
        image_url="https://img.jpg", organizer="Club",
    )
    report = gate.check([rich_event])
    assert report.score == 1.0  # All 7 optional fields filled

    # Event with no optional fields → low score
    bare_event = _event()
    bare_report = gate.check([bare_event])
    assert bare_report.score < 0.3


def test_min_events_threshold():
    gate = QualityGate(min_events=3)
    events = [_event(), _event()]
    report = gate.check(events)
    assert report.passed is False
    assert any("Only 2 valid" in i for i in report.issues)


def test_low_score_flagged():
    gate = QualityGate(min_events=1, min_score=0.5)
    events = [_event()]  # Only location_name filled → score ≈ 0.14
    report = gate.check(events)
    assert any("Low field completeness" in i for i in report.issues)


def test_mixed_valid_invalid(gate):
    events = [
        _event(title="Good Event"),
        _event(title=""),
        _event(title="<p>Bad</p>"),
        _event(title="Another Good"),
    ]
    report = gate.check(events)
    assert report.event_count == 4
    assert report.valid_count == 2

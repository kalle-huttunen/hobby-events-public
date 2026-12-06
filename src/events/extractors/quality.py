"""Quality gate — validate extracted events before they enter the pipeline."""

from __future__ import annotations

import re
from dataclasses import dataclass, field

import structlog

from events.models import RawEvent

logger = structlog.get_logger()

# Matches Finnish (15.6.2026) and ISO (2026-06-15) dates
DATE_PARSE_RE = re.compile(
    r'\b\d{1,2}\.\d{1,2}\.(?:20\d{2})?\b'
    r'|\b20\d{2}-\d{2}-\d{2}\b'
)

# Detects HTML tags in text (garbage indicator)
HTML_TAG_RE = re.compile(r"<[a-zA-Z/][^>]*>")

# Detects concatenated text without proper spacing (tag cloud / nav text)
CONCAT_RE = re.compile(r'[a-zäöå][A-ZÄÖÅ]')  # lowercase immediately followed by uppercase

# Optional fields that contribute to completeness score
OPTIONAL_FIELDS = [
    "description", "location_name", "address", "price",
    "start_time", "image_url", "organizer",
]


@dataclass
class QualityReport:
    """Result of quality gate validation."""
    passed: bool
    event_count: int
    valid_count: int
    issues: list[str] = field(default_factory=list)
    score: float = 0.0  # 0.0-1.0 overall quality


class QualityGate:
    """Validate extracted events for quality before pipeline processing.

    Checks: event count, title quality, date validity, garbage detection,
    and field completeness. No LLM calls — pure heuristic checks.
    """

    def __init__(self, min_events: int = 1, min_score: float = 0.3):
        self.min_events = min_events
        self.min_score = min_score

    def check(self, events: list[RawEvent]) -> QualityReport:
        if not events:
            return QualityReport(
                passed=False, event_count=0, valid_count=0,
                issues=["No events extracted"], score=0.0,
            )

        issues: list[str] = []
        valid_events: list[RawEvent] = []

        for event in events:
            event_issues = self._check_event(event)
            if not event_issues:
                valid_events.append(event)

        # Check minimum event count
        if len(valid_events) < self.min_events:
            issues.append(
                f"Only {len(valid_events)} valid events (minimum {self.min_events})"
            )

        # Check for all-duplicate titles (copy-paste error)
        titles = [e.title.strip().lower() for e in events if e.title]
        if len(titles) >= 3 and len(set(titles)) == 1:
            issues.append("All events have identical titles (likely extraction error)")

        # Compute field completeness score
        score = self._compute_score(valid_events)
        if score < self.min_score and valid_events:
            issues.append(f"Low field completeness score: {score:.2f} (minimum {self.min_score})")

        passed = len(valid_events) >= self.min_events and not issues

        report = QualityReport(
            passed=passed,
            event_count=len(events),
            valid_count=len(valid_events),
            issues=issues,
            score=score,
        )

        if not passed:
            logger.debug("quality_gate_failed", issues=issues, events=len(events), valid=len(valid_events))

        return report

    def _check_event(self, event: RawEvent) -> list[str]:
        """Check a single event for quality issues. Returns list of issues (empty = OK)."""
        issues = []

        title = (event.title or "").strip()

        # Title check
        if not title:
            issues.append("Missing title")
        elif HTML_TAG_RE.search(title):
            issues.append("Title contains HTML tags")
        elif len(title) < 3:
            issues.append("Title too short")
        elif len(title) > 80 and CONCAT_RE.search(title):
            issues.append("Title looks like concatenated text")
        elif title.startswith("Published:") or title.startswith("Julkaistu:"):
            issues.append("Title is a publish date, not event name")
        elif "aukeaa uuteen" in title or "avautuu uuteen" in title:
            issues.append("Title contains link tooltip text")

        # Date check — at least start_date should be parseable
        if event.start_date:
            if not DATE_PARSE_RE.search(event.start_date):
                # Not a recognized format, but might still be valid (e.g. "Monday 15 June")
                # Don't hard-fail, just note it
                pass
        # No start_date is not a hard failure — normalizer may handle it

        return issues

    def _compute_score(self, events: list[RawEvent]) -> float:
        """Compute average field completeness across events. Returns 0.0-1.0."""
        if not events:
            return 0.0

        total = 0.0
        for event in events:
            filled = 0
            for field_name in OPTIONAL_FIELDS:
                val = getattr(event, field_name, None)
                if val and str(val).strip():
                    filled += 1
            total += filled / len(OPTIONAL_FIELDS)

        return total / len(events)

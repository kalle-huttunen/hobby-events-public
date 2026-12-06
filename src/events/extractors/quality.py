"""Quality gate — validate extracted events before they enter the pipeline."""

from __future__ import annotations

import re
from dataclasses import dataclass, field

import structlog

from events.models import RawEvent

logger = structlog.get_logger()

# Matches Finnish/Estonian (15.6., 15.6.2026) and ISO (2026-06-15) dates
DATE_PARSE_RE = re.compile(
    r"(?<!\d)\d{1,2}\.\d{1,2}\.(?:20\d{2})?(?!\d)"
    r"|\b20\d{2}-\d{2}-\d{2}\b"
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

    def __init__(self, min_events: int = 1, min_score: float = 0.3, min_valid_ratio: float = 0.5):
        self.min_events = min_events
        self.min_score = min_score
        self.min_valid_ratio = min_valid_ratio

    def check(self, events: list[RawEvent], *, min_score: float | None = None) -> QualityReport:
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

        # Reject noisy batches where most extracted items are garbage
        if len(events) >= 2 and (len(valid_events) / len(events)) < self.min_valid_ratio:
            issues.append(
                f"Too many invalid events: {len(valid_events)}/{len(events)} valid"
            )

        # Check for all-duplicate titles (copy-paste error)
        titles = [e.title.strip().lower() for e in events if e.title]
        if len(titles) >= 3 and len(set(titles)) == 1:
            issues.append("All events have identical titles (likely extraction error)")

        # Require at least one valid event with a start_date when checking a batch
        if valid_events and not any(e.start_date and str(e.start_date).strip() for e in valid_events):
            issues.append("No events have a start_date")

        # Compute field completeness score
        score_threshold = self.min_score if min_score is None else min_score
        score = self._compute_score(valid_events)
        if score < score_threshold and valid_events:
            issues.append(f"Low field completeness score: {score:.2f} (minimum {score_threshold})")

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

    def filter_valid(self, events: list[RawEvent]) -> list[RawEvent]:
        """Return only events that pass individual quality checks and carry a start_date."""
        return [
            e for e in events
            if not self._check_event(e) and e.start_date and str(e.start_date).strip()
        ]

    def _check_event(self, event: RawEvent) -> list[str]:
        """Check a single event for quality issues. Returns list of issues (empty = OK)."""
        issues = []

        title = (event.title or "").strip()
        title_lower = title.lower()

        # Title check
        if not title:
            issues.append("Missing title")
        elif title_lower == "untitled":
            issues.append("Placeholder title")
        elif HTML_TAG_RE.search(title):
            issues.append("Title contains HTML tags")
        elif len(title) < 3:
            issues.append("Title too short")
        elif len(title) > 80 and CONCAT_RE.search(title):
            issues.append("Title looks like concatenated text")
        elif title_lower.startswith(("published:", "julkaistu:")):
            issues.append("Title is a publish date, not event name")
        elif "aukeaa uuteen" in title_lower or "avautuu uuteen" in title_lower:
            issues.append("Title contains link tooltip text")
        elif not (event.start_date and str(event.start_date).strip()):
            issues.append("Missing start_date")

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

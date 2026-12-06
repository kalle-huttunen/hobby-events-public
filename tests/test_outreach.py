"""Tests for the outreach pipeline."""

from __future__ import annotations

import pytest

from events.outreach.models import (
    OutreachStatus,
    OutreachTarget,
    EmailDraft,
    RawReply,
    ReplyResult,
)
from events.outreach.mailer import _extract_source_id, _extract_urls


# ---------------------------------------------------------------------------
# Model tests
# ---------------------------------------------------------------------------


class TestModels:
    def test_outreach_status_values(self):
        assert OutreachStatus.DRAFTED == "drafted"
        assert OutreachStatus.ONBOARDED == "onboarded"

    def test_outreach_target_defaults(self):
        target = OutreachTarget(source_id="test", org_name="Test Org", org_url="https://test.fi")
        assert target.country_id == "FI"
        assert target.contact_email is None
        assert target.platform is None

    def test_outreach_target_full(self):
        target = OutreachTarget(
            source_id="gym-events",
            org_name="Gym Events",
            org_url="https://gym.fi/events",
            contact_email="info@gym.fi",
            platform="wordpress",
            country_id="FI",
            extract_method="llm",
            research_notes="WP site with events calendar plugin",
        )
        assert target.contact_email == "info@gym.fi"
        assert target.platform == "wordpress"

    def test_email_draft(self):
        draft = EmailDraft(
            source_id="test",
            org_name="Test",
            subject="Hello",
            body="Body text",
        )
        assert draft.status == OutreachStatus.DRAFTED
        assert draft.language == "fi"

    def test_raw_reply(self):
        reply = RawReply(
            from_address="org@test.fi",
            subject="Re: [Outreach:test-source] Request",
            body="Here is our iCal feed: https://test.fi/calendar.ics",
            urls=["https://test.fi/calendar.ics"],
        )
        assert reply.source_id is None  # Needs to be extracted from subject
        assert len(reply.urls) == 1

    def test_reply_result(self):
        result = ReplyResult(source_id="test", onboarded=True, ical_url="https://test.fi/cal.ics")
        assert result.onboarded is True
        assert result.api_url is None


# ---------------------------------------------------------------------------
# Source ID extraction from email subject
# ---------------------------------------------------------------------------


class TestSourceIdExtraction:
    def test_standard_format(self):
        assert _extract_source_id("[Outreach:my-source-id] Some subject") == "my-source-id"

    def test_with_reply_prefix(self):
        assert _extract_source_id("Re: [Outreach:test-gym] Event data request") == "test-gym"

    def test_with_forward_prefix(self):
        assert _extract_source_id("Fwd: [Outreach:dance-studio] Request") == "dance-studio"

    def test_no_match(self):
        assert _extract_source_id("Regular email subject") is None

    def test_empty_subject(self):
        assert _extract_source_id("") is None

    def test_nested_brackets(self):
        assert _extract_source_id("Re: Re: [Outreach:sports-club-fi] Data") == "sports-club-fi"


# ---------------------------------------------------------------------------
# URL extraction from email body
# ---------------------------------------------------------------------------


class TestUrlExtraction:
    def test_simple_https_url(self):
        urls = _extract_urls("Check out https://example.fi/api/events for our data")
        assert "https://example.fi/api/events" in urls

    def test_ical_webcal(self):
        urls = _extract_urls("Our calendar: webcal://cal.example.fi/events.ics")
        assert "webcal://cal.example.fi/events.ics" in urls

    def test_multiple_urls(self):
        text = "API: https://api.example.fi/v1/events and iCal: https://example.fi/cal.ics"
        urls = _extract_urls(text)
        assert len(urls) == 2

    def test_filters_social_media(self):
        text = (
            "https://facebook.com/our-page\n"
            "https://api.example.fi/events\n"
            "https://twitter.com/us"
        )
        urls = _extract_urls(text)
        assert len(urls) == 1
        assert "api.example.fi" in urls[0]

    def test_filters_images(self):
        urls = _extract_urls("Logo: https://example.fi/logo.png and API: https://example.fi/api")
        assert len(urls) == 1
        assert "/api" in urls[0]

    def test_strips_trailing_punctuation(self):
        urls = _extract_urls("Visit https://example.fi/events.")
        assert urls[0] == "https://example.fi/events"

    def test_deduplicates(self):
        urls = _extract_urls("https://example.fi https://example.fi")
        assert len(urls) == 1

    def test_empty_body(self):
        assert _extract_urls("") == []

    def test_no_urls(self):
        assert _extract_urls("We don't have an API, sorry.") == []

    def test_url_in_angle_brackets(self):
        urls = _extract_urls("Link: <https://example.fi/api/v1/events> here")
        assert len(urls) == 1
        assert "example.fi/api" in urls[0]


# ---------------------------------------------------------------------------
# Drafter fallback templates
# ---------------------------------------------------------------------------


class TestDrafterFallback:
    def test_finnish_fallback(self):
        from events.outreach.drafter import _fallback_draft
        target = OutreachTarget(
            source_id="test", org_name="Testi", org_url="https://testi.fi", country_id="FI",
        )
        subject, body = _fallback_draft(target, "fi")
        assert "Testi" in subject
        assert "testi.fi" in body
        assert "iCal" in body

    def test_estonian_fallback(self):
        from events.outreach.drafter import _fallback_draft
        target = OutreachTarget(
            source_id="test", org_name="Test", org_url="https://test.ee", country_id="EE",
        )
        subject, body = _fallback_draft(target, "et")
        assert "Test" in subject
        assert "test.ee" in body

    def test_english_fallback(self):
        from events.outreach.drafter import _fallback_draft
        target = OutreachTarget(
            source_id="test", org_name="Test", org_url="https://test.com", country_id="UK",
        )
        subject, body = _fallback_draft(target, "en")
        assert "Event data" in subject
        assert "iCal" in body

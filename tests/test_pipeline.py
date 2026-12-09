"""Tests for the event pipeline — normalization, dedup, and extraction."""

import pytest
from datetime import date, datetime, timedelta

from events.models import RawEvent, NormalizedEvent, SourceConfig, EventCategory
from events.pipeline.normalize import normalize_event, _parse_datetime, _parse_price
from events.pipeline.dedup import Deduplicator


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

@pytest.fixture
def sample_source_config() -> SourceConfig:
    return SourceConfig(
        id="test-source",
        name="Test Source",
        url="https://example.com/events",
        fetch={"method": "http"},
        extract={"method": "llm"},
        location={"default_city": "Kuopio", "geocode": False},
        tags=["martial_arts"],
    )


@pytest.fixture
def sample_raw_event() -> RawEvent:
    return RawEvent(
        title="BJJ Summer Camp 2026",
        description="Three-day Brazilian Jiu-Jitsu camp with international coaches.",
        start_date="2026-07-15",
        end_date="2026-07-17",
        start_time="10:00",
        end_time="16:00",
        location_name="Gladiator Factory",
        address="Haapaniemenkatu 18",
        city="Kuopio",
        price="65€",
        registration_url="https://example.com/register",
        categories=["bjj", "martial_arts"],
        age_group="adults",
        organizer="Gladiator Factory",
        source_url="https://example.com/events/bjj-camp",
    )


# ---------------------------------------------------------------------------
# Normalization tests
# ---------------------------------------------------------------------------

class TestNormalization:
    def test_basic_normalization(self, sample_raw_event, sample_source_config):
        result = normalize_event(sample_raw_event, sample_source_config)
        assert result is not None
        assert result.title == "BJJ Summer Camp 2026"
        assert result.starts_at == datetime(2026, 7, 15, 10, 0)
        assert result.ends_at == datetime(2026, 7, 17, 16, 0)
        assert result.city == "Kuopio"
        assert result.price_cents == 6500
        assert result.is_free is False
        assert result.source_id == "test-source"
        assert EventCategory.MARTIAL_ARTS in result.categories

    def test_missing_start_date_returns_none(self, sample_source_config):
        raw = RawEvent(title="No Date Event", source_url="https://example.com")
        result = normalize_event(raw, sample_source_config)
        assert result is None

    def test_finnish_date_format(self, sample_source_config):
        raw = RawEvent(
            title="Test",
            start_date="15.7.2026",
            start_time="18.00",
            source_url="https://example.com",
        )
        result = normalize_event(raw, sample_source_config)
        assert result is not None
        assert result.starts_at.day == 15
        assert result.starts_at.month == 7
        assert result.starts_at.hour == 18

    def test_city_normalization(self, sample_source_config):
        raw = RawEvent(
            title="Test",
            start_date="2026-06-01",
            city="hki",
            source_url="https://example.com",
        )
        result = normalize_event(raw, sample_source_config)
        assert result is not None
        assert result.city == "Helsinki"

    def test_default_city_from_config(self, sample_source_config):
        raw = RawEvent(
            title="Test",
            start_date="2026-06-01",
            source_url="https://example.com",
        )
        result = normalize_event(raw, sample_source_config)
        assert result is not None
        assert result.city == "Kuopio"

    def test_free_event_detection(self, sample_source_config):
        for price_str in ["0", "0€", "maksuton", "ilmainen", "free"]:
            raw = RawEvent(
                title="Free Event",
                start_date="2026-06-01",
                price=price_str,
                source_url="https://example.com",
            )
            result = normalize_event(raw, sample_source_config)
            assert result is not None
            assert result.is_free is True, f"Failed for price: {price_str}"

    def test_category_from_title_keywords(self, sample_source_config):
        raw = RawEvent(
            title="Jooga aloittelijoille",  # Yoga for beginners
            start_date="2026-06-01",
            source_url="https://example.com",
        )
        config = sample_source_config.model_copy(update={"tags": []})
        result = normalize_event(raw, config)
        assert result is not None
        assert EventCategory.WELLNESS in result.categories

    def test_category_from_event_categories(self, sample_source_config):
        raw = RawEvent(
            title="Someleiri",
            start_date="2026-06-01",
            source_url="https://example.com",
            categories=["judo"],
        )
        result = normalize_event(raw, sample_source_config)
        assert result is not None
        assert EventCategory.MARTIAL_ARTS in result.categories

    def test_config_tags_not_used_for_categorization(self, sample_source_config):
        """Source-level tags describe the source, not individual events."""
        raw = RawEvent(
            title="Someleiri",
            start_date="2026-06-01",
            source_url="https://example.com",
        )
        result = normalize_event(raw, sample_source_config)
        assert result is not None
        # "martial_arts" is in config.tags but shouldn't affect categorization
        assert EventCategory.MARTIAL_ARTS not in result.categories


# ---------------------------------------------------------------------------
# Price parsing
# ---------------------------------------------------------------------------

class TestPriceParsing:
    def test_euro_price(self):
        text, cents, free = _parse_price("25€")
        assert cents == 2500
        assert free is False

    def test_decimal_price(self):
        text, cents, free = _parse_price("12,50 €")
        assert cents == 1250

    def test_free_keywords(self):
        for word in ["maksuton", "ilmainen", "free", "0€", "0"]:
            _, _, free = _parse_price(word)
            assert free is True, f"Failed for: {word}"

    def test_none_price(self):
        text, cents, free = _parse_price(None)
        assert text is None
        assert cents is None
        assert free is False


# ---------------------------------------------------------------------------
# Deduplication
# ---------------------------------------------------------------------------

class TestDeduplication:
    def test_exact_duplicate(self):
        dedup = Deduplicator()
        event = NormalizedEvent(
            title="BJJ Camp",
            starts_at=datetime(2026, 7, 15, 10, 0),
            city="Kuopio",
            source_id="source-a",
            source_url="https://a.com",
        )
        dedup.register(event)

        # Same event from different source
        event2 = NormalizedEvent(
            title="BJJ Camp",
            starts_at=datetime(2026, 7, 15, 10, 0),
            city="Kuopio",
            source_id="source-b",
            source_url="https://b.com",
        )
        result = dedup.check_sync(event2)
        assert result.is_duplicate is True
        assert result.stage == "exact"

    def test_fuzzy_duplicate(self):
        dedup = Deduplicator(fuzzy_threshold=0.5)
        event1 = NormalizedEvent(
            title="Gladiator Factory Kesäleiri 2026",
            starts_at=datetime(2026, 7, 15, 10, 0),
            city="Kuopio",
            source_id="source-a",
            source_url="https://a.com",
        )
        dedup.register(event1)

        # Similar title with enough word overlap (3/5 = 0.6 Jaccard)
        event2 = NormalizedEvent(
            title="Gladiator Factory Kesäleiri",
            starts_at=datetime(2026, 7, 15, 10, 0),
            city="Kuopio",
            source_id="source-b",
            source_url="https://b.com",
        )
        result = dedup.check_sync(event2)
        assert result.is_duplicate is True
        assert result.stage == "fuzzy"

    def test_different_events_not_duplicate(self):
        dedup = Deduplicator()
        event1 = NormalizedEvent(
            title="BJJ Camp",
            starts_at=datetime(2026, 7, 15, 10, 0),
            city="Kuopio",
            source_id="source-a",
            source_url="https://a.com",
        )
        dedup.register(event1)

        event2 = NormalizedEvent(
            title="Judo Seminar",
            starts_at=datetime(2026, 7, 15, 10, 0),
            city="Kuopio",
            source_id="source-b",
            source_url="https://b.com",
        )
        result = dedup.check_sync(event2)
        assert result.is_duplicate is False

    def test_same_event_different_city(self):
        dedup = Deduplicator()
        event1 = NormalizedEvent(
            title="BJJ Camp",
            starts_at=datetime(2026, 7, 15, 10, 0),
            city="Kuopio",
            source_id="source-a",
            source_url="https://a.com",
        )
        dedup.register(event1)

        event2 = NormalizedEvent(
            title="BJJ Camp",
            starts_at=datetime(2026, 7, 15, 10, 0),
            city="Helsinki",
            source_id="source-b",
            source_url="https://b.com",
        )
        result = dedup.check_sync(event2)
        assert result.is_duplicate is False  # Different city = different event


# ---------------------------------------------------------------------------
# Dedup key
# ---------------------------------------------------------------------------

class TestDedupKey:
    def test_deterministic(self):
        event = NormalizedEvent(
            title="Test Event",
            starts_at=datetime(2026, 7, 15),
            city="Kuopio",
            source_id="s",
            source_url="https://x.com",
        )
        assert event.dedup_key == event.dedup_key  # Same each time

    def test_case_insensitive(self):
        e1 = NormalizedEvent(
            title="Test Event", starts_at=datetime(2026, 7, 15),
            city="Kuopio", source_id="s", source_url="https://x.com",
        )
        e2 = NormalizedEvent(
            title="test event", starts_at=datetime(2026, 7, 15),
            city="kuopio", source_id="s", source_url="https://x.com",
        )
        assert e1.dedup_key == e2.dedup_key


def _event(title: str, starts_at: datetime, source: str = "s", all_day: bool = False,
           city: str = "Kuopio") -> NormalizedEvent:
    return NormalizedEvent(
        title=title, starts_at=starts_at, is_all_day=all_day, city=city,
        source_id=source, source_url=f"https://{source}.example/",
    )


class TestDedupKeyWithStartTime:
    """The key of an event with a start time has the time in it (2026-12-02)."""

    def test_two_sessions_of_one_title_on_one_day_in_one_city_are_two_events(self):
        morning = _event("Alkeiskurssi", datetime(2026, 12, 1, 10, 0))
        evening = _event("Alkeiskurssi", datetime(2026, 12, 1, 18, 0))
        assert morning.dedup_key != evening.dedup_key
        dedup = Deduplicator()
        dedup.register(morning)
        # Neither the key nor the fuzzy stage merges them.
        assert dedup.check_sync(evening).is_duplicate is False

    def test_same_event_from_two_sources_at_the_same_minute_is_one(self):
        first = _event("Alkeiskurssi", datetime(2026, 12, 1, 18, 0), source="gym")
        second = _event("alkeiskurssi ", datetime(2026, 12, 1, 18, 0), source="city", city="kuopio")
        assert first.dedup_key == second.dedup_key
        dedup = Deduplicator()
        dedup.register(first)
        result = dedup.check_sync(second)
        assert (result.is_duplicate, result.stage) == (True, "exact")

    def test_all_day_event_and_timed_event_of_one_title_and_day_have_two_keys(self):
        all_day = _event("Kesäleiri", datetime(2026, 7, 15), all_day=True)
        timed = _event("Kesäleiri", datetime(2026, 7, 15, 10, 0))
        assert all_day.dedup_key != timed.dedup_key
        dedup = Deduplicator()
        dedup.register(all_day)
        # The keys keep them apart; Stage 2 then sees one listing with a time and
        # one without on one day, which can be one event (as Stage 3 does).
        result = dedup.check_sync(timed)
        assert (result.is_duplicate, result.stage) == (True, "fuzzy")

    def test_key_of_an_all_day_event_is_unchanged(self):
        # Pinned from the key before 2026-12-02: title, date and city. Stored
        # all-day rows keep their keys, so this value must never change.
        pinned_hash = "d8eca10e2878ad28967179343df58718"
        event = _event("Kesäleiri", datetime(2026, 7, 15), all_day=True)
        assert event.dedup_key == pinned_hash

    def test_legacy_key_is_the_key_before_the_time_was_added(self):
        # Pinned from the key before 2026-12-02 for a timed event: the bridge
        # finds stored rows only if the old form is computed exactly as before.
        from events.models import legacy_dedup_key

        pinned_hash = "69bd99d32297c1f5194833d224de724a"
        event = _event("Alkeiskurssi", datetime(2026, 12, 1, 18, 0))
        assert legacy_dedup_key(event.title, event.starts_at, event.city) == pinned_hash
        assert event.dedup_key != pinned_hash


class TestStoredOldFormKeys:
    """Until `events recompute-dedup-keys` has run, stored timed rows carry the old key."""

    def test_old_form_stored_key_holds_back_the_same_event_and_its_second_session(self):
        stored = _event("Alkeiskurssi", datetime(2026, 12, 1, 18, 0))
        from events.models import legacy_dedup_key

        old = legacy_dedup_key(stored.title, stored.starts_at, stored.city)
        dedup = Deduplicator()
        dedup.load_existing_keys({old}, timed_keys={old})
        again = _event("Alkeiskurssi", datetime(2026, 12, 1, 18, 0), source="other")
        second_session = _event("Alkeiskurssi", datetime(2026, 12, 1, 10, 0))
        assert dedup.check_sync(again).is_duplicate is True
        # As before the key change, until the stored keys are recomputed.
        assert dedup.check_sync(second_session).is_duplicate is True

    def test_after_the_recompute_the_second_session_passes(self):
        stored = _event("Alkeiskurssi", datetime(2026, 12, 1, 18, 0))
        dedup = Deduplicator()
        dedup.load_existing_keys({stored.dedup_key}, timed_keys={stored.dedup_key})
        again = _event("Alkeiskurssi", datetime(2026, 12, 1, 18, 0), source="other")
        second_session = _event("Alkeiskurssi", datetime(2026, 12, 1, 10, 0))
        assert dedup.check_sync(again).is_duplicate is True
        assert dedup.check_sync(second_session).is_duplicate is False

    def test_stored_all_day_event_does_not_hold_back_a_timed_one(self):
        # An all-day key has the old form too; only stored timed rows are asked
        # for the old form of a timed event.
        all_day = _event("Kesäleiri", datetime(2026, 7, 15), all_day=True)
        dedup = Deduplicator()
        dedup.load_existing_keys({all_day.dedup_key}, timed_keys=set())
        assert dedup.check_sync(_event("Kesäleiri", datetime(2026, 7, 15, 10, 0))).is_duplicate is False

    @pytest.mark.asyncio
    async def test_async_check_asks_the_same_keys(self):
        stored = _event("Alkeiskurssi", datetime(2026, 12, 1, 18, 0))
        from events.models import legacy_dedup_key

        old = legacy_dedup_key(stored.title, stored.starts_at, stored.city)
        dedup = Deduplicator()
        dedup.load_existing_keys({old}, timed_keys={old})
        result = await dedup.check(_event("Alkeiskurssi", datetime(2026, 12, 1, 18, 0), source="b"))
        assert (result.is_duplicate, result.stage) == (True, "exact")


class TestFuzzyStageSameDayRule:
    """Stage 2 merges two events only at the same start minute, or when one of
    them is all-day: the same event is on the same day, at the same time."""

    @pytest.mark.parametrize(("stored", "listed"), [
        ("Yoga  Class", "Yoga Class"),
        ("Jooga!", "Jooga"),
    ])
    @pytest.mark.asyncio
    async def test_near_identical_titles_hours_apart_are_two_events(self, stored, listed):
        dedup = Deduplicator()
        dedup.register(_event(stored, datetime(2026, 12, 1, 10, 0)))
        evening = _event(listed, datetime(2026, 12, 1, 18, 0), source="other")
        assert dedup.check_sync(evening).is_duplicate is False
        assert (await dedup.check(evening)).is_duplicate is False

    @pytest.mark.asyncio
    async def test_fuzzy_pair_at_the_same_minute_is_one(self):
        dedup = Deduplicator()
        dedup.register(_event("Yoga  Class", datetime(2026, 12, 1, 18, 0)))
        listed = _event("Yoga Class", datetime(2026, 12, 1, 18, 0), source="other")
        assert (dedup.check_sync(listed).is_duplicate, dedup.check_sync(listed).stage) == (True, "fuzzy")
        assert (await dedup.check(listed)).stage == "fuzzy"

    @pytest.mark.parametrize("stored_all_day", [True, False])
    @pytest.mark.asyncio
    async def test_timed_and_all_day_fuzzy_pair_on_one_day_is_one(self, stored_all_day):
        day, ten = datetime(2026, 7, 15), datetime(2026, 7, 15, 10, 0)
        dedup = Deduplicator(fuzzy_threshold=0.5)
        dedup.register(_event("Gladiator Factory Kesäleiri 2026", day if stored_all_day else ten,
                              all_day=stored_all_day))
        listed = _event("Gladiator Factory Kesäleiri", ten if stored_all_day else day,
                        all_day=not stored_all_day, source="other")
        assert (dedup.check_sync(listed).is_duplicate, dedup.check_sync(listed).stage) == (True, "fuzzy")
        assert (await dedup.check(listed)).stage == "fuzzy"


@pytest.mark.parametrize(("country", "expected"), [
    (None, "finnish"),       # no country: the default country, Finland
    ("estonia", "simple"),   # config/countries/estonia.yaml: Postgres has no Estonian
    ("latvia", "simple"),    # no country config at all
])
def test_normalized_event_carries_its_countrys_search_configuration(country, expected):
    config = SourceConfig(
        id="src", name="Src", url="https://src.example/",
        fetch={"method": "http"}, extract={"method": "llm"},
        location={"default_city": "Tartu", "country": country, "geocode": False},
    )
    event = normalize_event(RawEvent(title="Laager", start_date="2027-06-15"), config)
    assert event.fts_config == expected


# ---------------------------------------------------------------------------
# A start that carries a zone is written as the wall clock of the source's country
# ---------------------------------------------------------------------------

def _jsonld_source(country: str | None = None) -> SourceConfig:
    return SourceConfig(
        id="jsonld-src", name="JSON-LD source", url="https://src.example/",
        fetch={"method": "http"}, extract={"method": "jsonld"},
        location={"default_city": "Kuopio", "country": country, "geocode": False},
    )


async def _normalized_jsonld(start: str, end: str | None = None, country: str | None = None):
    import json

    from events.extractors.jsonld import JsonLdExtractor
    from events.fetchers.base import FetchResult

    obj = {"@type": "Event", "name": "Ilta-avanto", "startDate": start}
    if end:
        obj["endDate"] = end
    html = f'<script type="application/ld+json">{json.dumps(obj)}</script>'
    config = _jsonld_source(country)
    raws = await JsonLdExtractor().extract(FetchResult(content=html, url=config.url), config)
    assert len(raws) == 1
    return normalize_event(raws[0], config)


class TestZonedStartsAreLocalWallClock:
    @pytest.mark.parametrize(("start", "local", "all_day"), [
        ("2026-01-15T16:00:00Z", datetime(2026, 1, 15, 18, 0), False),        # UTC, Finnish winter (+2)
        ("2026-07-15T15:00:00Z", datetime(2026, 7, 15, 18, 0), False),        # UTC, Finnish summer (+3)
        ("2026-07-15T12:00:00-04:00", datetime(2026, 7, 15, 19, 0), False),   # another zone's offset
        ("2026-07-15T17:00:00+02:00", datetime(2026, 7, 15, 18, 0), False),   # Central European summer
        ("2026-07-15T22:30:00Z", datetime(2026, 7, 16, 1, 30), False),        # crosses midnight
        ("2026-07-15T18:00:00.000+0300", datetime(2026, 7, 15, 18, 0), False),
        ("2026-07-15T18:00:00", datetime(2026, 7, 15, 18, 0), False),         # floating: as written
        ("2026-07-15", datetime(2026, 7, 15), True),                          # all-day: as written
    ])
    @pytest.mark.asyncio
    async def test_jsonld_start_of_a_finnish_source(self, start, local, all_day):
        event = await _normalized_jsonld(start)
        assert (event.starts_at, event.starts_at.tzinfo, event.is_all_day) == (local, None, all_day)

    @pytest.mark.asyncio
    async def test_crossing_midnight_moves_the_date_in_the_key(self):
        event = await _normalized_jsonld("2026-07-15T22:30:00Z", "2026-07-15T23:30:00Z")
        assert event.ends_at == datetime(2026, 7, 16, 2, 30)
        assert event.dedup_key == _event("Ilta-avanto", datetime(2026, 7, 16, 1, 30)).dedup_key

    @pytest.mark.asyncio
    async def test_the_zone_is_the_sources_country(self):
        # Estonia is on the same offsets as Finland; a source without a country
        # is normalized as the default country, Finland.
        assert (await _normalized_jsonld("2026-07-15T15:00:00Z", country="estonia")).starts_at == (
            datetime(2026, 7, 15, 18, 0)
        )
        assert (await _normalized_jsonld("2026-07-15T15:00:00Z")).starts_at == datetime(2026, 7, 15, 18, 0)

    @pytest.mark.asyncio
    async def test_linkedevents_start_in_utc(self):
        import json

        from events.extractors.json_map import JsonMapExtractor
        from events.fetchers.base import FetchResult

        config = SourceConfig(
            id="api-src", name="API", url="https://api.example/",
            fetch={"method": "api"}, extract={"method": "json_map"},
            location={"default_city": "Helsinki", "geocode": False},
        )
        item = {"name": {"fi": "Kesäkonsertti"}, "start_time": "2026-07-15T18:00:00Z",
                "end_time": "2026-07-15T21:00:00Z"}
        raws = await JsonMapExtractor().extract(FetchResult(content=json.dumps([item]), url=config.url), config)
        event = normalize_event(raws[0], config)
        assert (event.starts_at, event.ends_at) == (datetime(2026, 7, 15, 21, 0), datetime(2026, 7, 16, 0, 0))

    @pytest.mark.parametrize(("start_date", "start_time", "local"), [
        ("2026-07-15", "18:00", datetime(2026, 7, 15, 18, 0)),                 # floating, as the prompt asks
        ("2026-07-15", "15:00Z", datetime(2026, 7, 15, 18, 0)),
        ("2026-07-15", "17:00+02:00", datetime(2026, 7, 15, 18, 0)),
        ("2026-07-15", "11:00:00-04:00", datetime(2026, 7, 15, 18, 0)),
        ("15.7.2026", "15.00Z", datetime(2026, 7, 15, 18, 0)),
        ("2026-07-15T18:00:00+03:00", "18:00", datetime(2026, 7, 15, 18, 0)),
        ("2026-07-15T15:00:00Z", None, datetime(2026, 7, 15, 18, 0)),          # a time in the date field
    ])
    def test_llm_and_template_fields(self, sample_source_config, start_date, start_time, local):
        raw = RawEvent(title="Ilta-avanto", start_date=start_date, start_time=start_time)
        event = normalize_event(raw, sample_source_config)
        assert (event.starts_at, event.starts_at.tzinfo) == (local, None)

    def test_a_time_range_is_not_read_as_an_offset(self, sample_source_config):
        # "10:00-12:00" is a range on a page, not 10:00 at UTC-12: the event
        # starts at the first time (until 2026-12-01 such an event was dropped).
        raw = RawEvent(title="Kurssi", start_date="2026-07-15", start_time="10:00-12:00")
        event = normalize_event(raw, sample_source_config)
        assert (event.starts_at, event.is_all_day) == (datetime(2026, 7, 15, 10, 0), False)


# ---------------------------------------------------------------------------
# A time range is never a zone; a time inside the date string is the start
# ---------------------------------------------------------------------------

def _finnish_source() -> SourceConfig:
    return SourceConfig(
        id="fi-src", name="Finnish source", url="https://src.example/",
        fetch={"method": "http"}, extract={"method": "css_template"},
        location={"default_city": "Kuopio", "country": "finland", "geocode": False},
    )


class TestTimeRanges:
    @pytest.mark.parametrize(("date_str", "time_str", "hour"), [
        ("15.6.2026 10:00-12:00", None, 10),          # dateutil read -12:00 as a zone
        ("2026-06-15 18:00-20:00", None, 18),         # dateutil read -20:00 as a zone
        ("15.6.2026 klo 10:00-12:00", None, 10),      # the time was lost
        ("15.6.2026", "10:00-12:00", 10),             # the event had no start
        ("15.6.2026 10.00-12.00", None, 10),
        ("15.6.2026 klo 10.00", None, 10),
        ("15.6.2026", "10.00-12.00", 10),
        ("15.6.2026", "klo 10.00", 10),
        ("15.6.2026 10:00–12:00", None, 10),          # en dash
        ("15.6.2026", "10.00–12.00", 10),
        ("15.6.2026 10:00 — 12:00", None, 10),        # em dash
        ("2026-06-15 18:00 - 20:00", None, 18),
        ("15.06.2026 kell 10.00-12.00", None, 10),    # Estonian
        ("15.6.2026 klo 10-14", None, 10),            # hours only
        ("15.6.2026 10-14", None, 10),
        ("15.6.2026", "10-14", 10),
        ("2026-06-15 18:00", None, 18),
    ])
    def test_the_start_is_the_first_time_without_a_zone(self, date_str, time_str, hour):
        dt = _parse_datetime(date_str, time_str)
        assert (dt, dt.tzinfo) == (datetime(2026, 6, 15, hour, 0), None)

    @pytest.mark.parametrize(("date_str", "offset_hours"), [
        ("2026-06-15T18:00:00+03:00", 3),
        ("2026-06-15 18:00:00Z", 0),
        ("2026-06-15 18:00+03:00", 3),
        # A minus offset attached to a time after "T" is a zone, as ISO 8601
        # writes it; a page writes a range with a space, not a "T".
        ("2026-06-15T18:00-20:00", -20),
    ])
    def test_an_iso_timestamp_with_a_zone_keeps_it(self, date_str, offset_hours):
        dt = _parse_datetime(date_str, None)
        assert dt.replace(tzinfo=None) == datetime(2026, 6, 15, 18, 0)
        assert dt.utcoffset() == timedelta(hours=offset_hours)

    @pytest.mark.parametrize(("start_date", "local"), [
        ("2026-06-15T18:00:00+03:00", datetime(2026, 6, 15, 18, 0)),
        ("2026-06-15 18:00:00Z", datetime(2026, 6, 15, 21, 0)),
        ("2026-06-15T18:00-20:00", datetime(2026, 6, 16, 17, 0)),
    ])
    def test_a_zoned_iso_timestamp_is_still_converted(self, start_date, local):
        event = normalize_event(RawEvent(title="Ilta-avanto", start_date=start_date), _finnish_source())
        assert (event.starts_at, event.is_all_day) == (local, False)

    def test_a_finnish_page_range_starts_at_its_first_time_on_its_day(self):
        raw = RawEvent(title="Alkeiskurssi", start_date="15.6.2026 10:00-12:00")
        event = normalize_event(raw, _finnish_source())
        assert event.starts_at == datetime(2026, 6, 15, 10, 0)

    def test_a_time_inside_the_date_string_makes_the_event_timed(self):
        timed = normalize_event(RawEvent(title="Alkeiskurssi", start_date="15.6.2026 klo 10.00"),
                                _finnish_source())
        all_day = normalize_event(RawEvent(title="Alkeiskurssi", start_date="15.6.2026"), _finnish_source())
        assert (timed.is_all_day, all_day.is_all_day) == (False, True)

    def test_the_key_of_a_time_inside_the_date_string_has_the_time(self):
        event = normalize_event(RawEvent(title="Alkeiskurssi", start_date="15.6.2026 10:00-12:00"),
                                _finnish_source())
        assert event.dedup_key == _event("Alkeiskurssi", datetime(2026, 6, 15, 10, 0)).dedup_key
        assert event.dedup_key != _event("Alkeiskurssi", datetime(2026, 6, 15), all_day=True).dedup_key

    @pytest.mark.parametrize(("date_str", "expected"), [
        ("ensi kesänä", None),                                               # unreadable, as before
        ("1.6. – 30.08", datetime(2026, 6, 1)),                              # a date range, as before
    ])
    def test_what_is_not_a_time_is_read_as_before(self, date_str, expected):
        assert _parse_datetime(date_str, None, today=date(2026, 5, 10)) == expected


def test_embedding_is_the_same_in_every_process():
    # Stored embeddings are compared with ones computed by later runs, each a
    # new process; str hash() changes between processes (PYTHONHASHSEED).
    import json
    import os
    import subprocess
    import sys

    code = (
        "import asyncio, json\n"
        "from events.pipeline.dedup import Embedder\n"
        "print(json.dumps(asyncio.run(Embedder().embed('Alkeiskurssi Kuopio'))))\n"
    )
    vectors = [
        json.loads(subprocess.run(
            [sys.executable, "-c", code], env={**os.environ, "PYTHONHASHSEED": seed},
            capture_output=True, text=True, check=True,
        ).stdout)
        for seed in ("1", "2")
    ]
    assert vectors[0] == vectors[1]


class TestDayFirstDottedDates:
    """A dotted date is day.month.year in Finland and Estonia. dateutil reads it
    month first when the day is 12 or less, so 1.6.2026 became 6 January."""

    @pytest.mark.parametrize(("date_str", "time_str", "expected"), [
        ("1.6.2026", None, datetime(2026, 6, 1)),
        ("12.11.2026", None, datetime(2026, 11, 12)),
        ("01.06.2026", "18:00", datetime(2026, 6, 1, 18, 0)),
        ("1.6.2026 10:00-12:00", None, datetime(2026, 6, 1, 10, 0)),
        ("01.06.2026 klo 18.00", None, datetime(2026, 6, 1, 18, 0)),
        ("15.6.2026", None, datetime(2026, 6, 15)),          # was right before: the day cannot be a month
        ("2026-06-01", None, datetime(2026, 6, 1)),          # ISO is untouched
        ("2026-01-06", None, datetime(2026, 1, 6)),
    ])
    def test_dotted_date_is_read_day_first(self, date_str, time_str, expected):
        assert _parse_datetime(date_str, time_str) == expected

    def test_dotted_date_without_a_year_is_read_day_first(self):
        parsed = _parse_datetime("3.4.", None)
        assert (parsed.month, parsed.day) == (4, 3)

    def test_a_dotted_date_that_cannot_be_a_date_fails_as_before(self):
        assert _parse_datetime("31.2.2026", None) is None



class TestNumericDatesInTheCountrysOrder:
    """A date with slashes is read in the order of the source's country
    (`date_order` in its country config), as a dotted date is. dateutil read
    1/6/2026 as 6 January; Finnish and Estonian sources write d/m/yyyy."""

    @pytest.mark.parametrize(("date_str", "time_str", "expected"), [
        ("1/6/2026", None, datetime(2026, 6, 1)),
        ("15/6/2026", None, datetime(2026, 6, 15)),
        ("01/06/2026", "18:00", datetime(2026, 6, 1, 18, 0)),
        ("1/6/2026 18:30", None, datetime(2026, 6, 1, 18, 30)),
        ("1/6/2026 klo 18.30", None, datetime(2026, 6, 1, 18, 30)),
        ("1/6/2026 10:00-12:00", None, datetime(2026, 6, 1, 10, 0)),
        ("15.6.2026 10", None, datetime(2026, 6, 15, 10, 0)),
        ("15/6/2026 10", None, datetime(2026, 6, 15, 10, 0)),
        ("1.6.2026 9", None, datetime(2026, 6, 1, 9, 0)),
        ("2026-06-01", None, datetime(2026, 6, 1)),          # ISO is untouched
        ("2026-01-06", None, datetime(2026, 1, 6)),
        ("2026/06/01", None, datetime(2026, 6, 1)),          # year first: no order to choose
    ])
    def test_read_in_the_finnish_order(self, date_str, time_str, expected):
        assert _parse_datetime(date_str, time_str) == expected

    def test_slash_date_without_a_year_is_this_year(self):
        assert _parse_datetime("3/4", None, today=date(2026, 5, 10)) == datetime(2026, 4, 3)

    def test_a_slash_date_that_cannot_be_a_date_fails(self):
        assert _parse_datetime("31/2/2026", None) is None

    @pytest.mark.parametrize(("date_str", "expected"), [
        ("1/6/2026", datetime(2026, 1, 6)),
        ("1.6.2026", datetime(2026, 1, 6)),
        ("2026-06-01", datetime(2026, 6, 1)),
    ])
    def test_the_order_is_the_one_given(self, date_str, expected):
        assert _parse_datetime(date_str, None, date_order="mdy") == expected

    @pytest.mark.parametrize(("start_date", "local"), [
        ("15.6.2026 10", datetime(2026, 6, 15, 10, 0)),
        ("15/6/2026 10", datetime(2026, 6, 15, 10, 0)),
        ("1/6/2026 18:30", datetime(2026, 6, 1, 18, 30)),
    ])
    def test_an_hour_after_the_date_makes_the_event_timed(self, start_date, local):
        event = normalize_event(RawEvent(title="Alkeiskurssi", start_date=start_date), _finnish_source())
        assert (event.starts_at, event.is_all_day) == (local, False)
        assert event.dedup_key == _event("Alkeiskurssi", local).dedup_key

    @pytest.mark.parametrize("start_date", ["1/6/2026", "1.6.2026", "2026-06-01"])
    def test_a_date_alone_stays_all_day(self, start_date):
        event = normalize_event(RawEvent(title="Kesäleiri", start_date=start_date), _finnish_source())
        assert (event.starts_at, event.is_all_day) == (datetime(2026, 6, 1), True)

    @pytest.mark.parametrize("country_id", ["finland", "estonia"])
    def test_shipped_countries_write_the_day_first(self, country_id):
        from events.country import load_country

        assert load_country(country_id).date_order == "dmy"

    def test_the_order_comes_from_the_country_config(self, tmp_path, monkeypatch):
        from events import country
        from events.pipeline import normalize

        (tmp_path / "monthfirst.yaml").write_text(
            "id: monthfirst\nname: Month first\ntimezone: UTC\ndate_order: mdy\n"
        )
        monkeypatch.setattr(country, "COUNTRY_DIR", tmp_path)
        monkeypatch.setattr(country, "_cache", {})
        monkeypatch.setattr(normalize, "_locale_cache", {})
        config = _finnish_source().model_copy(
            update={"location": _finnish_source().location.model_copy(update={"country": "monthfirst"})},
        )
        slashed = normalize_event(RawEvent(title="Kesäleiri", start_date="1/6/2026"), config)
        dotted = normalize_event(RawEvent(title="Kesäleiri", start_date="1.6.2026"), config)
        assert (slashed.starts_at, dotted.starts_at) == (datetime(2026, 1, 6), datetime(2026, 1, 6))


class TestIsoDateWithAnHourAlone:
    """An ISO date followed by an hour alone ("2026-06-15 10", "2026-06-15T10")
    was read as 10:00 by dateutil while the event stayed all-day."""

    @pytest.mark.parametrize("start_date", ["2026-06-15 10", "2026-06-15T10", "2026-06-15 klo 10"])
    def test_an_hour_after_an_iso_date_makes_the_event_timed(self, start_date):
        event = normalize_event(RawEvent(title="Alkeiskurssi", start_date=start_date), _finnish_source())
        assert (event.starts_at, event.is_all_day) == (datetime(2026, 6, 15, 10, 0), False)
        assert event.dedup_key == _event("Alkeiskurssi", datetime(2026, 6, 15, 10, 0)).dedup_key

    @pytest.mark.parametrize(("start_date", "local", "all_day"), [
        ("2026-06-15", datetime(2026, 6, 15), True),                         # a date alone stays all-day
        ("2026-06-15T10:00", datetime(2026, 6, 15, 10, 0), False),
        ("2026-06-15T10:00:00", datetime(2026, 6, 15, 10, 0), False),
        ("2026-06-15 18:00", datetime(2026, 6, 15, 18, 0), False),
        ("2026-06-15 18:00-20:00", datetime(2026, 6, 15, 18, 0), False),
        ("2026-06-15T18:00:00+03:00", datetime(2026, 6, 15, 18, 0), False),  # zoned forms as before
        ("2026-06-15 18:00:00Z", datetime(2026, 6, 15, 21, 0), False),
        ("2026-06-15 18:00+03:00", datetime(2026, 6, 15, 18, 0), False),
        ("2026-06-15T18:00-20:00", datetime(2026, 6, 16, 17, 0), False),
    ])
    def test_other_iso_forms_are_read_as_before(self, start_date, local, all_day):
        event = normalize_event(RawEvent(title="Alkeiskurssi", start_date=start_date), _finnish_source())
        assert (event.starts_at, event.is_all_day) == (local, all_day)


def _estonian_source() -> SourceConfig:
    source = _finnish_source()
    return source.model_copy(update={"location": source.location.model_copy(update={"country": "estonia"})})


class TestMonthNames:
    """A date with a month name of the source's country (`months` in its country
    config) is day, month name, year. Until 2026-12-06 the month names were
    never read, so "15. kesäkuuta 2026" gave no start and the event was dropped."""

    @pytest.mark.parametrize(("start_date", "local"), [
        ("15. kesäkuuta 2026", datetime(2026, 6, 15)),       # partitive, as dates are written
        ("15. kesäkuu 2026", datetime(2026, 6, 15)),         # nominative
        ("15. kesä 2026", datetime(2026, 6, 15)),            # the short form the config lists
        ("1. tammikuuta 2027", datetime(2027, 1, 1)),
        ("31. joulukuuta 2026", datetime(2026, 12, 31)),
        ("15. Kesäkuuta 2026", datetime(2026, 6, 15)),
        ("15 kesäkuuta 2026", datetime(2026, 6, 15)),
        ("15. elokuuta", datetime(2026, 8, 15)),             # without a year: upcoming this year
    ])
    def test_finnish_month_names_give_an_all_day_date(self, start_date, local):
        event = normalize_event(
            RawEvent(title="Kesäleiri", start_date=start_date), _finnish_source(), today=date(2026, 5, 10),
        )
        assert (event.starts_at, event.is_all_day) == (local, True)

    @pytest.mark.parametrize(("start_date", "local"), [
        ("15. juuni 2026", datetime(2026, 6, 15)),
        ("1. jaanuar 2027", datetime(2027, 1, 1)),
        ("3. märts 2026", datetime(2026, 3, 3)),
        ("3. mai 2026", datetime(2026, 5, 3)),
        ("24. detsember 2026", datetime(2026, 12, 24)),
        ("15. sept 2026", datetime(2026, 9, 15)),            # abbreviations the config lists
        ("15. okt. 2026", datetime(2026, 10, 15)),
        ("1. mai", datetime(2026, 5, 1)),
    ])
    def test_estonian_month_names_give_an_all_day_date(self, start_date, local):
        event = normalize_event(
            RawEvent(title="Laager", start_date=start_date), _estonian_source(), today=date(2026, 5, 10),
        )
        assert (event.starts_at, event.is_all_day) == (local, True)

    @pytest.mark.parametrize(("start_date", "source", "local"), [
        ("15. kesäkuuta 2026 klo 18", _finnish_source(), datetime(2026, 6, 15, 18, 0)),
        ("15. kesäkuuta 2026 18:00", _finnish_source(), datetime(2026, 6, 15, 18, 0)),
        ("15. kesäkuuta 2026 klo 18.00-20.00", _finnish_source(), datetime(2026, 6, 15, 18, 0)),
        ("15. kesäkuuta klo 18.00", _finnish_source(), datetime(2026, 6, 15, 18, 0)),
        ("15. kesäkuuta 2026 10", _finnish_source(), datetime(2026, 6, 15, 10, 0)),
        ("15. juuni 2026 kell 18.00", _estonian_source(), datetime(2026, 6, 15, 18, 0)),
        ("15. juuni 2026 18:00", _estonian_source(), datetime(2026, 6, 15, 18, 0)),
    ])
    def test_a_time_after_a_month_name_date_makes_the_event_timed(self, start_date, source, local):
        event = normalize_event(
            RawEvent(title="Konsertti", start_date=start_date), source, today=date(2026, 5, 10),
        )
        assert (event.starts_at, event.is_all_day) == (local, False)
        assert event.dedup_key == _event("Konsertti", local).dedup_key

    def test_a_separate_time_applies_to_a_month_name_date(self):
        event = normalize_event(
            RawEvent(title="Konsertti", start_date="15. kesäkuuta 2026", start_time="klo 18.30"),
            _finnish_source(),
        )
        assert (event.starts_at, event.is_all_day) == (datetime(2026, 6, 15, 18, 30), False)

    @pytest.mark.parametrize(("start_date", "source"), [
        ("15. juuni 2026", _finnish_source()),               # an Estonian month in a Finnish source
        ("15. kesäkuuta 2026", _estonian_source()),
        ("31. helmikuuta 2026", _finnish_source()),          # no such day
        ("15. jotain 2026", _finnish_source()),               # no month
    ])
    def test_a_month_name_the_country_does_not_have_gives_no_start(self, start_date, source):
        assert normalize_event(RawEvent(title="Konsertti", start_date=start_date), source) is None

    @pytest.mark.parametrize(("start_date", "source", "local", "all_day"), [
        ("1.6.2026", _finnish_source(), datetime(2026, 6, 1), True),        # numeric forms as before
        ("1/6/2026", _finnish_source(), datetime(2026, 6, 1), True),
        ("15.6.2026 10", _finnish_source(), datetime(2026, 6, 15, 10, 0), False),
        ("15.06.2026 kell 10.00", _estonian_source(), datetime(2026, 6, 15, 10, 0), False),
        ("2026-06-15", _estonian_source(), datetime(2026, 6, 15), True),
        ("15 June 2026", _finnish_source(), datetime(2026, 6, 15), True),   # English, still dateutil's
    ])
    def test_other_forms_are_read_as_before(self, start_date, source, local, all_day):
        event = normalize_event(RawEvent(title="Konsertti", start_date=start_date), source)
        assert (event.starts_at, event.is_all_day) == (local, all_day)


class TestYearlessDateRolloverAndLocaleIsolation:
    """Year-less dates roll forward to next year when more than `yearless_past_days`
    in the past, and countries without locale fields inherit no Finnish defaults."""

    @pytest.mark.parametrize(("start_date", "expected"), [
        ("3.1.", datetime(2027, 1, 3)),
        ("3/1", datetime(2027, 1, 3)),
        ("3. tammikuuta", datetime(2027, 1, 3)),
        ("1.10.", datetime(2027, 10, 1)),       # 66 days in the past (> 60)
        ("15.10.", datetime(2026, 10, 15)),     # 52 days in the past (<= 60)
        ("20.12.", datetime(2026, 12, 20)),     # upcoming this year
    ])
    def test_yearless_dates_in_december_roll_to_next_year(self, start_date, expected):
        event = normalize_event(
            RawEvent(title="Talvileiri", start_date=start_date),
            _finnish_source(),
            today=date(2026, 12, 6),
        )
        assert event.starts_at == expected

    def test_leap_day_without_year_before_leap_year_rolls_to_leap_year(self):
        event = normalize_event(
            RawEvent(title="Karkauspäivä", start_date="29.2."),
            _finnish_source(),
            today=date(2027, 12, 15),
        )
        assert event.starts_at == datetime(2028, 2, 29)

    def test_country_without_locale_inherits_no_finnish_months_keywords_or_cities(self, tmp_path, monkeypatch):
        from events import country
        from events.pipeline import normalize

        (tmp_path / "minimal.yaml").write_text(
            "id: minimal\nname: Minimal\ntimezone: UTC\nyearless_past_days: 10\n"
        )
        monkeypatch.setattr(country, "COUNTRY_DIR", tmp_path)
        monkeypatch.setattr(country, "_cache", {})
        monkeypatch.setattr(normalize, "_locale_cache", {})
        src = _finnish_source().model_copy(
            update={
                "tags": [],
                "location": _finnish_source().location.model_copy(
                    update={"country": "minimal", "default_city": "hki"}
                ),
            },
        )
        # Finnish month name is rejected when country config omits `months`
        assert normalize_event(RawEvent(title="Test", start_date="15. kesäkuuta 2026"), src) is None
        # Finnish keyword and city variant are not inherited
        ev = normalize_event(
            RawEvent(title="Kamppailulaji taaperoille", start_date="1.12.", city="hki"),
            src,
            today=date(2026, 12, 15),
        )
        assert ev.starts_at == datetime(2027, 12, 1)  # 14 days ago > custom 10-day window
        assert ev.categories == [EventCategory.OTHER]
        assert ev.city == "Hki"


class TestGeocoderCountryConfigAndUserAgent:
    @pytest.mark.asyncio
    async def test_geocoder_reads_country_yaml_and_configured_user_agent(self, tmp_path, monkeypatch):
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, MagicMock

        from events import country
        from events.pipeline import geocode as geocode_mod
        from events.pipeline.geocode import Geocoder

        (tmp_path / "sweden.yaml").write_text(
            "id: sweden\nname: Sweden\ncountry_codes: [se]\ntimezone: Europe/Stockholm\n"
        )
        monkeypatch.setattr(country, "COUNTRY_DIR", tmp_path)
        monkeypatch.setattr(country, "_cache", {})
        monkeypatch.setenv("EVENTS_CONTACT", "events@example.org")
        monkeypatch.setattr("asyncio.sleep", AsyncMock())

        fake_client = MagicMock()
        fake_client.geocode = AsyncMock(return_value=SimpleNamespace(latitude=59.3293, longitude=18.0686))
        nominatim_cls = MagicMock(return_value=fake_client)
        monkeypatch.setattr(geocode_mod, "Nominatim", nominatim_cls)

        src = SourceConfig(
            id="se-src",
            name="Swedish source",
            url="https://src.example/",
            fetch={"method": "http"},
            extract={"method": "smart"},
            location={"default_city": "Stockholm", "country": "sweden", "geocode": True},
        )
        ev = normalize_event(
            RawEvent(title="Sommarläger", start_date="2026-06-15", address="Vasagatan 1", city="Stockholm"),
            src,
        )
        geocoder = Geocoder()
        result = await geocoder.geocode_event(ev, src)

        assert (result.latitude, result.longitude) == (59.3293, 18.0686)
        assert nominatim_cls.call_args.kwargs["user_agent"] == (
            "HobbyEventsFI/0.1 (hobby event aggregator; +events@example.org)"
        )
        fake_client.geocode.assert_awaited_once_with(
            "Vasagatan 1, Stockholm, Sweden",
            exactly_one=True,
            country_codes=["se"],
            language="se",
        )

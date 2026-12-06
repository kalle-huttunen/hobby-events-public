"""Tests for country configuration: the full-text search configuration."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from events import country
from events.country import CountryConfig


def test_fts_config_must_be_a_postgres_16_configuration():
    # A name Postgres does not have makes every q= search answer 500 and every
    # insert of that country fail (`text search configuration "bogus" does not exist`).
    with pytest.raises(ValidationError, match="bogus"):
        CountryConfig(id="xx", name="X", fts_config="bogus")
    assert CountryConfig(id="ee", name="Estonia", fts_config="simple").fts_config == "simple"
    assert CountryConfig(id="fi", name="Finland", fts_config="finnish").fts_config == "finnish"


def test_shipped_country_configs_are_valid():
    for path in sorted(country.COUNTRY_DIR.glob("*.yaml")):
        country.load_country(path.stem)


@pytest.fixture
def country_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(country, "COUNTRY_DIR", tmp_path)
    monkeypatch.setattr(country, "_cache", {})
    monkeypatch.setattr(country, "_reported_broken", set())
    return tmp_path


def test_a_broken_country_file_does_not_take_search_down_for_the_others(country_dir):
    (country_dir / "finland.yaml").write_text("id: finland\nname: Finland\nfts_config: finnish\n")
    (country_dir / "sweden.yaml").write_text("id: sweden\nname: Sweden\nfts_config: swedish\n")
    (country_dir / "bogus.yaml").write_text("id: bogus\nname: Bogus\nfts_config: bogus\n")
    (country_dir / "broken.yaml").write_text("id: broken\nname: [unclosed\n")
    assert country.all_fts_configs() == ["finnish", "simple", "swedish"]
    # Logged once per file, not on every search.
    assert country._reported_broken == {"bogus", "broken"}


def test_default_country_without_its_file_is_still_on_finnish_time(country_dir):
    # The iCal extractor moves a time that carries a zone into the country's zone.
    # With "UTC" here every such time of a Finnish source would be stored two or
    # three hours early, and nothing would say so.
    assert country.get_default_country().timezone == "Europe/Helsinki"


def test_yearless_past_days_cannot_be_negative():
    with pytest.raises(ValidationError, match="yearless_past_days"):
        CountryConfig(id="xx", name="X", yearless_past_days=-1)
    assert CountryConfig(id="xx", name="X").yearless_past_days == 60
    assert not hasattr(CountryConfig(id="xx", name="X").discovery, "date_patterns")

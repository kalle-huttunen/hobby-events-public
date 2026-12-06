"""Tests for country-aware discovery — Estonia support and Finland backward compat."""

from __future__ import annotations

import pytest
from unittest.mock import patch, MagicMock

from events.discovery.seeds import SearchSeed
from events.discovery.models import SeedSource


# ---------------------------------------------------------------------------
# SearchSeed country-awareness
# ---------------------------------------------------------------------------

class TestSearchSeedCountryAware:
    def test_finland_defaults(self):
        """SearchSeed('finland') uses Finnish cities and templates."""
        seed = SearchSeed(country_id="finland")
        queries = seed.generate_queries()
        assert len(queries) > 0
        # Should contain Finnish city names
        assert any("Helsinki" in q for q in queries)
        # Should contain Finnish hobby terms
        assert any("harrastukset" in q or "urheiluseura" in q for q in queries)

    def test_estonia_uses_estonian_municipalities(self):
        """SearchSeed('estonia') loads cities from country config."""
        seed = SearchSeed(country_id="estonia")
        cities = seed._get_cities()
        # Estonia config has municipalities like tallinn, tartu, narva
        city_names_lower = [c.lower() for c in cities]
        assert "tallinn" in city_names_lower
        assert "tartu" in city_names_lower

    def test_estonia_uses_estonian_search_terms(self):
        """SearchSeed('estonia') generates templates from hobby_search_terms."""
        seed = SearchSeed(country_id="estonia")
        templates = seed._get_templates()
        assert len(templates) > 0
        # Should contain Estonian hobby terms from config
        template_text = " ".join(templates)
        assert "judo" in template_text or "tants" in template_text or "spordiklubi" in template_text

    def test_estonia_generates_queries(self):
        """Full query generation for Estonia produces city+term combinations."""
        seed = SearchSeed(country_id="estonia")
        queries = seed.generate_queries()
        assert len(queries) > 0
        # Should have Estonian cities with Estonian terms
        assert any("Tallinn" in q for q in queries)
        # Should NOT have Finnish-specific terms
        assert not any("harrastukset" in q for q in queries)
        assert not any("urheiluseura" in q for q in queries)

    def test_custom_cities_override(self):
        """Explicit city list overrides country config."""
        seed = SearchSeed(country_id="estonia")
        queries = seed.generate_queries(cities=["Tallinn", "Tartu"])
        cities_in_queries = set()
        for q in queries:
            for city in ["Tallinn", "Tartu"]:
                if city in q:
                    cities_in_queries.add(city)
        assert cities_in_queries == {"Tallinn", "Tartu"}

    def test_unknown_country_falls_back_to_finnish(self):
        """Unknown country falls back to Finnish defaults."""
        seed = SearchSeed(country_id="nonexistent")
        cities = seed._get_cities()
        assert "Helsinki" in cities


# ---------------------------------------------------------------------------
# BusinessRegisterSeed — Estonia
# ---------------------------------------------------------------------------

class TestEstonianBusinessRegister:
    @pytest.mark.asyncio
    async def test_collect_estonia_calls_api(self):
        """Estonian business register queries ariregister.rik.ee with q= param."""
        from events.discovery.business_seed import BusinessRegisterSeed

        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json.return_value = {
            "status": "OK",
            "data": [
                {"name": "Tallinna Judoklubi MTÜ", "reg_code": 80123456},
                {"name": "Tartu Tantsukool OÜ", "reg_code": 80234567},
            ],
        }

        with patch("httpx.AsyncClient") as mock_client_cls:
            mock_client = MagicMock()
            mock_client.__aenter__ = lambda s: _async_return(mock_client)
            mock_client.__aexit__ = lambda s, *a: _async_return(None)
            mock_client.get = lambda *a, **kw: _async_return(mock_response)
            mock_client_cls.return_value = mock_client

            seed = BusinessRegisterSeed()
            candidates = await seed.collect(country_id="estonia")

        assert len(candidates) >= 1
        assert all(c.seed_source == SeedSource.BUSINESS_REGISTER for c in candidates)
        assert all(".ee" in c.url for c in candidates)

    @pytest.mark.asyncio
    async def test_collect_finland_still_works(self):
        """Finnish business register path is not broken."""
        from events.discovery.business_seed import BusinessRegisterSeed

        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json.return_value = {"companies": []}

        with patch("httpx.AsyncClient") as mock_client_cls:
            mock_client = MagicMock()
            mock_client.__aenter__ = lambda s: _async_return(mock_client)
            mock_client.__aexit__ = lambda s, *a: _async_return(None)
            mock_client.get = lambda *a, **kw: _async_return(mock_response)
            mock_client_cls.return_value = mock_client

            seed = BusinessRegisterSeed()
            candidates = await seed.collect(country_id="finland")

        # No companies returned → 0 candidates, but no crash
        assert candidates == []


# ---------------------------------------------------------------------------
# SeedSource enum
# ---------------------------------------------------------------------------

class TestSeedSourceEnum:
    def test_business_register_value(self):
        assert SeedSource.BUSINESS_REGISTER == "business_register"

    def test_prh_still_exists(self):
        assert SeedSource.PRH == "prh"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

async def _async_return(value):
    return value

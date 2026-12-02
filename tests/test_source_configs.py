"""Checks over the source configs in config/sources/ themselves."""

from __future__ import annotations

import html
import re

import yaml

from events.config import CONFIG_DIR, COUNTRY_DIR

_CHAR_REF = re.compile(r"&(#\d+|#x[0-9a-f]+|[a-z]+);", re.IGNORECASE)


def _urls() -> list[tuple[str, str]]:
    found = []
    for path in sorted(CONFIG_DIR.glob("*.yaml")):
        data = yaml.safe_load(path.read_text()) or {}
        if data.get("url"):
            found.append((path.name, data["url"]))
        if (data.get("api") or {}).get("base_url"):
            found.append((path.name, data["api"]["base_url"]))
    return found


def test_no_source_url_holds_an_html_character_reference():
    # A URL copied from page source keeps entities like &#038; or &amp;, so its
    # query string reaches the server as "&#038;ical=1" and asks for another page.
    urls = _urls()
    assert len(urls) > 1000
    damaged = [
        f"{name}: {url}" for name, url in urls
        if any(html.unescape(m.group(0)) != m.group(0) for m in _CHAR_REF.finditer(url))
    ]
    assert damaged == []


def test_every_source_country_names_a_country_config():
    # location.country is a country config id ("estonia"), not an ISO code
    # ("EE"): an unknown id silently gets default locale, geocoding and search.
    countries = {p.stem for p in COUNTRY_DIR.glob("*.yaml")}
    unknown = []
    for path in sorted(CONFIG_DIR.glob("*.yaml")):
        country = ((yaml.safe_load(path.read_text()) or {}).get("location") or {}).get("country")
        if country is not None and country not in countries:
            unknown.append(f"{path.name}: {country}")
    assert unknown == []

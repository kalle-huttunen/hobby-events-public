"""Business register seed — find hobby organizations from national registries.

Country-agnostic: each country configures its register API in the country YAML.
Falls back to web search if no register API is configured.
"""

from __future__ import annotations

from urllib.parse import urlparse

import httpx
import structlog

from events.config import user_agent
from events.fetchers.gate import gate

from .models import SeedSource, URLCandidate

logger = structlog.get_logger()

# Hobby-related search terms by category (used across all countries)
HOBBY_SEARCH_TERMS: dict[str, list[str]] = {
    "martial_arts": ["MMA", "judo", "karate", "taekwondo", "kickboxing", "BJJ", "kamppailulaji"],
    "dance": ["tanssi", "dance", "baletti", "ballet"],
    "sports": ["urheilu", "sport", "fitness", "gym", "kuntosali"],
    "music": ["musiikki", "music", "orkesteri", "kuoro"],
    "climbing": ["kiipeily", "climbing", "bouldering"],
    "yoga": ["jooga", "yoga", "pilates"],
    "outdoor": ["retkeily", "hiking", "melonta", "partio"],
    "art": ["taide", "art", "galleria", "keramiikka"],
}


class BusinessRegisterSeed:
    """
    Find hobby organizations from national business/association registers.

    Supports:
    - Finland: PRH YTJ API (avoindata.prh.fi)
    - Other countries: configure register_api in country YAML
    """

    def __init__(self, timeout: float = 15.0):
        self.timeout = timeout

    async def collect(
        self,
        country_id: str = "finland",
        categories: list[str] | None = None,
        max_per_category: int = 100,
    ) -> list[URLCandidate]:
        """Search the business register for hobby organizations."""
        candidates: list[URLCandidate] = []
        seen: set[str] = set()

        if country_id == "finland":
            categories = categories or list(HOBBY_SEARCH_TERMS.keys())
            candidates = await self._collect_finland(categories, max_per_category, seen)
        elif country_id == "estonia":
            candidates = await self._collect_estonia(max_per_category, seen)
        else:
            logger.info("business_register_not_configured", country=country_id)

        logger.info("business_seed_complete", candidates=len(candidates), country=country_id)
        return candidates

    async def _collect_finland(
        self,
        categories: list[str],
        max_per_category: int,
        seen: set[str],
    ) -> list[URLCandidate]:
        """Collect from PRH YTJ API (Finnish business register)."""
        candidates = []

        async with httpx.AsyncClient(timeout=self.timeout) as client:
            for category in categories:
                terms = HOBBY_SEARCH_TERMS.get(category, [])
                for term in terms:
                    try:
                        resp = await gate.get(
                            client,
                            "https://avoindata.prh.fi/opendata-ytj-api/v3/companies",
                            check_robots=False,
                            headers={"User-Agent": user_agent()},
                            params={
                                "name": term,
                                "companyForm": "RY",  # Registered association
                                "maxResults": max_per_category,
                            },
                        )
                        if resp.status_code != 200:
                            continue

                        data = resp.json()
                        for company in data.get("companies", []):
                            names = company.get("names", [])
                            if not names:
                                continue

                            name = names[0].get("name", "")
                            bid = company.get("businessId", {}).get("value", "")

                            if bid in seen or not name:
                                continue
                            seen.add(bid)

                            # PRH doesn't include website URLs.
                            # Generate likely domain from association name (alphanumeric only).
                            import re as _re

                            slug = (
                                name.lower()
                                .replace(" ry", "")
                                .replace(" r.y.", "")
                                .replace("ä", "a")
                                .replace("ö", "o")
                                .replace("å", "a")
                            )
                            slug = _re.sub(r"[^a-z0-9]", "", slug)
                            if not slug:
                                continue
                            likely_url = f"https://www.{slug}.fi"

                            candidates.append(URLCandidate(
                                url=likely_url,
                                name=name,
                                category_hint=category,
                                seed_source=SeedSource.PRH,
                                seed_detail=f"YTJ:{bid}",
                            ))

                    except Exception as e:
                        logger.debug("prh_search_error", term=term, error=str(e))

        return candidates

    # Estonian hobby organization name prefixes used in the business register.
    # These are searched as-is via the autocomplete API (param: q).
    ESTONIAN_HOBBY_PREFIXES: list[str] = [
        "spordiklubi",
        "jalgpalliklubi",
        "korvpalliklubi",
        "ujumisklubi",
        "tenniseklubi",
        "judoklubi",
        "karateclub",
        "karateklubi",
        "tantsukool",
        "tantsustuudio",
        "muusikakool",
        "kunstikool",
        "joogastuudio",
        "spordiselts",
        "kergejoustikuklubi",
        "vorkpalliklubi",
        "sulgpalliklubi",
        "maadlusklubi",
        "poksiclub",
        "poksiklubi",
        "kiipemisklubi",
        "veespordi",
        "rattaklubi",
        "jooksuklubi",
        "triatloniklubi",
        "crossfit",
    ]

    async def _collect_estonia(
        self,
        max_per_category: int,
        seen: set[str],
    ) -> list[URLCandidate]:
        """Collect from Estonian e-Business Register (ariregister.rik.ee).

        Uses the autocomplete API (param: ``q``) with hobby-specific name
        prefixes.  The API returns up to 10 matches per query, so we issue
        many targeted queries to maximise coverage.
        """
        from events.country import load_country

        config = load_country("estonia")
        api_url = config.discovery.business_register_api
        if not api_url:
            logger.info("estonian_register_no_api_url")
            return []

        candidates = []
        async with httpx.AsyncClient(timeout=self.timeout) as client:
            for term in self.ESTONIAN_HOBBY_PREFIXES:
                try:
                    resp = await gate.get(
                        client, api_url, check_robots=False,
                        headers={"User-Agent": user_agent()}, params={"q": term},
                    )
                    if resp.status_code != 200:
                        continue

                    data = resp.json()
                    items = data.get("data", [])

                    for item in items[:max_per_category]:
                        name = item.get("name", "")
                        reg_code = str(item.get("reg_code", ""))

                        if reg_code in seen or not name:
                            continue
                        seen.add(reg_code)

                        # Build a plausible domain from the organization name.
                        slug = _slugify_estonian(name)
                        if not slug or len(slug) < 3:
                            continue
                        likely_url = f"https://www.{slug}.ee"

                        candidates.append(URLCandidate(
                            url=likely_url,
                            name=name,
                            category_hint=_guess_category(term),
                            seed_source=SeedSource.BUSINESS_REGISTER,
                            seed_detail=f"ariregister:{reg_code}",
                        ))

                except Exception as e:
                    logger.debug("estonian_register_error", term=term, error=str(e))

        return candidates


class WebSearchSeed:
    """
    Discover event sources via web search.

    Uses free search alternatives since Google Custom Search is closed to new customers.
    Country-agnostic: search queries are generated from country config.
    """

    def __init__(self, timeout: float = 15.0):
        self.timeout = timeout

    def generate_queries(
        self,
        cities: list[str],
        event_words: list[str] | None = None,
        hobby_words: list[str] | None = None,
    ) -> list[str]:
        """Generate search queries for discovering event sources."""
        event_words = event_words or ["tapahtumat", "events", "kalenteri"]
        hobby_words = hobby_words or ["harrastukset", "kurssit", "leirit"]

        queries = []
        for city in cities:
            for word in event_words:
                queries.append(f"{city} {word}")
            for word in hobby_words:
                queries.append(f"{city} {word}")
        return queries

    async def search_with_api(
        self,
        queries: list[str],
        search_api_url: str,
        api_key: str | None = None,
    ) -> list[URLCandidate]:
        """Execute searches via a configured search API (SerpAPI, Brave, etc.)."""
        candidates = []
        seen_domains: set[str] = set()

        async with httpx.AsyncClient(timeout=self.timeout) as client:
            for query in queries:
                try:
                    params = {"q": query}
                    headers = {"User-Agent": user_agent()}
                    if api_key:
                        # Support Brave (X-Subscription-Token) and Bearer token APIs
                        if "brave" in search_api_url.lower():
                            headers["X-Subscription-Token"] = api_key
                            headers["Accept"] = "application/json"
                        else:
                            headers["Authorization"] = f"Bearer {api_key}"

                    resp = await gate.get(
                        client, search_api_url, check_robots=False,
                        params=params, headers=headers,
                    )
                    if resp.status_code != 200:
                        logger.debug("search_api_error", query=query, status=resp.status_code)
                        continue

                    results = resp.json()
                    # Handle common search API response formats
                    # Brave: results.web.results[].url
                    # SerpAPI: results.organic_results[].link
                    items = (
                        results.get("web", {}).get("results", []) or
                        results.get("organic_results", []) or
                        results.get("results", []) or
                        []
                    )

                    for item in items:
                        url = item.get("url") or item.get("link") or item.get("href", "")
                        if not url:
                            continue

                        domain = urlparse(url).netloc.lower()
                        if domain in seen_domains:
                            continue

                        # Skip aggregator/social/generic sites
                        if any(skip in domain for skip in [
                            "facebook.com", "instagram.com", "youtube.com",
                            "twitter.com", "linkedin.com", "google.com",
                            "wikipedia.org", "reddit.com",
                        ]):
                            continue

                        seen_domains.add(domain)
                        candidates.append(URLCandidate(
                            url=url,
                            name=item.get("title", domain),
                            seed_source=SeedSource.SEARCH,
                            seed_detail=query,
                        ))

                except Exception as e:
                    logger.debug("search_error", query=query, error=str(e))

        logger.info("web_search_seed_complete", candidates=len(candidates))
        return candidates


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _slugify_estonian(name: str) -> str:
    """Turn an Estonian organization name into a plausible domain slug.

    Strips legal-form suffixes, quotes, punctuation, and transliterates
    common Estonian diacritics.
    """
    import re

    s = name.lower()
    # Remove legal-form suffixes
    for suffix in (" mtü", " mtu", " oü", " ou", " as", " sa",
                    " osaühing", " osauhing", " aktsiaselts",
                    " tulundusühistu", " tulundusuhistu",
                    " sihtasutus"):
        s = s.replace(suffix, "")
    # Remove legal-form prefixes
    for prefix in ("mittetulundusühing ", "mittetulundusuhing ", "mtü ", "mtu ",
                    "osaühing ", "osauhing ", "aktsiaselts ",
                    "tulundusühistu ", "tulundusuhistu ", "sihtasutus "):
        s = s.removeprefix(prefix)
    # Strip quotes and punctuation
    s = re.sub(r'["\'"&.,;:!?()[\]{}/\\#@+*=]', "", s)
    # Transliterate Estonian diacritics
    for old, new in [("ä", "a"), ("ö", "o"), ("ü", "u"), ("õ", "o"),
                     ("š", "s"), ("ž", "z")]:
        s = s.replace(old, new)
    # Collapse whitespace / hyphens to nothing
    s = re.sub(r"[\s\-]+", "", s)
    return s.strip()


_TERM_CATEGORY: dict[str, str] = {
    "spordiklubi": "sports", "spordiselts": "sports",
    "jalgpalliklubi": "sports", "korvpalliklubi": "sports",
    "vorkpalliklubi": "sports", "sulgpalliklubi": "sports",
    "ujumisklubi": "sports", "tenniseklubi": "sports",
    "kergejoustikuklubi": "sports", "rattaklubi": "sports",
    "jooksuklubi": "sports", "triatloniklubi": "sports",
    "crossfit": "sports", "veespordi": "sports",
    "judoklubi": "martial_arts", "karateclub": "martial_arts",
    "karateklubi": "martial_arts", "maadlusklubi": "martial_arts",
    "poksiclub": "martial_arts", "poksiklubi": "martial_arts",
    "kiipemisklubi": "sports",
    "tantsukool": "dance", "tantsustuudio": "dance",
    "muusikakool": "music", "kunstikool": "art",
    "joogastuudio": "wellness",
}


def _guess_category(term: str) -> str:
    """Map a search term to a hobby category."""
    return _TERM_CATEGORY.get(term, "sports")

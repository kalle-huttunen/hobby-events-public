"""Seed collectors — gather candidate URLs from public databases and web searches.

Country-specific seed sources:
- Finland: Lipas sports facility DB, federation member lists
- Other countries: implement by adding new seed classes and
  registering them in COUNTRY_SEEDS.
"""

from __future__ import annotations

import re
from urllib.parse import urljoin, urlparse

import httpx
import structlog
from bs4 import BeautifulSoup

from events.config import user_agent
from events.fetchers.gate import gate

from .models import URLCandidate, SeedSource

logger = structlog.get_logger()

# Lipas sport facility type codes for hobby-relevant categories
# Full list: https://lipas.fi/api
LIPAS_TYPE_CODES = {
    # Indoor sports (Lipas V2 type codes)
    2110: "sports",           # Kuntokeskus (fitness center)
    2120: "sports",           # Kuntosali (gym)
    2150: "sports",           # Liikuntasali (sports hall)
    2210: "sports",           # Liikuntahalli (sports hall)
    3110: "sports",           # Uimahalli (swimming hall)
    # Martial arts / combat
    2140: "martial_arts",     # Kamppailulajien sali
    2130: "martial_arts",     # Voimailusali (strength sports)
    # Dance
    2350: "dance",            # Tanssi-/ryhmäliikuntatila
    # Climbing
    2370: "sports",           # Sisäkiipeilyseinä
    # Multi-purpose
    2220: "sports",           # Monitoimihalli/areena
}

# Common Finnish sport federation URLs (member list pages)
FEDERATION_MEMBER_PAGES = [
    ("Judoliitto", "https://judoliitto.fi/seurat/", "martial_arts"),
    ("Painiliitto", "https://www.painiliitto.fi/seurat/", "martial_arts"),
    ("Palloliitto", "https://www.palloliitto.fi/jasenseurat/", "sports"),
    ("Koripalloliitto", "https://www.basket.fi/jasenseurat/", "sports"),
    ("Lentopalloliitto", "https://www.lentopalloliitto.fi/jasenseurat/", "sports"),
    ("Tennisliitto", "https://www.tennis.fi/seurat/", "sports"),
    ("Uimaliitto", "https://www.uimaliitto.fi/jasenseurat/", "sports"),
    ("Voimisteluliitto", "https://www.voimistelu.fi/seurat/", "sports"),
    ("Yleisurheiluliitto", "https://www.yleisurheilu.fi/seurat/", "sports"),
    ("Tanssiurheiluliitto", "https://www.tanssiurheilu.fi/seurat/", "dance"),
    ("Suunnistusliitto", "https://www.suunnistusliitto.fi/seurat/", "outdoor"),
    ("Kiipeilyliitto", "https://www.climbing.fi/seurat/", "sports"),
    ("Ratsastajainliitto", "https://www.ratsastus.fi/ratsastusseurat/", "sports"),
    ("Hiihtoseurat", "https://www.hiihtoliitto.fi/seurat/", "sports"),
    ("Golfliitto", "https://golf.fi/seurat/", "sports"),
    ("Taekwondoliitto", "https://www.suomentaekwondoliitto.fi/seurat/", "martial_arts"),
    ("Salibandyliitto", "https://salibandy.fi/fi/seurat/", "sports"),
]


class LipasSeed:
    """
    Collect venue URLs from the Lipas sports facility database.

    Lipas (lipas.fi) is maintained by the Ministry of Education and Culture.
    It has structured data on thousands of sports venues including website URLs.
    """

    LIPAS_API = "https://api.lipas.fi/v2"

    def __init__(self, timeout: float = 30.0):
        self.timeout = timeout

    async def collect(
        self,
        type_codes: dict[int, str] | None = None,
        cities: list[str] | None = None,
    ) -> list[URLCandidate]:
        """Query Lipas V2 API for sports facilities and extract their website URLs."""
        type_codes = type_codes or LIPAS_TYPE_CODES
        candidates: list[URLCandidate] = []
        seen_domains: set[str] = set()

        async with httpx.AsyncClient(timeout=self.timeout) as client:
            for type_code, category in type_codes.items():
                try:
                    page = 1
                    while True:
                        resp = await gate.get(
                            client,
                            f"{self.LIPAS_API}/sports-sites",
                            check_robots=False,
                            headers={"User-Agent": user_agent()},
                            params={
                                "type-codes": str(type_code),
                                "page-size": 100,
                                "page": page,
                            },
                        )
                        resp.raise_for_status()
                        data = resp.json()

                        items = data.get("items", [])
                        if not items:
                            break

                        for place in items:
                            www = place.get("www", "")
                            name = place.get("name", "")

                            if not www:
                                continue

                            if not www.startswith("http"):
                                www = "https://" + www

                            domain = urlparse(www).netloc.lower()
                            if domain in seen_domains:
                                continue
                            seen_domains.add(domain)

                            candidates.append(URLCandidate(
                                url=www,
                                name=name,
                                category_hint=category,
                                seed_source=SeedSource.LIPAS,
                                seed_detail=f"type_{type_code}",
                            ))

                        # Check pagination
                        pagination = data.get("pagination", {})
                        if page >= pagination.get("total-pages", 1):
                            break
                        page += 1

                except Exception as e:
                    logger.warning("lipas_fetch_error", type_code=type_code, error=str(e))

        logger.info("lipas_seed_complete", candidates=len(candidates))
        return candidates


class FederationSeed:
    """
    Collect club URLs from national sport federation member lists.

    Most Finnish sport federations publish their member clubs with links.
    We crawl each federation's member page and extract club website URLs.
    """

    def __init__(self, timeout: float = 30.0):
        self.timeout = timeout

    async def collect(
        self,
        federations: list[tuple[str, str, str]] | None = None,
    ) -> list[URLCandidate]:
        """Crawl federation member pages and extract club URLs."""
        federations = federations or FEDERATION_MEMBER_PAGES
        candidates: list[URLCandidate] = []
        seen_domains: set[str] = set()

        async with httpx.AsyncClient(
            timeout=self.timeout,
            follow_redirects=True,
            headers={"User-Agent": user_agent()},
        ) as client:
            for fed_name, url, category in federations:
                try:
                    resp = await gate.get(client, url)
                    if resp.status_code >= 400:
                        logger.warning("federation_fetch_fail", federation=fed_name, status=resp.status_code)
                        continue

                    soup = BeautifulSoup(resp.text, "lxml")

                    # Extract all outgoing links that look like club websites
                    for link in soup.find_all("a", href=True):
                        href = link["href"]
                        if not href.startswith("http"):
                            continue

                        domain = urlparse(href).netloc.lower()

                        # Skip links back to the federation itself
                        fed_domain = urlparse(url).netloc.lower()
                        if domain == fed_domain:
                            continue

                        # Skip common non-club domains
                        if any(skip in domain for skip in [
                            "facebook.com", "instagram.com", "twitter.com", "youtube.com",
                            "google.com", "microsoft.com", "apple.com", "linkedin.com",
                            "wikipedia.org", "suomi.fi",
                        ]):
                            continue

                        if domain in seen_domains:
                            continue
                        seen_domains.add(domain)

                        link_text = link.get_text(strip=True)

                        candidates.append(URLCandidate(
                            url=href,
                            name=link_text[:100] if link_text else domain,
                            category_hint=category,
                            seed_source=SeedSource.FEDERATION,
                            seed_detail=fed_name,
                        ))

                except Exception as e:
                    logger.warning("federation_crawl_error", federation=fed_name, error=str(e))

        logger.info("federation_seed_complete", candidates=len(candidates))
        return candidates


class SearchSeed:
    """
    Discover event source URLs via web search queries.

    Country-aware: loads cities and search terms from country config.
    Falls back to Finnish defaults if no country config is available.
    """

    # Finnish defaults (backward compatibility)
    _FINNISH_CITIES = [
        "Helsinki", "Espoo", "Tampere", "Vantaa", "Oulu", "Turku",
        "Jyväskylä", "Kuopio", "Lahti", "Kouvola", "Pori", "Joensuu",
        "Lappeenranta", "Hämeenlinna", "Vaasa", "Seinäjoki", "Rovaniemi",
        "Mikkeli", "Kotka", "Salo", "Porvoo", "Kokkola", "Kajaani",
        "Hyvinkää", "Lohja", "Järvenpää", "Rauma", "Kirkkonummi",
        "Kerava", "Savonlinna",
    ]

    _FINNISH_TEMPLATES = [
        "{city} harrastukset tapahtumat",
        "{city} urheiluseura tapahtumat",
        "{city} tanssikoulu kalenteri",
        "{city} kamppailulajit leirit",
        "{city} musiikkikoulu tapahtumat",
        "{city} käsityökurssit",
        "{city} liikuntatarjonta",
    ]

    def __init__(self, country_id: str = "finland"):
        self.country_id = country_id

    def _get_cities(self) -> list[str]:
        """Get city list from country config or fall back to Finnish defaults."""
        try:
            from events.country import load_country
            config = load_country(self.country_id)
            municipalities = config.discovery.municipalities
            if municipalities:
                return [m.replace("-", " ").title() for m in municipalities]
        except (FileNotFoundError, ImportError):
            pass
        return self._FINNISH_CITIES

    def _get_templates(self) -> list[str]:
        """Generate query templates from country config hobby_search_terms."""
        try:
            from events.country import load_country
            config = load_country(self.country_id)
            terms = config.discovery.hobby_search_terms
            if terms:
                # Generate "{city} {term}" for each hobby category
                templates = []
                for category_terms in terms.values():
                    for term in category_terms:
                        templates.append("{city} " + term)
                return templates
        except (FileNotFoundError, ImportError):
            pass
        return self._FINNISH_TEMPLATES

    def generate_queries(self, cities: list[str] | None = None) -> list[str]:
        """Generate search queries for discovering event sources."""
        cities = cities or self._get_cities()
        templates = self._get_templates()
        queries = []
        for city in cities:
            for template in templates:
                queries.append(template.format(city=city))
        return queries

    async def collect_from_results(
        self,
        search_results: list[dict],
    ) -> list[URLCandidate]:
        """
        Convert search API results into URL candidates.

        Expected format per result: {"url": "...", "title": "...", "snippet": "..."}
        """
        candidates = []
        seen_domains: set[str] = set()

        for result in search_results:
            url = result.get("url", "")
            if not url:
                continue

            domain = urlparse(url).netloc.lower()
            if domain in seen_domains:
                continue
            seen_domains.add(domain)

            # Skip aggregator sites, social media, etc.
            if any(skip in domain for skip in [
                "facebook.com", "instagram.com", "youtube.com", "twitter.com",
                "linkedin.com", "google.com", "wikipedia.org",
            ]):
                continue

            candidates.append(URLCandidate(
                url=url,
                name=result.get("title", domain),
                seed_source=SeedSource.SEARCH,
                seed_detail=result.get("query", ""),
            ))

        logger.info("search_seed_complete", candidates=len(candidates))
        return candidates


# ---------------------------------------------------------------------------
# Country-aware seed registry
# ---------------------------------------------------------------------------

# Map country IDs to their available seed collectors.
# Each entry is (SeedClass, needs_country_id). The orchestrator calls
# get_seeds_for_country() instead of hardcoding if/elif branches.
COUNTRY_SEEDS: dict[str, list[tuple[type, bool]]] = {
    "finland": [
        (LipasSeed, False),
        (FederationSeed, False),
        (SearchSeed, True),
    ],
    "estonia": [
        (SearchSeed, True),
    ],
    # Add new countries here — no orchestrator changes needed
}

# Late-registered seeds (avoids circular imports for seeds defined in other modules)
_LATE_SEEDS: dict[str, list[tuple[str, str, bool]]] = {
    # country_id -> [(module_path, class_name, needs_country_id), ...]
    "estonia": [("events.discovery.opendata_seed", "OpenDataSeed", False)],
}


def get_seeds_for_country(country_id: str = "finland") -> list:
    """Get instantiated seed collectors for a country.

    Combines country-specific seeds from COUNTRY_SEEDS with
    BusinessRegisterSeed (always available).
    """
    from events.discovery.business_seed import BusinessRegisterSeed

    seeds = []

    # Country-specific seeds
    for cls, needs_country in COUNTRY_SEEDS.get(country_id, []):
        seeds.append(cls(country_id=country_id) if needs_country else cls())

    # Late-registered seeds (loaded by module path to avoid circular imports)
    for module_path, class_name, needs_country in _LATE_SEEDS.get(country_id, []):
        import importlib
        mod = importlib.import_module(module_path)
        cls = getattr(mod, class_name)
        seeds.append(cls(country_id=country_id) if needs_country else cls())

    # BusinessRegisterSeed is always available (handles per-country logic internally)
    seeds.append(BusinessRegisterSeed())

    return seeds

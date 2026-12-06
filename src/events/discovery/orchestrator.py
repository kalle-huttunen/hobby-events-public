"""Discovery orchestrator — runs the full seed → classify → onboard pipeline."""

from __future__ import annotations

import json
import time
from datetime import datetime
from pathlib import Path

import structlog

from events import config

from .business_seed import WebSearchSeed
from .classifier import FATAL_API_ERRORS, ApiUnavailable, EventPageClassifier
from .models import (
    CandidateStatus,
    DiscoveryStats,
    OnboardingResult,
    SeedSource,
    URLCandidate,
)
from .onboarder import SourceOnboarder
from .seeds import get_seeds_for_country

logger = structlog.get_logger()


class DiscoveryOrchestrator:
    """
    Full discovery pipeline: seed → classify → onboard.

    Maintains a persistent candidate pool (JSON file) to track
    which URLs have been processed and their current status.
    """

    def __init__(
        self,
        config_dir: str | Path = "config/sources",
        state_file: str | Path | None = None,
        classifier_model: str | None = None,
        country_id: str = "finland",
    ):
        self.config_dir = Path(config_dir)
        self.country_id = country_id
        # Country-specific state file next to config_dir parent when using sources dir
        if state_file is None:
            state_dir = self.config_dir.parent if self.config_dir.name == "sources" else Path("config")
            self.state_file = state_dir / f"discovery_state_{country_id}.json"
        else:
            self.state_file = Path(state_file)
        # Resolved now: SourceOnboarder treats a missing extractor_model as "no LLM validation".
        model = classifier_model or config.classifier_model()
        self.classifier = EventPageClassifier(model=model, country_id=country_id)
        self.onboarder = SourceOnboarder(
            config_dir=config_dir, extractor_model=model, country_id=country_id,
        )
        self._candidates: dict[str, URLCandidate] = {}
        self._load_state()

    # ------------------------------------------------------------------
    # State persistence
    # ------------------------------------------------------------------

    def _load_state(self):
        """Load previous discovery state from disk."""
        if self.state_file.exists():
            try:
                data = json.loads(self.state_file.read_text())
                for item in data.get("candidates", []):
                    candidate = URLCandidate(**item)
                    self._candidates[candidate.url] = candidate
                logger.info("discovery_state_loaded", candidates=len(self._candidates))
            except Exception as e:
                logger.warning("discovery_state_error", error=str(e))

    def _save_state(self):
        """Persist discovery state to disk."""
        self.state_file.parent.mkdir(parents=True, exist_ok=True)
        data = {
            "updated_at": datetime.now().isoformat(),
            "total_candidates": len(self._candidates),
            "candidates": [c.model_dump(mode="json") for c in self._candidates.values()],
        }
        self.state_file.write_text(json.dumps(data, indent=2, default=str, ensure_ascii=False))
        logger.debug("discovery_state_saved", candidates=len(self._candidates))

    # ------------------------------------------------------------------
    # Seed collection
    # ------------------------------------------------------------------

    async def collect_seeds(
        self,
        use_lipas: bool = True,
        use_federations: bool = True,
        use_search: bool = False,
        cities: list[str] | None = None,
    ) -> int:
        """Collect seed URLs from all configured sources. Returns count of new candidates."""
        import os

        from events.country import load_country

        new_count = 0
        country = load_country(self.country_id)

        # Run registered seeds for this country, honoring --no-lipas / --no-federations
        for seed in get_seeds_for_country(self.country_id):
            seed_name = type(seed).__name__.lower()
            if not use_lipas and "lipas" in seed_name:
                continue
            if not use_federations and "federation" in seed_name:
                continue
            try:
                # Seeds have varying signatures — pass what they accept
                if hasattr(seed, 'collect'):
                    import inspect
                    sig = inspect.signature(seed.collect)
                    kwargs = {}
                    if 'cities' in sig.parameters:
                        kwargs['cities'] = cities
                    if 'country_id' in sig.parameters:
                        kwargs['country_id'] = self.country_id
                    candidates = await seed.collect(**kwargs)
                    for c in candidates:
                        if c.url not in self._candidates:
                            self._candidates[c.url] = c
                            new_count += 1
            except Exception as e:
                logger.warning("seed_error", seed=type(seed).__name__, error=str(e))

        # Curated URLs from country config (always included)
        for url in (country.discovery.curated_urls or []):
            if url not in self._candidates:
                self._candidates[url] = URLCandidate(
                    url=url,
                    name=url,
                    seed_source=SeedSource.MANUAL,
                    seed_detail="curated",
                )
                new_count += 1

        # Municipality scanner seed (country-aware, free)
        if country.discovery.municipalities and country.discovery.municipality_domains:
            from events.expansion.municipality_scanner import MunicipalityScanner
            scanner = MunicipalityScanner(country_id=self.country_id)
            report = await scanner.scan_all()
            for result in report.results:
                for url in result.urls_found:
                    if url not in self._candidates:
                        self._candidates[url] = URLCandidate(
                            url=url,
                            name=f"{result.municipality} municipality",
                            city=result.municipality,
                            seed_source=SeedSource.MANUAL,
                            seed_detail=f"municipality:{result.municipality}",
                        )
                        new_count += 1

        # Web search seed (country-aware)
        if use_search:
            key_env = country.discovery.search_api_key_env or "BRAVE_API_KEY"
            search_api_url = country.discovery.search_api_url or "https://api.search.brave.com/res/v1/web/search"
            api_key = os.environ.get(key_env, "")
            if not api_key:
                logger.warning("search_skip_no_api_key", hint=f"Set {key_env} env var for web search seeds")
            else:
                search = WebSearchSeed()
                # Use country config municipalities as default cities
                search_cities = cities or [
                    m.replace("-", " ").title()
                    for m in country.discovery.municipalities[:20]
                ] or None
                # Derive event/hobby words from country config
                hobby_terms = country.discovery.hobby_search_terms
                event_words = None
                hobby_words = None
                if hobby_terms:
                    # Flatten first 2 terms from each category
                    hobby_words = [t for terms in hobby_terms.values() for t in terms[:2]]
                    event_words = country.discovery.event_paths[:3]
                    # Clean path prefixes
                    event_words = [p.strip("/") for p in event_words if p.strip("/")]

                queries = search.generate_queries(
                    search_cities,
                    event_words=event_words,
                    hobby_words=hobby_words,
                )
                candidates = await search.search_with_api(
                    queries=queries,
                    search_api_url=search_api_url,
                    api_key=api_key,
                )
                for c in candidates:
                    if c.url not in self._candidates:
                        self._candidates[c.url] = c
                        new_count += 1

        self._save_state()
        logger.info("seeds_collected", new=new_count, total=len(self._candidates), country=self.country_id)
        return new_count

    def add_urls(self, urls: list[str], source: str = "manual") -> int:
        """Manually add URLs to the candidate pool."""
        from .models import SeedSource
        new_count = 0
        for url in urls:
            url = url.strip()
            if url and url not in self._candidates:
                self._candidates[url] = URLCandidate(
                    url=url,
                    seed_source=SeedSource.MANUAL,
                    seed_detail=source,
                )
                new_count += 1
        self._save_state()
        return new_count

    # ------------------------------------------------------------------
    # Classification
    # ------------------------------------------------------------------

    async def classify_new(
        self,
        limit: int | None = None,
        concurrency: int = 5,
    ) -> tuple[int, int]:
        """
        Classify all NEW candidates.

        An attempt that ends without a result (page not fetched, call failed,
        answer unreadable) counts against the site; after
        EVENTS_CLASSIFY_MAX_ATTEMPTS of them the site is set `classify_failed`
        and is not tried again until `reset_classify_failed`. When the run stops
        calling Claude (see EventPageClassifier.api_stopped), the sites not yet
        tried keep their state and their count.

        Returns (has_events_count, no_events_count).
        """
        self.classify_failures = 0
        self.classify_stopped: str | None = None
        self.classifier.start_run()
        new_candidates = [
            c for c in self._candidates.values()
            if c.status == CandidateStatus.NEW
        ]

        if limit:
            new_candidates = new_candidates[:limit]

        if not new_candidates:
            logger.info("no_new_candidates")
            return 0, 0

        logger.info("classifying", count=len(new_candidates))
        results = await self.classifier.classify_batch(new_candidates, concurrency=concurrency)

        has_events = 0
        no_events = 0
        max_attempts = config.classify_max_attempts()

        for candidate, classification in results:
            if isinstance(classification, (ApiUnavailable, *FATAL_API_ERRORS)):
                # Not tried (the run had stopped calling Claude), or refused for
                # the key or account: nothing about the site, no attempt counted.
                continue
            if isinstance(classification, Exception):
                self._count_failed_attempt(candidate, classification, max_attempts)
                continue
            candidate.classify_error = ""
            if classification.has_events:
                candidate.status = CandidateStatus.HAS_EVENTS
                has_events += 1
            else:
                candidate.status = CandidateStatus.NO_EVENTS
                no_events += 1
            # Store classification data in seed_detail for later use
            candidate.seed_detail = json.dumps(classification.model_dump(), default=str)

        self.classify_stopped = self.classifier.api_stopped
        self._save_state()
        logger.info(
            "classification_complete", has_events=has_events, no_events=no_events,
            failed=self.classify_failures, stopped=self.classify_stopped,
        )
        return has_events, no_events

    def _count_failed_attempt(
        self, candidate: URLCandidate, error: Exception, max_attempts: int,
    ) -> None:
        self.classify_failures += 1
        candidate.classify_attempts += 1
        candidate.classify_error = f"{type(error).__name__}: {str(error)[:200]}"
        if candidate.classify_attempts >= max_attempts:
            candidate.status = CandidateStatus.CLASSIFY_FAILED
            logger.warning(
                "classify_failed", url=candidate.url,
                attempts=candidate.classify_attempts, error=candidate.classify_error,
            )

    def reset_classify_failed(self) -> int:
        """Put every `classify_failed` candidate back to `new` with no attempts."""
        count = 0
        for candidate in self._candidates.values():
            if candidate.status == CandidateStatus.CLASSIFY_FAILED:
                candidate.status = CandidateStatus.NEW
                candidate.classify_attempts = 0
                candidate.classify_error = ""
                count += 1
        self._save_state()
        return count

    # ------------------------------------------------------------------
    # Onboarding
    # ------------------------------------------------------------------

    async def onboard_classified(
        self,
        limit: int | None = None,
    ) -> list[OnboardingResult]:
        """
        Onboard all HAS_EVENTS candidates — generate configs and test.

        Returns list of onboarding results.
        """
        from .models import ClassificationResult

        event_candidates = [
            c for c in self._candidates.values()
            if c.status == CandidateStatus.HAS_EVENTS
        ]

        # Prioritize: iCal sources first (free), then high-confidence HTTP
        def _priority(c: URLCandidate) -> tuple:
            try:
                cls = json.loads(c.seed_detail)
                ical_url = cls.get("ical_url") or ""
                is_ical = bool(cls.get("has_ical", False)) and bool(ical_url)
                confidence = cls.get("confidence", 0)
                return (0 if is_ical else 1, -confidence)
            except Exception:
                return (2, 0)

        event_candidates.sort(key=_priority)

        if limit:
            event_candidates = event_candidates[:limit]

        if not event_candidates:
            logger.info("no_candidates_to_onboard")
            return []

        results: list[OnboardingResult] = []

        for candidate in event_candidates:
            # Recover classification from stored data
            try:
                class_data = json.loads(candidate.seed_detail)
                classification = ClassificationResult(**class_data)
            except Exception:
                classification = ClassificationResult(
                    has_events=True,
                    event_url=candidate.url,
                    fetch_method="http",
                    extract_method="llm",
                )

            result = await self.onboarder.onboard(candidate, classification)
            results.append(result)

            # Update candidate status
            candidate.status = result.status

        self._save_state()

        # Summary
        auto = sum(1 for r in results if r.status == CandidateStatus.AUTO_ENABLED)
        tuning = sum(1 for r in results if r.status == CandidateStatus.NEEDS_TUNING)
        skipped = sum(1 for r in results if r.status == CandidateStatus.SKIPPED)
        logger.info(
            "onboarding_complete",
            auto_enabled=auto,
            needs_tuning=tuning,
            skipped=skipped,
        )

        return results

    # ------------------------------------------------------------------
    # Full pipeline
    # ------------------------------------------------------------------

    async def run_full_discovery(
        self,
        use_lipas: bool = True,
        use_federations: bool = True,
        use_search: bool = False,
        cities: list[str] | None = None,
        classify_limit: int | None = None,
        onboard_limit: int | None = None,
        concurrency: int = 5,
    ) -> DiscoveryStats:
        """Run the complete discovery pipeline: seed → classify → onboard."""
        start = time.monotonic()
        stats = DiscoveryStats()

        # Step 1: Collect seeds
        stats.seeds_collected = await self.collect_seeds(
            use_lipas=use_lipas,
            use_federations=use_federations,
            use_search=use_search,
            cities=cities,
        )

        # Step 2: Classify
        has_events, no_events = await self.classify_new(
            limit=classify_limit,
            concurrency=concurrency,
        )
        stats.candidates_classified = has_events + no_events
        stats.has_events = has_events
        stats.no_events = no_events

        # Step 3: Onboard
        results = await self.onboard_classified(limit=onboard_limit)
        stats.auto_enabled = sum(1 for r in results if r.status == CandidateStatus.AUTO_ENABLED)
        stats.needs_tuning = sum(1 for r in results if r.status == CandidateStatus.NEEDS_TUNING)
        stats.skipped = sum(1 for r in results if r.status == CandidateStatus.SKIPPED)

        stats.duration_seconds = time.monotonic() - start

        logger.info(
            "discovery_complete",
            **stats.model_dump(),
        )

        return stats

    # ------------------------------------------------------------------
    # Reporting
    # ------------------------------------------------------------------

    def get_status_counts(self) -> dict[str, int]:
        """Get counts of candidates by status."""
        counts: dict[str, int] = {}
        for candidate in self._candidates.values():
            status = candidate.status.value
            counts[status] = counts.get(status, 0) + 1
        return counts

    def get_candidates_by_status(self, status: CandidateStatus) -> list[URLCandidate]:
        """Get all candidates with a specific status."""
        return [c for c in self._candidates.values() if c.status == status]

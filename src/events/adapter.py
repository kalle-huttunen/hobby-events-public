"""Adapter registry — load configs and run the full fetch → extract → normalize → dedup pipeline."""

from __future__ import annotations

import asyncio
import hashlib
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import structlog
import yaml

from events.config import concurrency as configured_concurrency
from events.db import EventDatabase
from events.extractors.css_template import CssTemplateExtractor
from events.extractors.html_clean import clean_html
from events.extractors.ical import IcalExtractor
from events.extractors.json_map import JsonMapExtractor
from events.extractors.jsonld import JsonLdExtractor
from events.extractors.llm import LlmExtractor
from events.extractors.quality import QualityGate
from events.extractors.smart import SmartExtractor
from events.fetchers.api import ApiFetcher
from events.fetchers.http import HttpFetcher
from events.fetchers.ical import IcalFetcher
from events.fetchers.playwright import PlaywrightFetcher
from events.models import (
    ExtractMethod,
    FetchMethod,
    NormalizedEvent,
    PipelineResult,
    RawEvent,
    SourceConfig,
)
from events.pipeline.dedup import Deduplicator, Embedder
from events.pipeline.geocode import Geocoder
from events.pipeline.normalize import normalize_event

logger = structlog.get_logger()

# Methods whose page hash is stored before extraction (change detection).
_HASHED_METHODS = (ExtractMethod.LLM, ExtractMethod.SMART)


@dataclass
class _Outcome:
    """What the fetch-and-extract step hands to processing."""
    result: PipelineResult
    raw_events: list[RawEvent] | None = None  # None: the run ended early
    unchanged: bool = False
    pending_hash: str | None = None  # changed page hash to persist after store succeeds


class AdapterRegistry:
    """
    Central registry of all event sources.

    Loads YAML configs from a directory, provides methods to run
    individual or all sources through the pipeline.
    """

    def __init__(
        self,
        config_dir: str | Path = "config/sources",
        db: EventDatabase | None = None,
        country_codes: list[str] | None = None,
        geocode_suffix: str = "Finland",
    ):
        self.config_dir = Path(config_dir)
        self.sources: dict[str, SourceConfig] = {}
        self._db = db
        self._caches_loaded = False

        # Shared pipeline components
        self._fetchers = {
            FetchMethod.HTTP: HttpFetcher(),
            FetchMethod.PLAYWRIGHT: PlaywrightFetcher(),
            FetchMethod.API: ApiFetcher(),
            FetchMethod.ICAL: IcalFetcher(),
        }
        self._extractors = {
            ExtractMethod.LLM: LlmExtractor(),
            ExtractMethod.ICAL: IcalExtractor(),
            ExtractMethod.JSON_MAP: JsonMapExtractor(),
            ExtractMethod.JSONLD: JsonLdExtractor(),
            ExtractMethod.CSS_TEMPLATE: CssTemplateExtractor(),
        }
        # SmartExtractor wraps the others — add it after they're registered
        self._extractors[ExtractMethod.SMART] = SmartExtractor(
            extractors=self._extractors,
            quality_gate=QualityGate(),
        )
        self._embedder = Embedder() if db else None
        self._dedup = Deduplicator(db=db, embedder=self._embedder)
        self._geocoder = Geocoder(
            db=db,
            country_codes=country_codes or ["fi"],
            geocode_suffix=geocode_suffix,
        )

    def load_configs(self) -> int:
        """Load all YAML configs from the config directory."""
        if not self.config_dir.exists():
            logger.warning("config_dir_missing", path=str(self.config_dir))
            return 0

        count = 0
        for path in sorted(self.config_dir.glob("*.yaml")):
            try:
                with open(path) as f:
                    data = yaml.safe_load(f)
                config = SourceConfig(**data)
                self.sources[config.id] = config
                count += 1
                logger.debug("config_loaded", source=config.id, name=config.name)
            except Exception as e:
                logger.error("config_error", path=str(path), error=str(e))

        logger.info("configs_loaded", count=count)
        return count

    def add_source(self, config: SourceConfig):
        """Add a source config programmatically."""
        self.sources[config.id] = config

    async def _ensure_caches_loaded(self):
        """Load geocode cache and dedup keys from DB once per registry."""
        if self._caches_loaded:
            return
        await self._geocoder.load_cache()
        if self._db:
            keys = await self._db.get_dedup_keys()
            self._dedup.load_existing_keys(keys, await self._db.get_timed_dedup_keys())
            if hasattr(self._db, "get_upcoming_events"):
                from events.country import country_timezone

                source_tzs: dict = {}
                for sid, cfg in self.sources.items():
                    try:
                        source_tzs[sid] = country_timezone(cfg.location.country)
                    except Exception:
                        pass
                try:
                    upcoming = await self._db.get_upcoming_events(source_timezones=source_tzs)
                except TypeError:
                    upcoming = await self._db.get_upcoming_events()
                self._dedup.load_existing_events(upcoming)
            logger.info("dedup_keys_preloaded", count=len(keys))
        self._caches_loaded = True

    async def close(self) -> None:
        """Close shared async resources (geocoder and LLM client)."""
        await self._geocoder.close()
        llm = self._extractors.get(ExtractMethod.LLM)
        if llm is not None and hasattr(llm, "close"):
            await llm.close()

    def _early_result(self, source_id: str) -> PipelineResult | None:
        """The answer for an unknown or disabled id; None for a source that runs."""
        config = self.sources.get(source_id)
        if not config:
            error = f"Unknown source: {source_id}"
        elif not config.enabled:
            error = "Source is disabled"
        else:
            return None
        return PipelineResult(
            source_id=source_id,
            fetched_at=datetime.now(UTC),
            error_count=1,
            errors=[error],
        )

    async def run_source(self, source_id: str) -> PipelineResult:
        """Run the full pipeline for a single source."""
        early = self._early_result(source_id)
        if early:
            return early
        config = self.sources[source_id]

        await self._ensure_caches_loaded()
        try:
            outcome = await self._fetch_and_extract(config)
            return await self._process(config, outcome)
        finally:
            await self._geocoder.flush_cache()

    async def _forget_page_hash(self, config: SourceConfig) -> None:
        """The page moved but its events were not stored: forget the hash so the
        next run extracts it again (last_changed stays as written). Never raises."""
        try:
            await self._db.clear_page_hash(config.id)
        except Exception as clear_error:
            logger.error("page_hash_clear_error", source=config.id, error=str(clear_error))

    @staticmethod
    def _hash_page(html: str, config: SourceConfig) -> str:
        """Compute change-detection hash of cleaned page content (including JSON-LD for SMART)."""
        cleaned = clean_html(html, css_selector=config.extract.css_selector)
        if config.extract.method == ExtractMethod.SMART and "application/ld+json" in html.lower():
            import re

            from bs4 import BeautifulSoup

            soup = BeautifulSoup(html, "lxml")
            ld_blocks = [
                s.get_text(strip=True)
                for s in soup.find_all("script", attrs={"type": re.compile(r"application/ld\+json", re.I)})
            ]
            if ld_blocks:
                cleaned = cleaned + "\n" + "\n".join(ld_blocks)
        return hashlib.md5(cleaned.encode(), usedforsecurity=False).hexdigest()

    async def _fetch_and_extract(self, config: SourceConfig) -> _Outcome:
        """Fetch, page-hash check and extraction. Never raises."""
        start_time = time.monotonic()
        result = PipelineResult(source_id=config.id, fetched_at=datetime.now(UTC))
        outcome = _Outcome(result=result)

        try:
            # Step 1: Fetch
            fetcher = self._fetchers[config.fetch.method]
            fetch_result = await fetcher.fetch(config)

            if not fetch_result.ok:
                result.errors.append(f"Fetch failed: {fetch_result.error}")
                result.error_count = 1
            else:
                # Step 1b: Change detection — skip expensive extraction if page hasn't changed.
                # Persist changed hash only after extraction and storage succeed so failures
                # never corrupt last_changed.
                if self._db and config.extract.method in _HASHED_METHODS:
                    content_hash = self._hash_page(fetch_result.content, config)
                    stored_hash = await self._db.get_page_hash(config.id)

                    if stored_hash == content_hash:
                        logger.info("page_unchanged", source=config.id)
                        await self._db.update_page_hash(config.id, content_hash, changed=False)
                        outcome.unchanged = True
                    else:
                        outcome.pending_hash = content_hash

                if not outcome.unchanged:
                    # Step 2: Extract
                    extractor = self._extractors[config.extract.method]
                    outcome.raw_events = await extractor.extract(fetch_result, config)
                    result.raw_count = len(outcome.raw_events)

        except Exception as e:
            logger.error("pipeline_error", source=config.id, error=str(e))
            result.errors.append(str(e))
            result.error_count += 1
            outcome.raw_events = None
            outcome.pending_hash = None

        result.duration_seconds = time.monotonic() - start_time
        return outcome

    async def _process(self, config: SourceConfig, outcome: _Outcome) -> PipelineResult:
        """Normalize, dedup, geocode, store and embed; then record the run."""
        start_time = time.monotonic()
        result = outcome.result

        if outcome.raw_events is not None:
            new_events: list[NormalizedEvent] = []
            try:
                # Step 3: Normalize
                normalized: list[NormalizedEvent] = []
                for raw in outcome.raw_events:
                    event = normalize_event(raw, config)
                    if event:
                        normalized.append(event)
                    else:
                        result.skipped_count += 1
                result.normalized_count = len(normalized)

                # Step 4: Deduplicate (before geocoding so duplicates never hit Nominatim)
                for event in normalized:
                    dedup_result = await self._dedup.check(event)
                    if dedup_result.is_duplicate:
                        result.duplicate_count += 1
                        logger.debug(
                            "duplicate",
                            source=config.id,
                            title=event.title,
                            stage=dedup_result.stage,
                        )
                    else:
                        new_events.append(event)
                        self._dedup.register(event)

                # Step 5: Geocode only non-duplicate events
                for i, event in enumerate(new_events):
                    new_events[i] = await self._geocoder.geocode_event(event, config)

                # Step 6: Store
                if self._db and new_events:
                    inserted, updated = await self._db.upsert_batch(new_events)
                    logger.info(
                        "db_stored",
                        source=config.id,
                        inserted=inserted,
                        updated=updated,
                    )

                    # Step 6b: Generate and store embeddings for new events
                    if self._embedder:
                        pairs: list[tuple[str, list[float]]] = []
                        for event in new_events:
                            try:
                                text = f"{event.title} {event.description or ''}"
                                emb = await self._embedder.embed(text)
                                if emb and any(emb):
                                    pairs.append((event.dedup_key, emb))
                            except Exception as e:
                                logger.debug("embedding_compute_error", title=event.title, error=str(e))
                        if pairs:
                            if hasattr(self._db, "update_embeddings_batch"):
                                await self._db.update_embeddings_batch(pairs)
                            else:
                                for key, emb in pairs:
                                    try:
                                        await self._db.update_embedding(key, emb)
                                    except Exception as e:
                                        logger.debug("embedding_store_error", dedup_key=key, error=str(e))

                result.new_count = len(new_events)

                if self._db and outcome.pending_hash is not None:
                    try:
                        await self._db.update_page_hash(config.id, outcome.pending_hash, changed=True)
                    except Exception as hash_err:
                        logger.error("page_hash_update_error", source=config.id, error=str(hash_err))

                logger.info(
                    "pipeline_complete",
                    source=config.id,
                    raw=result.raw_count,
                    normalized=result.normalized_count,
                    new=result.new_count,
                    dups=result.duplicate_count,
                    skipped=result.skipped_count,
                )

            except Exception as e:
                logger.error("pipeline_error", source=config.id, error=str(e))
                result.errors.append(str(e))
                result.error_count += 1
                result.new_count = 0
                # Nothing of this source was stored (upsert_batch is one
                # transaction), so a later source of the run must be able to
                # store these events.
                for event in new_events:
                    self._dedup.unregister(event)

        result.duration_seconds += time.monotonic() - start_time

        # Record run metrics: every run of an enabled source, failed and unchanged ones too
        if self._db:
            try:
                await self._db.record_run(
                    source_id=result.source_id,
                    duration_secs=result.duration_seconds,
                    raw_count=result.raw_count,
                    normalized_count=result.normalized_count,
                    new_count=result.new_count,
                    duplicate_count=result.duplicate_count,
                    error_count=result.error_count,
                    errors=result.errors,
                    success=result.error_count == 0 and not result.errors,
                )
            except Exception as e:
                logger.error("record_run_error", source=config.id, error=str(e))
                result.errors.append(f"record_run failed: {e}")

        return result

    async def run_many(
        self, source_ids: list[str], concurrency: int | None = None,
    ) -> list[PipelineResult]:
        """Run sources in batches: fetch and extract a batch at once, then process
        it one source at a time in list order, so dedup gives the serial result."""
        limit = max(1, concurrency or configured_concurrency())
        await self._ensure_caches_loaded()

        results: list[PipelineResult] = []
        try:
            for start in range(0, len(source_ids), limit):
                batch = source_ids[start:start + limit]
                runnable = [sid for sid in batch if self._early_result(sid) is None]
                outcomes = await asyncio.gather(
                    *(self._fetch_and_extract(self.sources[sid]) for sid in runnable)
                )
                by_id = dict(zip(runnable, outcomes))
                for sid in batch:
                    if sid in by_id:
                        results.append(await self._process(self.sources[sid], by_id[sid]))
                    else:
                        results.append(self._early_result(sid))
        finally:
            # Flush geocode cache once at end of batch (not per-source)
            await self._geocoder.flush_cache()

        return results

    async def run_all(
        self, tags: list[str] | None = None, concurrency: int | None = None,
    ) -> list[PipelineResult]:
        """Run the pipeline for all enabled sources, optionally filtered by tags."""
        ids = [
            source_id
            for source_id, config in self.sources.items()
            if config.enabled and (not tags or any(t in config.tags for t in tags))
        ]
        return await self.run_many(ids, concurrency=concurrency)

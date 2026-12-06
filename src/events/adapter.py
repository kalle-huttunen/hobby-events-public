"""Adapter registry — load configs and run the full fetch → extract → normalize → dedup pipeline."""

from __future__ import annotations

import asyncio
import hashlib
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

import yaml
import structlog

from events.config import concurrency as configured_concurrency
from events.extractors.html_clean import clean_html
from events.models import (
    SourceConfig,
    FetchMethod,
    ExtractMethod,
    PipelineResult,
    NormalizedEvent,
    RawEvent,
)
from events.fetchers.http import HttpFetcher
from events.fetchers.playwright import PlaywrightFetcher
from events.fetchers.api import ApiFetcher
from events.fetchers.ical import IcalFetcher
from events.extractors.llm import LlmExtractor
from events.extractors.ical import IcalExtractor
from events.extractors.json_map import JsonMapExtractor
from events.extractors.jsonld import JsonLdExtractor
from events.extractors.css_template import CssTemplateExtractor
from events.extractors.smart import SmartExtractor
from events.extractors.quality import QualityGate
from events.pipeline.normalize import normalize_event
from events.pipeline.dedup import Deduplicator, Embedder
from events.pipeline.geocode import Geocoder
from events.db import EventDatabase

logger = structlog.get_logger()

# Methods whose page hash is stored before extraction (change detection).
_HASHED_METHODS = (ExtractMethod.LLM, ExtractMethod.SMART)


@dataclass
class _Outcome:
    """What the fetch-and-extract step hands to processing."""
    result: PipelineResult
    raw_events: list[RawEvent] | None = None  # None: the run ended early
    unchanged: bool = False
    hash_written: bool = False  # a changed page hash was stored in this run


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
            logger.info("dedup_keys_preloaded", count=len(keys))
        self._caches_loaded = True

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
            fetched_at=datetime.now(timezone.utc),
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

    async def _fetch_and_extract(self, config: SourceConfig) -> _Outcome:
        """Fetch, page-hash check and extraction. Never raises."""
        start_time = time.monotonic()
        result = PipelineResult(source_id=config.id, fetched_at=datetime.now(timezone.utc))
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
                # Hash the cleaned + date-scoped content (not raw HTML) so that
                # nav/footer/ad changes don't trigger unnecessary re-extraction.
                if self._db and config.extract.method in _HASHED_METHODS:
                    cleaned_for_hash = clean_html(
                        fetch_result.content,
                        css_selector=config.extract.css_selector,
                    )
                    content_hash = hashlib.md5(cleaned_for_hash.encode()).hexdigest()
                    stored_hash = await self._db.get_page_hash(config.id)

                    if stored_hash == content_hash:
                        logger.info("page_unchanged", source=config.id)
                        await self._db.update_page_hash(config.id, content_hash, changed=False)
                        outcome.unchanged = True
                    else:
                        await self._db.update_page_hash(config.id, content_hash, changed=True)
                        outcome.hash_written = True

                if not outcome.unchanged:
                    # Step 2: Extract
                    extractor = self._extractors[config.extract.method]
                    outcome.raw_events = await extractor.extract(fetch_result, config)
                    result.raw_count = len(outcome.raw_events)

        except Exception as e:
            logger.error("pipeline_error", source=config.id, error=str(e))
            result.errors.append(str(e))
            outcome.raw_events = None
            if outcome.hash_written:
                await self._forget_page_hash(config)

        result.duration_seconds = time.monotonic() - start_time
        return outcome

    async def _process(self, config: SourceConfig, outcome: _Outcome) -> PipelineResult:
        """Normalize, geocode, dedup, store and embed; then record the run."""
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
                        result.error_count += 1
                result.normalized_count = len(normalized)

                # Step 4: Geocode
                for i, event in enumerate(normalized):
                    normalized[i] = await self._geocoder.geocode_event(event, config)

                # Step 5: Deduplicate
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

                result.new_count = len(new_events)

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
                        for event in new_events:
                            try:
                                text = f"{event.title} {event.description or ''}"
                                emb = await self._embedder.embed(text)
                                await self._db.update_embedding(event.dedup_key, emb)
                            except Exception as e:
                                logger.debug("embedding_store_error", title=event.title, error=str(e))

                logger.info(
                    "pipeline_complete",
                    source=config.id,
                    raw=result.raw_count,
                    normalized=result.normalized_count,
                    new=result.new_count,
                    dups=result.duplicate_count,
                )

            except Exception as e:
                logger.error("pipeline_error", source=config.id, error=str(e))
                result.errors.append(str(e))
                # Nothing of this source was stored (upsert_batch is one
                # transaction), so a later source of the run must be able to
                # store these events.
                for event in new_events:
                    self._dedup.unregister(event)
                if outcome.hash_written:
                    # Extracted but not stored: the next run must not skip the page.
                    await self._forget_page_hash(config)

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

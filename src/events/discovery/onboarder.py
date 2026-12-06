"""Source onboarder — generate configs, test them, auto-enable good ones."""

from __future__ import annotations

import time
from pathlib import Path
from urllib.parse import urlparse

import structlog
import yaml

from events.adapter import AdapterRegistry
from events.models import ExtractMethod, FetchMethod, SourceConfig

from .models import (
    CandidateStatus,
    ClassificationResult,
    OnboardingResult,
    URLCandidate,
)
from .prober import SiteProber

logger = structlog.get_logger()

MIN_EVENTS_AUTO_ENABLE = 1


class SourceOnboarder:
    """
    Auto-generate source configs and test them.

    Uses the SiteProber to find the best extraction method for each site,
    then validates by fetching events. Prioritizes free methods (API, iCal)
    over LLM extraction.
    """

    def __init__(
        self,
        config_dir: str | Path = "config/sources",
        extractor_model: str | None = None,
        fetch_timeout: float = 10.0,
        country_id: str | None = None,
    ):
        self.config_dir = Path(config_dir)
        self.config_dir.mkdir(parents=True, exist_ok=True)
        self.extractor_model = extractor_model
        self.country_id = country_id
        from .prober import get_event_paths
        event_paths = get_event_paths(country_id)
        self.prober = SiteProber(timeout=fetch_timeout, event_paths=event_paths)

    async def onboard(
        self,
        candidate: URLCandidate,
        classification: ClassificationResult,
    ) -> OnboardingResult:
        """Generate configs for a candidate, test them, and auto-enable working ones."""
        start = time.monotonic()

        try:
            # Step 1: Validate classified URLs (filter fake iCal, fix RSS misidentification)
            classification = self._fix_classification(candidate, classification)

            # Step 2: Scan for all event pages on the site
            event_pages = await self.prober.scan_event_pages(
                classification.event_url or candidate.url
            )
            if not event_pages:
                event_pages = [(classification.event_url or candidate.url, 0)]

            # Step 3: Create a config for each event page that validates
            total_events = 0
            first_config_path = None
            configs_created = 0

            for page_url, date_count in event_pages:
                # Probe the specific page for best extraction method
                probe = await self.prober.probe(page_url, candidate.category_hint)
                if not probe.reachable:
                    continue

                config_data = self._build_config(candidate, probe, page_url)
                source_id = config_data["id"]
                config_path = self.config_dir / f"{source_id}.yaml"

                if config_path.exists():
                    continue

                try:
                    SourceConfig(**{**config_data, "enabled": True})
                except Exception:
                    continue

                # Validate: free methods first, LLM only as fallback
                if probe.best_method == "ical":
                    events_found, _errors = await self._try_ical(config_data)
                elif probe.best_method == "wp_api" or config_data["fetch"]["method"] == "api" or probe.jsonld_count > 0:
                    events_found, _errors = await self._try_free_pipeline(config_data)
                elif date_count >= 2:
                    events_found = date_count
                elif self.extractor_model:
                    events_found, _errors = await self._try_llm(config_data)
                else:
                    events_found = 0

                if events_found < MIN_EVENTS_AUTO_ENABLE:
                    continue

                config_data["enabled"] = True
                config_path.write_text(self._render_yaml(config_data, candidate, probe))
                configs_created += 1
                total_events += events_found
                if not first_config_path:
                    first_config_path = str(config_path)

                logger.info("onboarded", source=source_id, events=events_found, method=probe.best_method)

            if configs_created > 0:
                return OnboardingResult(
                    candidate_url=candidate.url,
                    status=CandidateStatus.AUTO_ENABLED,
                    config_path=first_config_path,
                    events_found=total_events,
                    duration_seconds=time.monotonic() - start,
                )

            return OnboardingResult(
                candidate_url=candidate.url,
                status=CandidateStatus.SKIPPED,
                events_found=0,
                errors=["No event pages found"],
                duration_seconds=time.monotonic() - start,
            )

        except Exception as e:
            logger.error("onboard_error", url=candidate.url, error=str(e))
            return OnboardingResult(
                candidate_url=candidate.url,
                status=CandidateStatus.SKIPPED,
                errors=[str(e)],
                duration_seconds=time.monotonic() - start,
            )

    def _fix_classification(
        self,
        candidate: URLCandidate,
        classification: ClassificationResult,
    ) -> ClassificationResult:
        """Fix common classifier mistakes (fake iCal, RSS as event URLs)."""
        if classification.event_url:
            if any(bad in classification.event_url.lower() for bad in ["/feed", "rss", "atom", "comments/feed"]):
                classification.event_url = candidate.url

        if classification.has_ical and classification.ical_url:
            if any(bad in classification.ical_url.lower() for bad in ["/feed", "rss", "atom", "comments"]):
                classification.has_ical = False
                classification.ical_url = None

        return classification

    def _build_config(self, candidate: URLCandidate, probe, page_url: str) -> dict:
        """Build a source config dict from probe results."""
        import re

        parsed = urlparse(page_url)
        host = (parsed.hostname or parsed.netloc).lower().removeprefix("www.")
        source_id = re.sub(r"[^a-z0-9-]+", "-", host).strip("-") or "source"

        path_hint = re.sub(r"[^a-z0-9-]+", "-", parsed.path.lower().strip("/")).strip("-")[:30]
        if path_hint and path_hint not in source_id:
            source_id = f"{source_id}-{path_hint}"
        source_id = source_id.strip("-")[:60]

        api_block = None
        if probe.ical_url:
            fetch_method = "ical"
            extract_method = "ical"
            url = probe.ical_url
        elif probe.jsonld_count > 0:
            fetch_method = "http"
            extract_method = "jsonld"
            url = page_url
        elif probe.wp_api_endpoint:
            fetch_method = "api"
            extract_method = "json_map"
            url = probe.wp_api_endpoint
            wp_parsed = urlparse(probe.wp_api_endpoint)
            is_tribe_v1 = "/tribe/events/v1/" in wp_parsed.path
            api_block = {
                "base_url": f"{wp_parsed.scheme}://{wp_parsed.netloc}",
                "endpoint": wp_parsed.path or "/",
                "params": {"per_page": "50"},
                "response_path": "events" if is_tribe_v1 else ".",
                "field_map": (
                    {
                        "title": "title",
                        "description": "description",
                        "start_date": "start_date",
                        "end_date": "end_date",
                        "location_name": "venue.venue",
                        "address": "venue.address",
                        "city": "venue.city",
                        "source_url": "url",
                    }
                    if is_tribe_v1
                    else {
                        "title": "title.rendered",
                        "description": "excerpt.rendered|content.rendered",
                        "start_date": "date",
                        "source_url": "link",
                    }
                ),
            }
        else:
            fetch_method = "http"
            extract_method = "smart"
            url = page_url

        location = {
            "default_city": candidate.city or "",
            "geocode": True,
        }
        if self.country_id:
            location["country"] = self.country_id

        tags = self._infer_tags(candidate)
        if self.country_id and self.country_id not in tags:
            tags.append(self.country_id)

        config = {
            "id": source_id,
            "name": candidate.name or parsed.netloc.replace("www.", ""),
            "url": url,
            "fetch": {"method": fetch_method, "max_pages": 3},
            "extract": {
                "method": extract_method,
                "hint": probe.hint or "",
            },
            "location": location,
            "schedule": "0 8 * * 1",
            "enabled": False,
            "tags": tags,
        }

        if api_block:
            config["api"] = api_block

        if probe.css_selector and extract_method in ("smart", "llm"):
            config["extract"]["css_selector"] = probe.css_selector

        return config

    def _infer_tags(self, candidate: URLCandidate) -> list[str]:
        tags = []
        if candidate.category_hint:
            tags.append(candidate.category_hint)
        tags.append(f"seed_{candidate.seed_source.value}")
        return tags

    async def _try_free_pipeline(self, config_data: dict) -> tuple[int, list[str]]:
        """Validate a free extraction source (jsonld or WP REST API) through the real pipeline."""
        registry = None
        try:
            config_data["enabled"] = True
            config_data["location"]["geocode"] = False
            source = SourceConfig(**config_data)
            registry = AdapterRegistry(config_dir=str(self.config_dir))
            registry.add_source(source)
            result = await registry.run_source(source.id)
            events_found = result.new_count + result.duplicate_count
            if events_found > 0:
                config_data["location"]["geocode"] = True
            return events_found, result.errors
        except Exception as e:
            return 0, [str(e)]
        finally:
            if registry is not None:
                await registry.close()

    async def _try_ical(self, config_data: dict) -> tuple[int, list[str]]:
        """Validate an iCal source (free)."""
        registry = None
        try:
            config_data["enabled"] = True
            config_data["location"]["geocode"] = False
            source = SourceConfig(**config_data)
            registry = AdapterRegistry(config_dir=str(self.config_dir))
            from events.fetchers.ical import IcalFetcher
            registry._fetchers[FetchMethod.ICAL] = IcalFetcher(timeout=self.prober.timeout)
            registry.add_source(source)
            result = await registry.run_source(source.id)
            events_found = result.new_count + result.duplicate_count
            if events_found > 0:
                config_data["location"]["geocode"] = True
            return events_found, result.errors
        except Exception as e:
            return 0, [str(e)]
        finally:
            if registry is not None:
                await registry.close()

    async def _try_llm(self, config_data: dict) -> tuple[int, list[str]]:
        """Validate with LLM (last resort, costs money)."""
        registry = None
        try:
            config_data["enabled"] = True
            config_data["location"]["geocode"] = False
            source = SourceConfig(**config_data)
            registry = AdapterRegistry(config_dir=str(self.config_dir))
            from events.extractors.llm import LlmExtractor
            from events.extractors.smart import SmartExtractor
            from events.fetchers.http import HttpFetcher
            registry._fetchers[FetchMethod.HTTP] = HttpFetcher(timeout=self.prober.timeout)
            old_llm = registry._extractors.get(ExtractMethod.LLM)
            if old_llm is not None and hasattr(old_llm, "close"):
                await old_llm.close()
            llm = LlmExtractor(
                model=self.extractor_model,
                max_tokens=2000,  # room for Haiku 5.5's thinking before the answer
                max_html_chars=8_000,
            )
            registry._extractors[ExtractMethod.LLM] = llm
            smart = registry._extractors.get(ExtractMethod.SMART)
            if isinstance(smart, SmartExtractor):
                smart._extractors[ExtractMethod.LLM] = llm
            registry.add_source(source)
            result = await registry.run_source(source.id)
            events_found = result.new_count + result.duplicate_count
            if events_found > 0:
                config_data["location"]["geocode"] = True
            return events_found, result.errors
        except Exception as e:
            return 0, [str(e)]
        finally:
            if registry is not None:
                await registry.close()

    def _render_yaml(self, config: dict, candidate: URLCandidate, probe) -> str:
        """Render config as YAML with header comments."""
        header = f"# Auto-discovered from {candidate.seed_source.value}"
        if probe.platform:
            header += f" (platform: {probe.platform})"
        header += f"\n# Original URL: {candidate.url}"
        if probe.best_method != "unknown":
            header += f"\n# Probe: {probe.best_method}"
        header += "\n\n"

        yaml_str = yaml.dump(config, default_flow_style=False, allow_unicode=True, sort_keys=False)
        return header + yaml_str

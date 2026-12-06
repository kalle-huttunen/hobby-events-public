"""Municipality scanner — probe municipality websites for event pages."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field

import httpx
import structlog

from events.config import user_agent
from events.country import load_country
from events.fetchers.gate import (
    ResponseTooLargeError,
    RobotsDisallowed,
    RobotsUnreachable,
    UnsafeUrlError,
    gate,
)

logger = structlog.get_logger()


@dataclass
class ScanResult:
    """Result of scanning a single municipality."""
    municipality: str
    urls_found: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


@dataclass
class MunicipalityScanReport:
    """Summary of scanning all municipalities in a country."""
    country_id: str
    total_municipalities: int = 0
    total_urls_found: int = 0
    results: list[ScanResult] = field(default_factory=list)


class MunicipalityScanner:
    """Scan municipality websites for event pages using country config."""

    def __init__(self, country_id: str, timeout: float = 10.0, delay: float = 1.0):
        self.country = load_country(country_id)
        self.timeout = timeout
        self.delay = delay

    async def scan_all(self, limit: int | None = None) -> MunicipalityScanReport:
        """Scan all municipalities defined in the country config."""
        municipalities = self.country.discovery.municipalities
        if limit:
            municipalities = municipalities[:limit]

        report = MunicipalityScanReport(
            country_id=self.country.id,
            total_municipalities=len(municipalities),
        )

        logger.info(
            "municipality_scan_start",
            country=self.country.id,
            count=len(municipalities),
        )

        async with httpx.AsyncClient(
            timeout=self.timeout,
            follow_redirects=True,
            headers={"User-Agent": user_agent()},
        ) as client:
            for muni in municipalities:
                result = await self._scan_municipality(client, muni)
                report.results.append(result)
                report.total_urls_found += len(result.urls_found)
                await asyncio.sleep(self.delay)

        logger.info(
            "municipality_scan_complete",
            country=self.country.id,
            scanned=len(report.results),
            urls_found=report.total_urls_found,
        )

        return report

    async def _scan_municipality(
        self, client: httpx.AsyncClient, name: str
    ) -> ScanResult:
        """Probe a single municipality's website for event pages."""
        result = ScanResult(municipality=name)

        for domain_template in self.country.discovery.municipality_domains:
            domain = domain_template.format(name=name)
            base_url = f"https://{domain}"

            # First check if the domain resolves at all
            try:
                home_resp = await gate.get(client, base_url)
                if home_resp.status_code >= 400:
                    continue
                home_final = str(home_resp.url).rstrip("/")
                home_len = len(home_resp.text)
            except (
                httpx.HTTPError,
                httpx.InvalidURL,
                RobotsDisallowed,
                RobotsUnreachable,
                UnsafeUrlError,
                ResponseTooLargeError,
            ):
                continue

            # Try each event path (deduplicate trailing-slash variants and post-redirect URLs)
            seen_paths = set()
            seen_final_urls = {home_final}
            for path in self.country.discovery.event_paths:
                canonical = path.rstrip("/")
                if canonical in seen_paths:
                    continue
                seen_paths.add(canonical)

                url = f"{base_url}{canonical}"
                try:
                    resp = await gate.get(client, url)
                    final_url = str(resp.url).rstrip("/")
                    if resp.status_code == 200 and len(resp.text) > 500:
                        if final_url in seen_final_urls or abs(len(resp.text) - home_len) < 20 and resp.text == home_resp.text:
                            continue
                        seen_final_urls.add(final_url)
                        result.urls_found.append(final_url)
                        logger.debug(
                            "event_page_found",
                            municipality=name,
                            url=final_url,
                        )
                except (httpx.HTTPError, httpx.InvalidURL, RobotsDisallowed, RobotsUnreachable):
                    continue

            # If we found pages on this domain, skip alternate domain templates
            if result.urls_found:
                break

        if result.urls_found:
            logger.info(
                "municipality_has_events",
                municipality=name,
                urls=len(result.urls_found),
            )
        else:
            logger.debug("municipality_no_events", municipality=name)

        return result

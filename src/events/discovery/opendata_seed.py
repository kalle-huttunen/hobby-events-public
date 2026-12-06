"""Open data seed — find hobby organizations from national register bulk downloads.

Downloads the Estonian business register CSV (18MB, daily updates) and filters
for active hobby-related MTÜ/SA organizations.  Much more comprehensive than
the autocomplete API (2,200+ vs ~180 results).

The CSV is cached locally for 24 hours to avoid repeated downloads.
"""

from __future__ import annotations

import csv
import io
import time
import zipfile
from pathlib import Path

import httpx
import structlog

from events.config import CONFIG_DIR, user_agent
from events.fetchers.gate import gate

from .models import SeedSource, URLCandidate

logger = structlog.get_logger()

# Where to cache the downloaded CSV
CACHE_DIR = (CONFIG_DIR.parent / ".cache") if CONFIG_DIR.name == "sources" else Path("config/.cache")
CACHE_FILE = CACHE_DIR / "estonian_register.csv"
CACHE_MAX_AGE = 86400  # 24 hours
_MAX_ARCHIVE_BYTES = 60 * 1024 * 1024  # 60 MiB cap for bulk registry archive

# Estonian business register open data — basic data CSV (18MB zipped)
DOWNLOAD_URL = (
    "https://avaandmed.ariregister.rik.ee/sites/default/files/"
    "avaandmed/ettevotja_rekvisiidid__lihtandmed.csv.zip"
)

# Legal forms that typically host hobby activities
HOBBY_LEGAL_FORMS = {"Mittetulundusühing", "Sihtasutus"}

# Keywords in organization names that indicate hobby/sport/culture activity
HOBBY_KEYWORDS: list[str] = [
    # Sports
    "spordiklubi", "spordiselts", "spordikool", "spordiühing",
    "jalgpalliklubi", "korvpalliklubi", "võrkpalliklubi", "sulgpalliklubi",
    "ujumisklubi", "tenniseklubi", "rattaklubi", "jooksuklubi",
    "triatloniklubi", "suusaklubi", "golfiklubi", "kergejõustiku",
    "kehakultuur", "crossfit", "jõusaal", "fitness",
    # Martial arts
    "judoklubi", "karateklubi", "maadlusklubi", "poksiklubi",
    "kiipemisklubi", "võitluskunsti",
    # Dance
    "tantsukool", "tantsustuudio", "tantsuklubi", "tantsuring",
    "rahvatants",
    # Music
    "muusikakool", "muusikaring", "koor", "orkester", "lauluselts",
    # Art & crafts
    "kunstikool", "kunstiring", "loomering", "käsitöö",
    # Theatre
    "teater", "näitering",
    # Youth & hobby education
    "huvikool", "huvikooli", "huviring", "noorteühing", "noorteklubi",
    "skautid", "gaidid", "robootika",
    # Outdoor
    "matkakl", "orienteerumis", "laskur", "purjetamis", "aerutamis",
    "ratsutamis", "uisutamis",
    # Wellness
    "jooga", "yoga", "pilates", "joogastuudio",
    # Board games / esports
    "maleklubi", "maletajate", "kabeselts",
    # Generic "spordi" prefix catches many clubs
    "spordi",
]


class OpenDataSeed:
    """Seed collector that uses Estonian business register bulk CSV download."""

    def __init__(self, timeout: float = 60.0):
        self.timeout = timeout

    async def collect(self, max_candidates: int = 5000) -> list[URLCandidate]:
        """Download CSV, filter hobby MTÜs, generate URL candidates."""
        csv_path = await self._ensure_csv()
        if not csv_path:
            return []

        candidates = []
        seen: set[str] = set()

        with open(csv_path, encoding="utf-8-sig") as f:
            reader = csv.DictReader(f, delimiter=";")
            for row in reader:
                form = row.get("ettevotja_oiguslik_vorm", "")
                if form not in HOBBY_LEGAL_FORMS:
                    continue
                if row.get("ettevotja_staatus") != "R":
                    continue

                name = row.get("nimi", "")
                name_lower = name.lower()
                if not any(kw in name_lower for kw in HOBBY_KEYWORDS):
                    continue

                reg_code = row.get("ariregistri_kood", "")
                if reg_code in seen:
                    continue
                seen.add(reg_code)

                # Extract city from address
                city = _extract_city(row.get("asukoha_ehak_tekstina", ""))

                # Generate plausible URL
                slug = _slugify_estonian(name)
                if not slug or len(slug) < 3:
                    continue
                likely_url = f"https://www.{slug}.ee"

                candidates.append(URLCandidate(
                    url=likely_url,
                    name=name,
                    city=city,
                    category_hint=_guess_category(name_lower),
                    seed_source=SeedSource.BUSINESS_REGISTER,
                    seed_detail=f"opendata:{reg_code}",
                ))

                if len(candidates) >= max_candidates:
                    break

        logger.info(
            "opendata_seed_complete",
            candidates=len(candidates),
            source="estonian_register_csv",
        )
        return candidates

    async def _ensure_csv(self) -> Path | None:
        """Download and cache the CSV. Returns path or None on failure."""
        CACHE_DIR.mkdir(parents=True, exist_ok=True)

        # Use cache if fresh enough
        if CACHE_FILE.exists():
            age = time.time() - CACHE_FILE.stat().st_mtime
            if age < CACHE_MAX_AGE:
                logger.debug("opendata_cache_hit", age_hours=round(age / 3600, 1))
                return CACHE_FILE

        # Download
        logger.info("opendata_downloading", url=DOWNLOAD_URL)
        try:
            async with httpx.AsyncClient(timeout=self.timeout) as client:
                resp = await gate.get(
                    client, DOWNLOAD_URL, check_robots=False,
                    max_bytes=_MAX_ARCHIVE_BYTES,
                    headers={"User-Agent": user_agent()},
                )
                resp.raise_for_status()

            # Unzip and stream CSV to disk to avoid holding uncompressed CSV in RAM
            import shutil

            with zipfile.ZipFile(io.BytesIO(resp.content)) as zf:
                csv_names = [n for n in zf.namelist() if n.endswith(".csv")]
                if not csv_names:
                    logger.error("opendata_no_csv_in_zip")
                    return None
                with zf.open(csv_names[0]) as src, open(CACHE_FILE, "wb") as dst:
                    shutil.copyfileobj(src, dst)

            logger.info("opendata_downloaded", size_mb=round(CACHE_FILE.stat().st_size / 1e6, 1))
            return CACHE_FILE

        except Exception as e:
            logger.error("opendata_download_error", error=str(e))
            # Fall back to stale cache if available
            if CACHE_FILE.exists():
                logger.info("opendata_using_stale_cache")
                return CACHE_FILE
            return None


# ---------------------------------------------------------------------------
# Helpers (shared with business_seed.py)
# ---------------------------------------------------------------------------

def _slugify_estonian(name: str) -> str:
    """Turn an Estonian organization name into a plausible domain slug."""
    import re

    s = name.lower()
    for suffix in (" mtü", " mtu", " oü", " ou", " as", " sa",
                    " osaühing", " osauhing", " aktsiaselts",
                    " tulundusühistu", " tulundusuhistu",
                    " sihtasutus"):
        s = s.replace(suffix, "")
    for prefix in ("mittetulundusühing ", "mittetulundusuhing ", "mtü ", "mtu ",
                    "osaühing ", "osauhing ", "aktsiaselts ",
                    "tulundusühistu ", "tulundusuhistu ", "sihtasutus "):
        s = s.removeprefix(prefix)
    s = re.sub(r'["\'"&.,;:!?()[\]{}/\\#@+*=]', "", s)
    for old, new in [("ä", "a"), ("ö", "o"), ("ü", "u"), ("õ", "o"),
                     ("š", "s"), ("ž", "z")]:
        s = s.replace(old, new)
    s = re.sub(r"[\s\-]+", "", s)
    return s.strip()


def _extract_city(ehak_text: str) -> str:
    """Extract city name from EHAK address text like 'Tartu linn, Tartu linn, Tartu maakond'."""
    if not ehak_text:
        return ""
    parts = [p.strip() for p in ehak_text.split(",")]
    for part in parts:
        for suffix in (" linn", " linnaosa", " alevik", " küla"):
            if part.endswith(suffix):
                return part.removesuffix(suffix).strip()
    return parts[0] if parts else ""


def _guess_category(name_lower: str) -> str:
    """Guess hobby category from organization name."""
    if any(k in name_lower for k in ("judo", "karate", "maadlus", "poks", "võitlus")):
        return "martial_arts"
    if any(k in name_lower for k in ("tants", "ballett")):
        return "dance"
    if any(k in name_lower for k in ("muusika", "koor", "orkester", "laulu")):
        return "music"
    if any(k in name_lower for k in ("kunst", "loome")):
        return "art"
    if any(k in name_lower for k in ("teater", "näite")):
        return "art"
    if any(k in name_lower for k in ("jooga", "yoga", "pilates")):
        return "wellness"
    if any(k in name_lower for k in ("huvikool", "huviring", "robootika")):
        return "kids"
    if any(k in name_lower for k in ("matka", "orienteeru", "purjeta", "aeruta")):
        return "outdoor"
    return "sports"

"""Deduplication engine — exact key + fuzzy Jaccard + embedding similarity."""

from __future__ import annotations

import hashlib
import re
from datetime import timedelta

import structlog

from events.models import NormalizedEvent, legacy_dedup_key

logger = structlog.get_logger()


class Deduplicator:
    """
    Multi-stage deduplication.

    Stage 1: Exact match on dedup_key (normalized title + date + start time + city
             hash; an all-day event has no time in it, see `dedup_key_for`).
    Stage 2: Fuzzy match — same date + city, same start minute unless one of
             the two is all-day, similar title (Jaccard on word sets).
    Stage 3: Embedding similarity — cosine distance on title+description vectors,
             against stored events of the same city and day (same minute
             unless one of the two is all-day).

    The deduplicator maintains an in-memory index of known events for batch runs,
    and can also check against the database for incremental updates.
    """

    def __init__(
        self,
        fuzzy_threshold: float = 0.6,
        embedding_threshold: float = 0.85,
        time_window_hours: int = 24,
        db=None,
        embedder=None,
    ):
        self.fuzzy_threshold = fuzzy_threshold
        self.embedding_threshold = embedding_threshold
        self.time_window = timedelta(hours=time_window_hours)
        self._db = db  # EventDatabase (optional, for Stage 3)
        self._embedder = embedder  # Embedder instance (optional, for Stage 3)

        # In-memory indices (populated from DB or during batch)
        self._exact_keys: set[str] = set()
        self._stored_timed_keys: set[str] = set()
        self._events_by_date_city: dict[str, list[NormalizedEvent]] = {}

    def load_existing_keys(self, keys: set[str], timed_keys: set[str] | None = None):
        """Load existing dedup keys from the database.

        `timed_keys` are the keys of stored events with a start time (the bridge
        in `_is_known` asks them for the key form of before 2026-12-02).
        """
        self._exact_keys = keys
        self._stored_timed_keys = timed_keys or set()

    def load_existing_events(self, events: list[NormalizedEvent]):
        """Load existing events for fuzzy matching."""
        for event in events:
            self._index_event(event)

    def _is_known(self, event: NormalizedEvent) -> bool:
        """Stage 1, the one place that decides whether an event is already stored
        or registered in this run."""
        if event.dedup_key in self._exact_keys:
            return True
        # Bridge: rows stored before 2026-12-02 have the key without the time.
        # Until `events recompute-dedup-keys` has run, a timed event also counts
        # as stored when its old-form key is the key of a stored timed row, so no
        # deployment stores an event twice. While such a row exists, a second
        # session of its title on its day in its city is held back, as before.
        # Stored all-day keys are not asked: they have the old form for good.
        # Remove with `legacy_dedup_key` once every deployment has recomputed.
        return legacy_dedup_key(event.title, event.starts_at, event.city) in self._stored_timed_keys

    @staticmethod
    def _can_be_same_event(a: NormalizedEvent, b: NormalizedEvent) -> bool:
        """Two events of one day (Stage 2 asks only those) can be one event when
        they start at the same minute, or one of them is all-day: the rule the
        key uses, and the one Stage 3 asks the database with. Two timed events
        at other times are two events, whatever their titles."""
        if a.is_all_day or b.is_all_day:
            return True
        return a.starts_at.replace(second=0, microsecond=0) == b.starts_at.replace(second=0, microsecond=0)

    async def check(self, event: NormalizedEvent) -> DedupResult:
        """Check if an event is a duplicate. Async to support Stage 3 DB queries."""

        # Stage 1: Exact key match
        if self._is_known(event):
            return DedupResult(is_duplicate=True, stage="exact", confidence=1.0)

        # Stage 2: Fuzzy match — same date+city and minute (or all-day), similar title
        date_city_key = self._date_city_key(event)
        candidates = self._events_by_date_city.get(date_city_key, [])

        for candidate in candidates:
            if not self._can_be_same_event(event, candidate):
                continue
            # Check time proximity (skip when either event is all-day)
            if not (event.is_all_day or candidate.is_all_day):
                time_diff = abs((event.starts_at - candidate.starts_at).total_seconds())
                if time_diff > self.time_window.total_seconds():
                    continue

            # Title similarity (Jaccard on word tokens)
            sim = self._title_similarity(event.title, candidate.title)
            if sim >= self.fuzzy_threshold:
                return DedupResult(
                    is_duplicate=True,
                    stage="fuzzy",
                    confidence=sim,
                    matched_title=candidate.title,
                    matched_source=candidate.source_id,
                )

        # Stage 3: Embedding similarity (requires DB + embedder)
        if self._db and self._embedder:
            embedding_result = await self._check_embedding(event)
            if embedding_result and embedding_result.is_duplicate:
                return embedding_result

        return DedupResult(is_duplicate=False)

    def check_sync(self, event: NormalizedEvent) -> DedupResult:
        """Synchronous check (Stage 1 + 2 only, for tests)."""

        if self._is_known(event):
            return DedupResult(is_duplicate=True, stage="exact", confidence=1.0)

        date_city_key = self._date_city_key(event)
        candidates = self._events_by_date_city.get(date_city_key, [])

        for candidate in candidates:
            if not self._can_be_same_event(event, candidate):
                continue
            if not (event.is_all_day or candidate.is_all_day):
                time_diff = abs((event.starts_at - candidate.starts_at).total_seconds())
                if time_diff > self.time_window.total_seconds():
                    continue

            sim = self._title_similarity(event.title, candidate.title)
            if sim >= self.fuzzy_threshold:
                return DedupResult(
                    is_duplicate=True,
                    stage="fuzzy",
                    confidence=sim,
                    matched_title=candidate.title,
                    matched_source=candidate.source_id,
                )

        return DedupResult(is_duplicate=False)

    async def _check_embedding(self, event: NormalizedEvent) -> DedupResult | None:
        """Stage 3: Check embedding similarity against DB.

        Only stored events of the same city and local date are asked, and of
        those only ones at the same minute or where one of the two is all-day
        (`find_similar_events`). Two sessions of one class have the same text, so
        without that the second session, and every later occurrence, would be
        dropped as a copy of the first one stored.
        """
        try:
            text = f"{event.title} {event.description or ''}"
            embedding = await self._embedder.embed(text)
            if not embedding or not any(embedding):
                return None

            kwargs: dict = {
                "embedding": embedding,
                "city": event.city,
                "starts_at": event.starts_at,
                "is_all_day": event.is_all_day,
                "threshold": self.embedding_threshold,
            }
            if event.timezone:
                from zoneinfo import ZoneInfo

                kwargs["tz"] = ZoneInfo(event.timezone)
            similar = await self._db.find_similar_events(**kwargs)

            if similar:
                best = similar[0]
                return DedupResult(
                    is_duplicate=True,
                    stage="embedding",
                    confidence=float(best["similarity"]),
                    matched_title=best["title"],
                    matched_source=best["source_id"],
                )
        except Exception as e:
            logger.warning("embedding_dedup_error", error=str(e))

        return None

    def register(self, event: NormalizedEvent):
        """Register an event as known (after successful insert)."""
        self._exact_keys.add(event.dedup_key)
        self._index_event(event)

    def unregister(self, event: NormalizedEvent):
        """Forget a registered event whose insert failed."""
        self._exact_keys.discard(event.dedup_key)
        bucket = self._events_by_date_city.get(self._date_city_key(event), [])
        bucket[:] = [e for e in bucket if e is not event]

    def _index_event(self, event: NormalizedEvent):
        """Add event to the date+city fuzzy index."""
        key = self._date_city_key(event)
        self._events_by_date_city.setdefault(key, []).append(event)

    @staticmethod
    def _date_city_key(event: NormalizedEvent) -> str:
        """Key for fuzzy matching: date + normalized city."""
        return f"{event.starts_at.date().isoformat()}|{event.city.strip().lower()}"

    @staticmethod
    def _title_similarity(a: str, b: str) -> float:
        """Jaccard similarity on word tokens, with Finnish/Estonian/English normalization."""
        def tokenize(s: str) -> set[str]:
            s = s.lower()
            noise = {"ja", "tai", "sekä", "või", "ning", "och", "eller", "and", "or", "the"}
            tokens = set(re.findall(r"\w+", s))
            return tokens - noise

        tokens_a = tokenize(a)
        tokens_b = tokenize(b)

        if not tokens_a or not tokens_b:
            return 0.0

        intersection = tokens_a & tokens_b
        union = tokens_a | tokens_b
        return len(intersection) / len(union)


class Embedder:
    """
    Generate text embeddings for dedup Stage 3.

    Uses Anthropic's API to generate embeddings via a small prompt trick:
    converts text to a fixed-size hash-like vector using character n-grams.
    For production, swap this with a proper embedding model (e.g. sentence-transformers).
    """

    def __init__(self, dimensions: int = 256):
        self.dimensions = dimensions

    async def embed(self, text: str) -> list[float]:
        """Generate a simple n-gram based embedding vector."""
        import numpy as np

        text = text.lower().strip()
        if not text:
            return [0.0] * self.dimensions

        # Character trigram hashing into a fixed-size vector. The bucket comes
        # from a digest, never hash(): str hashes change between processes, and
        # stored vectors are compared with ones of later runs.
        vec = np.zeros(self.dimensions, dtype=np.float64)
        for i in range(len(text) - 2):
            trigram = text[i:i + 3]
            digest = hashlib.blake2b(trigram.encode(), digest_size=8).digest()
            h = int.from_bytes(digest, "big") % self.dimensions
            vec[h] += 1.0

        # L2 normalize
        norm = np.linalg.norm(vec)
        if norm > 0:
            vec = vec / norm

        return vec.tolist()

    async def embed_batch(self, texts: list[str]) -> list[list[float]]:
        """Generate embeddings for multiple texts."""
        return [await self.embed(t) for t in texts]


class DedupResult:
    """Result of a deduplication check."""

    def __init__(
        self,
        is_duplicate: bool,
        stage: str = "",
        confidence: float = 0.0,
        matched_title: str | None = None,
        matched_source: str | None = None,
    ):
        self.is_duplicate = is_duplicate
        self.stage = stage
        self.confidence = confidence
        self.matched_title = matched_title
        self.matched_source = matched_source

    def __repr__(self):
        if self.is_duplicate:
            return f"DedupResult(dup={self.stage}, conf={self.confidence:.2f})"
        return "DedupResult(new)"

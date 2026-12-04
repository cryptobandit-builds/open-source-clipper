"""Minimal Qloo Taste AI client for the hackathon environment.

- Base URL: https://hackathon.api.qloo.com (hackathon keys do not work on api.qloo.com)
- Auth: ``X-Api-Key`` header
- ``GET /search`` resolves a name to Qloo entities (hackathon examples use ``type``).
- ``GET /v2/insights`` scores those entities for an audience.
- ``GET /v2/tags`` looks up taste tags for the same name.
- ``/recs`` and ``/recommendations`` are not used.

Responses are cached as JSON files in a private, git-ignored directory
(default ``<work_dir>/qloo_cache``). Qloo allows private server-side caching but
its data must never be published, so never point the cache inside a tracked folder.
"""
from __future__ import annotations

import hashlib
import json
import os
import time
from pathlib import Path
from typing import Callable

from . import http
from .errors import ClipperError

# filter.type values listed in the hackathon developer guide. The Insights OpenAPI spec spells
# the game type "videogame"; accept both until a live call confirms which one the server wants.
INSIGHT_TYPES = (
    "urn:entity:artist", "urn:entity:book", "urn:entity:brand", "urn:entity:destination",
    "urn:entity:movie", "urn:entity:person", "urn:entity:place", "urn:entity:podcast",
    "urn:entity:tv_show", "urn:entity:video_game", "urn:entity:videogame",
)
TYPE_HINTS = {
    "person": "urn:entity:person", "people": "urn:entity:person", "actor": "urn:entity:person",
    "artist": "urn:entity:artist", "musician": "urn:entity:artist", "band": "urn:entity:artist",
    "movie": "urn:entity:movie", "film": "urn:entity:movie",
    "tv_show": "urn:entity:tv_show", "tv": "urn:entity:tv_show", "show": "urn:entity:tv_show",
    "book": "urn:entity:book", "brand": "urn:entity:brand", "company": "urn:entity:brand",
    "place": "urn:entity:place", "restaurant": "urn:entity:place", "venue": "urn:entity:place",
    "destination": "urn:entity:destination", "city": "urn:entity:destination", "country": "urn:entity:destination",
    "podcast": "urn:entity:podcast", "video_game": "urn:entity:video_game", "game": "urn:entity:video_game",
}


class QlooClient:
    def __init__(self, api_key: str, base_url: str = "https://hackathon.api.qloo.com", *,
                 cache_dir: str | os.PathLike | None = None, ttl_seconds: float | None = 7 * 24 * 3600,
                 http_fn: Callable[..., dict] | None = None):
        if not api_key:
            raise ClipperError("QLOO_API_KEY is not set; audience fit needs Qloo.")
        self.api_key = api_key
        self.base_url = base_url.rstrip("/")
        self.cache_dir = Path(cache_dir) if cache_dir else None
        self.ttl_seconds = ttl_seconds
        self._http = http_fn or http.request_json
        self.calls = 0       # network calls made (for logs/tests)
        self.cache_hits = 0

    # ── cache ──────────────────────────────────────────────────────────────
    def _cache_path(self, path: str, params: dict) -> Path | None:
        if not self.cache_dir:
            return None
        key = hashlib.sha256(json.dumps([self.base_url, path, sorted(params.items())], default=str).encode()).hexdigest()
        return self.cache_dir / key[:2] / f"{key}.json"

    def _get(self, path: str, params: dict) -> dict:
        params = {k: v for k, v in params.items() if v not in (None, "", [])}
        cp = self._cache_path(path, params)
        if cp and cp.is_file():
            fresh = self.ttl_seconds is None or (time.time() - cp.stat().st_mtime) < self.ttl_seconds
            if fresh:
                try:
                    self.cache_hits += 1
                    return json.loads(cp.read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError):
                    pass
        if "/recs" in path or path.rstrip("/").endswith("/recommendations"):
            raise ClipperError(f"Qloo path {path} is not used; call /search, /v2/insights, or /v2/tags")
        self.calls += 1
        data = self._http("GET", f"{self.base_url}{path}", headers={"X-Api-Key": self.api_key},
                          params=params, timeout=30, retries=2)
        if cp:
            cp.parent.mkdir(parents=True, exist_ok=True)
            tmp = cp.with_suffix(".tmp")
            tmp.write_text(json.dumps(data), encoding="utf-8")
            os.replace(tmp, cp)
        return data

    # ── endpoints ──────────────────────────────────────────────────────────
    def search(self, query: str, *, types: list[str] | None = None, take: int = 3) -> list[dict]:
        """``GET /search``: entities matching a name, best first.

        The hackathon quickstart sends ``type`` (singular). A list is comma-joined
        by the HTTP helper.
        """
        params: dict = {"query": query, "take": take}
        if types:
            params["type"] = types
        data = self._get("/search", params)
        return _entities(data)

    def tags(self, query: str, *, take: int = 5) -> list[dict]:
        """``GET /v2/tags``: taste tags whose name matches ``query``.

        ``filter.query`` follows the public parameter style (the TS SDK calls it
        ``filterQuery``). Not live-verified against a hackathon key; see notes/FEEDBACK_LOG.md.
        """
        data = self._get("/v2/tags", {"filter.query": query, "take": take})
        return _tags(data)

    def insights(self, params: dict) -> dict:
        """``GET /v2/insights`` (query-string parameters, per the hackathon guide)."""
        if "filter.type" not in params:
            raise ValueError("Qloo insights requires filter.type")
        return self._get("/v2/insights", params)

    def affinities(self, entity_ids: list[str], filter_type: str, signals: dict) -> dict[str, float]:
        """Affinity (0..1) of each given entity for the audience described by ``signals``.

        Uses ``filter.results.entities`` (documented as "used to assess the affinity of an
        entity towards input") so Qloo scores exactly the entities mentioned in the clip.
        """
        if not entity_ids:
            return {}
        params = {"filter.type": filter_type, "filter.results.entities": ",".join(entity_ids),
                  "take": min(50, max(1, len(entity_ids))), **signals}
        ents = _entities(self.insights(params))
        out: dict[str, float] = {}
        n = len(ents)
        for rank, e in enumerate(ents):
            eid = e.get("entity_id") or e.get("id")
            if not eid:
                continue
            aff = (e.get("query") or {}).get("affinity")
            if not isinstance(aff, (int, float)):  # fall back to rank order if the field is absent
                aff = 1.0 - rank / max(n, 1)
            out[str(eid)] = max(0.0, min(1.0, float(aff)))
        return out


def _tags(data) -> list[dict]:
    """Accept ``{"results": {"tags": [...]}}`` and a bare tag list."""
    if not isinstance(data, dict):
        return []
    res = data.get("results", data.get("tags"))
    if isinstance(res, dict):
        res = res.get("tags", res.get("entities", []))
    return [t for t in (res or []) if isinstance(t, dict)]


def _entities(data) -> list[dict]:
    """Accept ``{"results": [...]}`` and ``{"results": {"entities": [...]}}`` shapes."""
    if not isinstance(data, dict):
        return []
    res = data.get("results", data.get("entities"))
    if isinstance(res, dict):
        res = res.get("entities", [])
    return [e for e in (res or []) if isinstance(e, dict)]


def entity_type(entity: dict) -> str | None:
    """Pick the first Insights-supported type from a search result."""
    cands = list(entity.get("types") or [])
    if entity.get("type"):
        cands.insert(0, entity["type"])
    for t in cands:
        if t in INSIGHT_TYPES:
            return t
    return None

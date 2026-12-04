"""Qloo audience fit: entity extraction, /search + /v2/tags + /v2/insights, cache. No network."""
import json
from pathlib import Path

import pytest

from clipper import audience, config
from clipper.errors import ClipperError
from clipper.qloo import QlooClient


class FakeHTTP:
    def __init__(self, routes):
        self.routes = routes
        self.calls = []

    def __call__(self, method, url, **kw):
        self.calls.append({"method": method, "url": url, **kw})
        for needle, payload in self.routes:
            if needle in url:
                if isinstance(payload, Exception):
                    raise payload
                return payload
        raise AssertionError(f"unexpected URL {url}")


class FakeQloo:
    def __init__(self):
        self.calls = []
        self.cache_hits = 0

    def search(self, query, *, types=None, take=3):
        self.calls.append(("search", query, types))
        return [{"name": query, "entity_id": f"id:{query}", "type": "urn:entity:movie",
                 "types": ["urn:entity:movie"]}]

    def tags(self, query, *, take=5):
        self.calls.append(("tags", query))
        return [{"name": "science fiction", "id": "urn:tag:genre:media:science_fiction"}]

    def affinities(self, entity_ids, filter_type, signals):
        self.calls.append(("insights", tuple(entity_ids), filter_type, dict(signals)))
        return {entity_id: 0.8 for entity_id in entity_ids}


def test_heuristic_extractor_finds_names():
    found = audience.extract_entities_heuristic('Why Inception still matters in Paris, said "Nolan".')
    names = {item["name"] for item in found}
    assert "Inception" in names and "Paris" in names and "Nolan" in names


def test_signals_use_documented_location_filter():
    aud = audience.Audience(age="25_to_29", gender="female", location="Austin",
                            audience_ids=["urn:audience:film_buffs"])
    signals = aud.signals()
    assert signals["signal.demographics.age"] == "25_to_29"
    assert signals["signal.demographics.gender"] == "female"
    assert signals["filter.location.query"] == "Austin"
    assert "signal.location.query" not in signals
    assert "Austin" in aud.label()


def test_score_pool_blends_affinity_and_writes_why(monkeypatch):
    monkeypatch.setattr("clipper.pipeline.log", lambda *a, **k: None)
    client = FakeQloo()
    settings = config.Settings(qloo_api_key="qk", audience_location="Austin", audience_weight=0.6,
                               entity_extractor="heuristic")
    transcript = "[0.0s - 40.0s] Why Inception still matters in Paris."
    pool = [{"title": "Film pick", "start": 0.0, "end": 40.0, "base_score": 0.5, "hook": "Why Inception"}]
    scored = audience.score_pool(pool, transcript, settings=settings, client=client)
    assert scored[0]["audience_fit"]["score"] == 0.8
    assert scored[0]["final_score"] == round(0.4 * 0.5 + 0.6 * 0.8, 4)
    entities = scored[0]["audience_fit"]["entities"]
    assert any(e["name"] == "Inception" and e["tags"] == ["science fiction"] for e in entities)
    kinds = [c[0] for c in client.calls]
    assert kinds.count("search") >= 1 and "tags" in kinds and "insights" in kinds
    note = audience.why_note(scored[0])
    assert "Inception" in note and "science fiction" in note
    scored[0]["audience_fit"]["why"] = note

    def call(prompt):
        assert "Austin" in prompt or "Inception" in prompt
        return "Austin film fans already over-index on Inception."

    assert "over-index" in audience.why_note(scored[0], call)


def test_llm_extractor_and_fallback(monkeypatch):
    windows = ["We mention Inception."]

    def call(prompt):
        return json.dumps({"clips": [{"id": 1, "entities": [{"name": "Inception", "type": "movie"}]}]})

    assert audience.extract_entities_llm(windows, call)[0][0]["name"] == "Inception"

    def broken(_prompt):
        return "nope"

    monkeypatch.setattr("clipper.pipeline.log", lambda *a, **k: None)
    client = FakeQloo()
    settings = config.Settings(qloo_api_key="qk", audience_age="35_and_younger", entity_extractor="llm")
    pool = [{"title": "T", "start": 0.0, "end": 40.0, "base_score": 0.2, "hook": "h"}]
    transcript = "[0.0s - 40.0s] Why Inception still matters."
    scored = audience.score_pool(pool, transcript, settings=settings, client=client, call=broken)
    assert scored[0]["audience_fit"]["entities"]  # heuristic still finds Inception


def test_empty_audience_refused():
    with pytest.raises(ClipperError, match="audience signal"):
        audience.score_pool([{"start": 0, "end": 40, "base_score": 1}], "[0.0s - 40.0s] Hi.",
                            settings=config.Settings(qloo_api_key="qk"))


def test_qloo_client_endpoints_cache_and_no_recs(tmp_path):
    routes = [
        ("/search", {"results": [{"name": "Inception", "entity_id": "m1", "type": "urn:entity:movie"}]}),
        ("/v2/tags", {"results": {"tags": [{"name": "science fiction", "id": "urn:tag:genre:media:science_fiction"}]}}),
        ("/v2/insights", {"results": {"entities": [
            {"entity_id": "m1", "name": "Inception", "query": {"affinity": 0.42}},
        ]}}),
    ]
    fake = FakeHTTP(routes)
    client = QlooClient("secret-key", cache_dir=tmp_path / "qloo_cache", http_fn=fake)
    assert client.search("Inception", types=["urn:entity:movie"])[0]["entity_id"] == "m1"
    assert client.tags("Inception")[0]["name"] == "science fiction"
    affinity = client.affinities(["m1"], "urn:entity:movie", {"filter.location.query": "Austin"})
    assert affinity == {"m1": 0.42}
    assert client.calls == 3
    client.search("Inception", types=["urn:entity:movie"])
    assert client.cache_hits == 1 and client.calls == 3
    cached = list((tmp_path / "qloo_cache").rglob("*.json"))
    assert cached and "secret-key" not in cached[0].read_text()
    urls = [c["url"] for c in fake.calls]
    assert any(u.endswith("/search") for u in urls)
    assert any("/v2/tags" in u for u in urls)
    assert any("/v2/insights" in u for u in urls)
    assert all("/recs" not in u and "/recommendations" not in u for u in urls)
    search_params = fake.calls[0]["params"]
    assert search_params["type"] == ["urn:entity:movie"]
    assert "types" not in search_params
    assert fake.calls[0]["headers"]["X-Api-Key"] == "secret-key"
    with pytest.raises(ClipperError, match="not used"):
        client._get("/recs", {"query": "x"})


def test_gitignore_covers_qloo_cache():
    text = Path(__file__).resolve().parents[1].joinpath(".gitignore").read_text(encoding="utf-8")
    assert "qloo_cache/" in text

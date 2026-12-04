"""Agentic propose/critique picker and optional Tavily enrichment. Models are fakes."""
import json

import pytest

from clipper import agentic, config, llm, pipeline, tavily
from clipper.errors import ClipperError


class Scripted:
    def __init__(self, name, model, replies):
        self.name = name
        self.model = model
        self.replies = list(replies)
        self.prompts = []

    def complete(self, prompt, **_kw):
        self.prompts.append(prompt)
        return self.replies.pop(0)


def _talk(n=16):
    lines = []
    for i in range(n):
        start = i * 5
        lines.append(f"[{start:.1f}s - {start + 4:.1f}s] Why point {i} changes the story.")
    return "\n".join(lines), n * 5


def _clips():
    return [
        {"title": "Weak open", "start": 0, "end": 40, "reason": "slow", "hook": "Why point 0"},
        {"title": "Strong beat", "start": 45, "end": 85, "reason": "payoff", "hook": "Why point 9"},
    ]


def test_critique_reranks_and_drops_rejects():
    transcript, _duration = _talk()
    critic = Scripted("glm", "GLM-5.3-Flash-EXL3", [json.dumps({"reviews": [
        {"id": 1, "hook": 2, "standalone": 3, "payoff": 2, "score": 2, "keep": False,
         "critique": "No ending.", "title": "Skip this"},
        {"id": 2, "hook": 9, "standalone": 8, "payoff": 9, "score": 9, "keep": True,
         "critique": "Lands the point.", "title": "The story turns"},
    ]})])
    trace = agentic.AgentTrace(proposer="GLM-5.3-Flash-EXL3")
    ranked = agentic.critique_and_rerank(_clips(), transcript, [critic], trace)
    assert [c["title"] for c in ranked] == ["The story turns"]
    assert ranked[0]["base_score"] == 0.9
    assert ranked[0]["agent"]["critic"] == "GLM-5.3-Flash-EXL3"
    assert trace.kept == 1
    assert "hook" in critic.prompts[0].lower() or "Candidates" in critic.prompts[0]


def test_critic_failure_keeps_proposer_order():
    bad = Scripted("glm", "GLM-5.3-Flash-EXL3", ["not json"])
    trace = agentic.AgentTrace(proposer="GLM-5.3-Flash-EXL3")
    ranked = agentic.critique_and_rerank(_clips(), _talk()[0], [bad], trace)
    assert [c["title"] for c in ranked] == ["Weak open", "Strong beat"]
    assert trace.critic_error
    assert ranked[0]["base_score"] > ranked[1]["base_score"]


def test_agentic_pool_with_glm_is_two_calls(monkeypatch):
    proposed = json.dumps(_clips())
    review = json.dumps({"reviews": [
        {"id": 1, "score": 4, "keep": True, "critique": "Fine.", "title": "Point zero"},
        {"id": 2, "score": 8, "keep": True, "critique": "Better.", "title": "Point nine"},
    ]})
    scripted = Scripted("glm", "GLM-5.3-Flash-EXL3", [proposed, review])
    monkeypatch.setattr(llm, "get_provider", lambda *a, **k: scripted)
    settings = config.Settings(ai_provider="glm", glm_api_key="sk", picker="agentic")
    transcript, duration = _talk()
    pool, trace = agentic.agentic_pool(transcript, duration, pool_size=4, settings=settings)
    assert trace.proposer == "GLM-5.3-Flash-EXL3"
    assert trace.proposed == 2 and trace.kept == 2
    assert pool[0]["title"] == "Point nine"  # higher critic score first
    assert len(scripted.prompts) == 2


def test_glm_and_nebius_both_resolve_two_roles():
    glm = config.Settings(ai_provider="glm", glm_api_key="sk")
    proposer, critics = agentic.proposers_and_critics(glm)
    assert proposer.model == "GLM-5.3-Flash-EXL3"
    assert [c.model for c in critics] == ["GLM-5.3-Flash-EXL3"]

    nebius = config.Settings(ai_provider="nebius", nebius_api_key="nk")
    proposer, critics = agentic.proposers_and_critics(nebius)
    assert proposer.model == nebius.nebius_model
    assert critics[0].model == nebius.nebius_critic_model
    assert any(c.model == nebius.nebius_critic_fallback_models[0] for c in critics[1:])


def test_heuristic_agentic_pool_stays_offline():
    transcript, duration = _talk()
    pool, trace = agentic.agentic_pool(transcript, duration, pool_size=3,
                                       settings=config.Settings(ai_provider="heuristic", picker="agentic"))
    assert trace.proposer == "heuristic" and trace.critic is None
    assert pool and all(0 <= c["base_score"] <= 1 for c in pool)


def test_tavily_enrich_and_skip(monkeypatch):
    seen = {}

    class FakeTavily:
        def search(self, query, **_kw):
            seen["query"] = query
            return {"answer": "A real talk.", "results": [
                {"title": "Source", "url": "https://example.com/a", "content": "The talk is about stories."},
            ]}

    def call(prompt):
        seen["prompt"] = prompt
        return json.dumps({"fact_check": "consistent", "title": "Story turns here", "note": "Matches the source."})

    clips = tavily.enrich_clips(
        [{"title": "Strong beat", "hook": "Why point 9", "audience_fit": {"entities": [{"name": "Paris"}]}}],
        client=FakeTavily(), call=call,
    )
    assert clips[0]["title"] == "Story turns here"
    assert clips[0]["enrichment"]["fact_check"] == "consistent"
    assert clips[0]["enrichment"]["sources"][0]["url"] == "https://example.com/a"
    assert "Paris" in seen["query"]

    pipeline.configure(config.settings.update(ai_provider="heuristic", tavily_enrich=True, tavily_api_key=""))
    transcript, duration = _talk()
    picked = pipeline.select_clips_with_ai(transcript, duration)
    assert picked and all("enrichment" not in c for c in picked)


def test_tavily_search_failure_keeps_the_clip():
    class Down:
        def search(self, query, **_kw):
            raise ClipperError("tavily down")

    original = {"title": "Keep me", "hook": "Why"}
    out = tavily.enrich_clips([original], client=Down(), call=lambda _p: pytest.fail("should not call"))
    assert out == [original]

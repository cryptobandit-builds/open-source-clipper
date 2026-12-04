"""clipper-v2 selection path: candidate pool -> (critic) -> (Qloo audience fit) -> (Tavily) -> policy gate.

Only used when one of the v2 features is switched on (``CLIPPER_PICKER=agentic``,
``CLIPPER_AUDIENCE_FIT=1`` or ``CLIPPER_TAVILY_ENRICH=1``). The original single-pass
and heuristic paths in pipeline.py are untouched, so the golden plan is unaffected.
"""
from __future__ import annotations

from typing import Callable

from . import agentic, audience, llm, tavily
from . import pipeline as P
from .errors import ClipperError, ClipPlanValidationError


def helper_call(settings=None) -> Callable[[str], str] | None:
    """Cheap LLM for side tasks (entity extraction, notes, fact-check); None for the heuristic provider."""
    s = settings or P.S()
    if s.ai_provider == "heuristic":
        return None
    provider = llm.get_provider(settings=s)
    return provider.complete


def candidate_pool(transcript: str, source_duration: float, pool_size: int) -> tuple[list[dict], dict | None]:
    s = P.S()
    if s.picker == "agentic":
        pool, trace = agentic.agentic_pool(transcript, source_duration, pool_size, s)
        P.log(f"Agentic picker: proposer {trace.proposer} -> {trace.proposed} candidates; "
              f"critic {trace.critic or 'n/a'} kept {trace.kept}", "OK")
        return pool, trace.as_dict()
    if s.ai_provider == "heuristic":
        cands = P.heuristic_pick(transcript, source_duration, limit=pool_size)
        mx = max((c.get("score", 0) for c in cands), default=0) or 1
        pool = [dict(c, base_score=round(c.get("score", 0) / mx, 4)) for c in cands]
        return sorted(pool, key=lambda c: (-c["base_score"], c["start"])), None
    cands = agentic.propose(transcript, source_duration, pool_size, llm.get_provider(settings=s))
    n = len(cands)
    return [dict(c, base_score=round(1 - i / max(n, 1), 4)) for i, c in enumerate(cands)], None


def choose(pool: list[dict], limit: int, key: str) -> list[dict]:
    """Greedy best-first, non-overlapping, at most ``limit``; returned in chronological order."""
    chosen: list[dict] = []
    for c in sorted(pool, key=lambda c: (-float(c.get(key, 0.0)), c["start"])):
        if len(chosen) >= limit:
            break
        if all(c["end"] <= k["start"] or c["start"] >= k["end"] for k in chosen):
            chosen.append(c)
    return sorted(chosen, key=lambda c: c["start"])


def select_clips_v2(transcript: str, source_duration: float) -> list[dict]:
    s = P.S()
    _, target_max = P.clip_target_for_duration(source_duration)
    pool_size = target_max * (3 if s.audience_fit else 2)
    P.log(f"Selecting clips (v2: picker={s.picker}, provider={s.ai_provider}, audience_fit={s.audience_fit}, "
          f"tavily={s.tavily_enrich})...", "STEP")
    pool, _trace = candidate_pool(transcript, source_duration, pool_size)
    P.progress("select", 0.5)

    key = "base_score"
    call = helper_call(s)
    if s.audience_fit:
        if not s.qloo_api_key:
            raise ClipperError("Audience fit needs QLOO_API_KEY.")
        pool = audience.score_pool(pool, transcript, settings=s, call=call)
        key = "final_score"
    chosen = choose(pool, target_max, key)
    if s.audience_fit:
        for c in chosen:
            c["audience_fit"]["why"] = audience.why_note(c, call)
    if s.tavily_enrich:
        if s.tavily_api_key:
            chosen = tavily.enrich_clips(chosen, settings=s, call=call)
        else:
            P.log("CLIPPER_TAVILY_ENRICH is on but TAVILY_API_KEY is not set; skipping enrichment", "WARN")
    P.progress("select", 0.9)

    try:
        valid, warnings = P.validate_clip_plan(chosen, source_duration)
    except ClipPlanValidationError as e:
        P.log(f"v2 clip plan failed policy validation:\n{e}", "ERR")
        raise ClipperError("Clip plan failed validation; try again or supply a clips.json manually.") from e
    for w in warnings:
        P.log(w, "WARN")
    P.log(f"Selected {len(valid)} clips.", "OK")
    for i, c in enumerate(valid, 1):
        extra = f" fit={c['audience_fit']['score']:.2f}" if c.get("audience_fit") else ""
        P.log(f"  Clip {i}: '{c.get('title', '?')}' [{c['start']:.1f}s -> {c['end']:.1f}s]{extra}")
    return valid

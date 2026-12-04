"""Two-step agentic clip picker: one model proposes, a second call critiques and re-ranks.

The calls are provider-agnostic. On Nebius Token Factory the defaults are NVIDIA
Nemotron Nano (proposer) and Nemotron Ultra, falling back to Super (critic). GLM
and every other provider play both roles with the single configured model. The
offline heuristic can stand in as the proposer so a critic still has something to judge.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field

from . import config, llm
from .errors import ClipperError, ModelUnavailableError

CRITIC_SYSTEM = (
    "You are a senior short-form video editor and a strict reviewer. You judge candidate clips "
    "proposed by a junior editor. You only answer with JSON."
)

CRITIC_PROMPT = """\
A junior editor proposed the candidate clips below from a longer video. Review each one as \
a standalone short (Shorts/Reels/TikTok) for a general audience.

Score each candidate from 0 to 10 on:
- hook: does the first sentence make people stop scrolling?
- standalone: does it make sense with no surrounding context?
- payoff: does it end on a satisfying beat rather than mid-thought?
Then give an overall score (0-10, not an average if one dimension is fatal), keep=true only if \
you would actually publish it, a one-sentence critique, and an improved title of at most 6 words \
that is accurate to what is said (no clickbait that the clip does not deliver).

Candidates:
{candidates}

Return ONLY this JSON object (no markdown):
{{"reviews": [{{"id": 1, "hook": 0, "standalone": 0, "payoff": 0, "score": 0, "keep": true, \
"critique": "...", "title": "..."}}]}}
"""


@dataclass
class AgentTrace:
    proposer: str
    critic: str | None = None
    proposed: int = 0
    kept: int = 0
    critic_error: str | None = None
    notes: list[str] = field(default_factory=list)

    def as_dict(self) -> dict:
        return {k: v for k, v in self.__dict__.items() if v not in (None, [], "")}


def _window_text(segs: list[dict], start: float, end: float, limit: int = 700) -> str:
    text = " ".join(s["text"] for s in segs if s["end"] > start and s["start"] < end)
    return text if len(text) <= limit else text[: limit - 1] + "…"


def format_candidates(candidates: list[dict], transcript: str) -> str:
    from .pipeline import _parse_transcript_lines

    segs = _parse_transcript_lines(transcript)
    lines = []
    for i, c in enumerate(candidates, 1):
        lines.append(json.dumps({
            "id": i, "start": round(c["start"], 2), "end": round(c["end"], 2),
            "proposed_title": c.get("title", ""), "text": _window_text(segs, c["start"], c["end"]),
        }, ensure_ascii=False))
    return "\n".join(lines)


def parse_reviews(raw: str) -> dict[int, dict]:
    from .pipeline import _extract_json

    try:
        doc = json.loads(_extract_json(raw, prefer="object"))
    except json.JSONDecodeError as e:
        raise ClipperError("critic returned invalid JSON") from e
    items = doc.get("reviews") if isinstance(doc, dict) else doc
    if not isinstance(items, list):
        raise ClipperError("critic JSON has no 'reviews' list")
    out: dict[int, dict] = {}
    for r in items:
        if not isinstance(r, dict):
            continue
        try:
            rid = int(r.get("id"))
            score = float(r.get("score", 0))
        except (TypeError, ValueError):
            continue
        keep = r.get("keep", True)
        out[rid] = {
            "score": max(0.0, min(10.0, score)),
            "keep": keep if isinstance(keep, bool) else str(keep).lower() not in ("false", "no", "0"),
            "critique": str(r.get("critique", "")).strip()[:300],
            "title": str(r.get("title", "")).strip()[:80],
            "dims": {k: r.get(k) for k in ("hook", "standalone", "payoff") if isinstance(r.get(k), (int, float))},
        }
    return out


def critique_and_rerank(candidates: list[dict], transcript: str, critics: list[llm.LLMProvider],
                        trace: AgentTrace) -> list[dict]:
    """Ask the critic to score candidates. Returns them sorted best-first with ``base_score`` in [0, 1].

    Candidates the critic rejects (keep=false) are dropped. If every critic model fails, the
    proposer's order is kept (scores decay with rank) and the failure is recorded in the trace.
    """
    if not candidates:
        return []
    prompt = CRITIC_PROMPT.format(candidates=format_candidates(candidates, transcript))
    try:
        raw, used = llm.complete_with_fallback(critics, prompt, system=CRITIC_SYSTEM, temperature=0.1)
        reviews = parse_reviews(raw)
    except (ClipperError, ModelUnavailableError) as e:
        trace.critic_error = str(e)[:300]
        from .pipeline import log

        log(f"Critic unavailable ({e}); keeping the proposer's ranking", "WARN")
        n = len(candidates)
        return [dict(c, base_score=round(1 - i / max(n, 1), 4)) for i, c in enumerate(candidates)]

    trace.critic = getattr(used, "model", used.name)
    ranked = []
    for i, c in enumerate(candidates, 1):
        r = reviews.get(i)
        clip = dict(c)
        if r is None:
            clip["base_score"] = 0.0
            clip["agent"] = {"proposer": trace.proposer, "critic": trace.critic, "note": "not reviewed"}
        else:
            if not r["keep"]:
                continue
            clip["base_score"] = round(r["score"] / 10.0, 4)
            if r["title"]:
                clip.setdefault("proposed_title", c.get("title", ""))
                clip["title"] = r["title"]
            clip["agent"] = {"proposer": trace.proposer, "critic": trace.critic, "score": r["score"],
                             "critique": r["critique"], **({"dims": r["dims"]} if r["dims"] else {})}
            if r["critique"]:
                clip["reason"] = r["critique"]
        ranked.append(clip)
    ranked.sort(key=lambda c: (-c["base_score"], c["start"]))
    trace.kept = len(ranked)
    return ranked


def proposers_and_critics(s: config.Settings) -> tuple[llm.LLMProvider | None, list[llm.LLMProvider]]:
    """Resolve (proposer, [critic, fallbacks...]) for the configured provider."""
    if s.ai_provider == "heuristic":
        return None, []
    if s.ai_provider == "nebius":
        proposer = llm.nebius_provider(s, role="proposer")
        critics = [llm.nebius_provider(s, role="critic")]
        critics += [llm.nebius_provider(s, role="critic", model=m)
                    for m in s.nebius_critic_fallback_models if m and m != s.nebius_critic_model]
        return proposer, critics
    single = llm.get_provider(settings=s)
    return single, [single]


def propose(transcript: str, source_duration: float, pool_size: int, proposer: llm.LLMProvider | None) -> list[dict]:
    """Proposer pass. Wider than the final plan so the critic (and Qloo) have room to choose."""
    from . import pipeline as P

    if proposer is None:
        return P.heuristic_pick(transcript, source_duration, limit=pool_size)
    lines = transcript.strip().splitlines()
    s = P.S()
    if len(lines) <= s.chunk_size:
        raw = P._ai_clip_pass(transcript, 0, pool_size, call=proposer.complete)
        return P._validate_clip_durations(raw)
    all_raw: list[dict] = []
    step = max(1, s.chunk_size - s.chunk_overlap)
    for start in range(0, len(lines), step):
        all_raw.extend(P._ai_clip_pass("\n".join(lines[start:start + s.chunk_size]), 0, 4, call=proposer.complete))
        if start + s.chunk_size >= len(lines):
            break
    return P._dedupe_clips_by_start(P._validate_clip_durations(all_raw), s.dedup_tolerance_secs)


def agentic_pool(transcript: str, source_duration: float, pool_size: int,
                 settings: config.Settings | None = None) -> tuple[list[dict], AgentTrace]:
    s = settings or config.settings
    proposer, critics = proposers_and_critics(s)
    trace = AgentTrace(proposer=getattr(proposer, "model", None) or "heuristic")
    candidates = propose(transcript, source_duration, pool_size, proposer)
    trace.proposed = len(candidates)
    if not critics:
        trace.notes.append("no critic model for the heuristic provider")
        mx = max((c.get("score", 0) for c in candidates), default=0) or 1
        ranked = sorted(candidates, key=lambda c: (-c.get("score", 0), c["start"]))
        return [dict(c, base_score=round(c.get("score", 0) / mx, 4)) for c in ranked], trace
    return critique_and_rerank(candidates, transcript, critics, trace), trace

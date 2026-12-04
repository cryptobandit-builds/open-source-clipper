"""Audience-fit scoring with Qloo.

1. Extract the people, films, shows, brands, places... mentioned in each candidate clip
   (LLM extraction, or a capitalised-phrase heuristic offline).
2. Resolve each name to a Qloo entity with ``/search``.
3. Ask ``/v2/insights`` how strongly the chosen audience (age / gender / Qloo audience IDs /
   location) over-indexes on those exact entities.
4. Blend that audience score into the clip ranking and write a "why this audience cares" note.

Without a Qloo key this module refuses to run: there is no stand-in for Qloo's taste data.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Callable

from . import config
from .errors import ClipperError
from .qloo import TYPE_HINTS, QlooClient, entity_type

AGE_LABELS = {
    "24_and_younger": "under 25", "25_to_29": "25-29", "30_to_34": "30-34", "35_to_44": "35-44",
    "45_to_54": "45-54", "55_and_older": "55+", "35_and_younger": "35 and under", "36_to_55": "36-55",
}


@dataclass
class Audience:
    age: str = ""
    gender: str = ""
    audience_ids: list[str] = field(default_factory=list)
    location: str = ""

    @classmethod
    def from_settings(cls, s: config.Settings) -> "Audience":
        return cls(age=s.audience_age, gender=s.audience_gender, audience_ids=list(s.audience_ids),
                   location=s.audience_location)

    def is_empty(self) -> bool:
        return not (self.age or self.gender or self.audience_ids or self.location)

    def label(self) -> str:
        who = " ".join(p for p in (AGE_LABELS.get(self.age, self.age), {"male": "men", "female": "women"}.get(
            self.gender, "")) if p) or "viewers"
        if self.audience_ids:
            who += " (" + ", ".join(a.rsplit(":", 1)[-1].replace("_", " ") for a in self.audience_ids[:3]) + ")"
        return f"{who} in {self.location}" if self.location else who

    def signals(self) -> dict:
        """Insights query parameters for this audience (names from the Insights API reference)."""
        out: dict = {}
        if self.age:
            out["signal.demographics.age"] = self.age
        if self.gender:
            out["signal.demographics.gender"] = self.gender
        if self.audience_ids:
            out["signal.demographics.audiences"] = ",".join(self.audience_ids)
        if self.location:
            # Public Insights docs expose location as a filter, not a demographic signal.
            out["filter.location.query"] = self.location
        return out


# ─────────────────────────────────────────────────────────────────────────────
# Entity extraction
# ─────────────────────────────────────────────────────────────────────────────

_STOP = {
    "i", "i'm", "i've", "i'd", "a", "an", "the", "and", "but", "or", "so", "then", "first", "next", "finally",
    "here", "here's", "there", "why", "how", "what", "when", "where", "who", "every", "this", "that", "these",
    "those", "it", "it's", "we", "we're", "you", "you're", "they", "he", "she", "if", "because", "yes", "no",
    "okay", "ok", "well", "now", "today", "also", "just", "my", "our", "your", "their", "let's", "imagine",
    "never", "stop", "after", "before", "once", "great", "thanks", "thank", "hello", "hi", "monday", "tuesday",
    "wednesday", "thursday", "friday", "saturday", "sunday", "january", "february", "march", "april", "may",
    "june", "july", "august", "september", "october", "november", "december", "mr", "mrs", "ms", "dr",
}
_CAP_RE = re.compile(r"[A-Z][\w'’&.-]*(?:\s+(?:of|the|and|de|la|del|von|van|&)?\s*[A-Z][\w'’&.-]*)*")
_QUOTED_RE = re.compile(r"[\"“]([^\"”]{2,60})[\"”]")


def extract_entities_heuristic(text: str, limit: int = 12) -> list[dict]:
    """Capitalised phrases and quoted titles. Noisy on purpose: Qloo ``/search`` is the filter."""
    found: list[str] = [m.group(1).strip() for m in _QUOTED_RE.finditer(text)]
    for m in _CAP_RE.finditer(text):
        phrase = m.group(0).strip(" .'’-")
        words = phrase.split()
        while words and words[0].lower().strip(".,'’") in _STOP:  # sentence-initial filler
            words = words[1:]
        while words and words[-1].lower() in {"of", "the", "and", "de", "la", "&"}:
            words = words[:-1]
        if not words:
            continue
        phrase = " ".join(words)
        if len(words) == 1 and (len(phrase) < 3 or phrase.lower() in _STOP):
            continue
        found.append(phrase)
    seen, out = set(), []
    for name in found:
        k = name.lower()
        if k not in seen:
            seen.add(k)
            out.append({"name": name, "type": None})
    return out[:limit]


EXTRACT_PROMPT = """\
List the specific named cultural entities mentioned in each numbered transcript excerpt: \
people (real, named), artists/bands, movies, TV shows, books, podcasts, video games, brands, \
named places/venues/restaurants, and travel destinations (cities, countries). Skip generic \
nouns and the speaker's own first name unless they are famous.

Excerpts:
{windows}

Return ONLY JSON (no markdown):
{{"clips": [{{"id": 1, "entities": [{{"name": "Exact Name", "type": "person|artist|movie|tv_show|book|podcast|video_game|brand|place|destination"}}]}}]}}
"""


def extract_entities_llm(windows: list[str], call: Callable[[str], str]) -> list[list[dict]]:
    from .pipeline import _extract_json

    text = "\n".join(f"{i}. {w}" for i, w in enumerate(windows, 1))
    doc = json.loads(_extract_json(call(EXTRACT_PROMPT.format(windows=text)), prefer="object"))
    items = doc.get("clips", []) if isinstance(doc, dict) else []
    out: list[list[dict]] = [[] for _ in windows]
    for item in items:
        try:
            idx = int(item.get("id")) - 1
        except (TypeError, ValueError, AttributeError):
            continue
        if not 0 <= idx < len(windows):
            continue
        for e in item.get("entities") or []:
            if isinstance(e, dict) and str(e.get("name", "")).strip():
                out[idx].append({"name": str(e["name"]).strip()[:80], "type": str(e.get("type") or "").lower() or None})
    return out


# ─────────────────────────────────────────────────────────────────────────────
# Resolution + scoring
# ─────────────────────────────────────────────────────────────────────────────

def _name_match(query: str, found: str) -> bool:
    q, f = query.lower().strip(), (found or "").lower().strip()
    if not f:
        return False
    if q == f or q in f or f in q:
        return True
    qt, ft = set(re.findall(r"\w+", q)), set(re.findall(r"\w+", f))
    return bool(qt) and len(qt & ft) / len(qt) >= 0.6


def resolve(name: str, type_hint: str | None, client: QlooClient) -> dict | None:
    urn = TYPE_HINTS.get(type_hint or "")
    try:
        results = client.search(name, types=[urn] if urn else None, take=3)
    except ClipperError:
        return None
    for e in results:
        t = entity_type(e)
        if t and _name_match(name, e.get("name", "")) and (e.get("entity_id") or e.get("id")):
            hit = {"name": e.get("name") or name, "mention": name, "type": t,
                   "id": str(e.get("entity_id") or e.get("id")), "tags": _tag_names(name, client)}
            return hit
    return None


def _tag_names(name: str, client: QlooClient, limit: int = 3) -> list[str]:
    """Best-effort ``/v2/tags`` lookup. A tags failure must not drop the entity."""
    try:
        found = client.tags(name, take=limit)
    except ClipperError:
        return []
    labels: list[str] = []
    for tag in found:
        label = str(tag.get("name") or tag.get("tag") or "").strip()
        if label and label.lower() not in {x.lower() for x in labels}:
            labels.append(label[:60])
        if len(labels) >= limit:
            break
    return labels


def score_pool(pool: list[dict], transcript: str, *, settings: config.Settings | None = None,
               client: QlooClient | None = None, call: Callable[[str], str] | None = None) -> list[dict]:
    """Return the pool with ``audience_fit`` attached and ``final_score`` blended, best first."""
    from .pipeline import _parse_transcript_lines, log

    s = settings or config.settings
    audience = Audience.from_settings(s)
    if audience.is_empty():
        raise ClipperError("Audience fit needs at least one audience signal (age, gender, audience or location).")
    client = client or QlooClient(s.qloo_api_key, s.qloo_base_url, cache_dir=s.qloo_cache_dir)
    segs = _parse_transcript_lines(transcript)
    windows = [" ".join(x["text"] for x in segs if x["end"] > c["start"] and x["start"] < c["end"]) for c in pool]

    mode = s.entity_extractor
    if mode == "auto":
        mode = "llm" if call else "heuristic"
    per_clip: list[list[dict]]
    if mode == "llm" and call:
        try:
            per_clip = extract_entities_llm(windows, call)
        except Exception as e:
            log(f"LLM entity extraction failed ({e}); using the heuristic extractor", "WARN")
            per_clip = [extract_entities_heuristic(w) for w in windows]
    else:
        per_clip = [extract_entities_heuristic(w) for w in windows]

    resolved_cache: dict[str, dict | None] = {}
    clip_entities: list[list[dict]] = []
    for mentions in per_clip:
        ents = []
        for m in mentions:
            key = m["name"].lower()
            if key not in resolved_cache:
                resolved_cache[key] = resolve(m["name"], m.get("type"), client)
            r = resolved_cache[key]
            if r and all(r["id"] != e["id"] for e in ents):
                ents.append(r)
        clip_entities.append(ents)

    by_type: dict[str, set[str]] = {}
    for ents in clip_entities:
        for e in ents:
            by_type.setdefault(e["type"], set()).add(e["id"])
    affinity: dict[str, float] = {}
    signals = audience.signals()
    for t, ids in sorted(by_type.items()):
        try:
            affinity.update(client.affinities(sorted(ids), t, signals))
        except ClipperError as e:
            log(f"Qloo insights failed for {t}: {e}", "WARN")
    log(f"Qloo: {sum(len(v) for v in by_type.values())} entities across {len(by_type)} types "
        f"({client.calls} API calls, {client.cache_hits} cache hits)")

    w = s.audience_weight
    out = []
    for clip, ents in zip(pool, clip_entities):
        scored = [dict(name=e["name"], type=e["type"].rsplit(":", 1)[-1],
                       affinity=round(affinity.get(e["id"], 0.0), 4), tags=list(e.get("tags") or []))
                  for e in ents]
        scored.sort(key=lambda e: -e["affinity"])
        affs = [e["affinity"] for e in scored]
        aud = round(0.7 * max(affs) + 0.3 * sum(affs) / len(affs), 4) if affs else 0.0
        c = dict(clip)
        c["audience_fit"] = {"audience": audience.label(), "score": aud, "entities": scored[:6]}
        c["final_score"] = round((1 - w) * float(c.get("base_score", 0.0)) + w * aud, 4)
        out.append(c)
    out.sort(key=lambda c: (-c["final_score"], c["start"]))
    return out


WHY_PROMPT = """\
Write ONE or TWO short sentences explaining why {audience} would care about this video clip, \
based only on the taste data below (Qloo affinity 0-1: how strongly this audience over-indexes \
on each thing mentioned). Be specific and concrete; no hype words; do not invent facts.

Clip title: {title}
Opening line: {hook}
Mentioned entities and audience affinity: {entities}
Overall audience-fit score: {score}
"""


def why_note(clip: dict, call: Callable[[str], str] | None = None) -> str:
    fit = clip.get("audience_fit") or {}
    ents = [e for e in fit.get("entities", []) if e.get("affinity", 0) > 0]
    audience = fit.get("audience", "this audience")
    if call and ents:
        try:
            text = call(WHY_PROMPT.format(
                audience=audience, title=clip.get("title", ""), hook=clip.get("hook", ""),
                entities=", ".join(f"{e['name']} ({e['type']}, {e['affinity']:.2f})" for e in ents),
                score=fit.get("score", 0))).strip().strip('"')
            if text:
                return text[:400]
        except Exception:
            pass
    if not ents:
        return (f"No references in this clip that Qloo links to {audience}; it is here on overall "
                "clip quality, not audience fit.")
    top = ents[:2]
    names = " and ".join(f"{e['name']} ({e['affinity']:.2f})" for e in top)
    note = f"Mentions {names}, which Qloo's taste data ranks highly for {audience}."
    tags = [t for e in top for t in (e.get("tags") or [])][:2]
    if tags:
        note += " Qloo tags it with " + " and ".join(tags) + "."
    return note

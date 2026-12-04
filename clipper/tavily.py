"""Optional Tavily web search to fact-check and enrich clip titles.

Only runs when ``CLIPPER_TAVILY_ENRICH=1`` and ``TAVILY_API_KEY`` is set. The
query is built from the clip title and hook, so a short slice of the transcript
is sent to Tavily; failures never break the pipeline.
"""
from __future__ import annotations

import json
from typing import Callable

from . import config, http
from .errors import ClipperError

ENRICH_PROMPT = """\
You are fact-checking the title of a short video clip using web search snippets.

Clip title: {title}
What is said in the clip (opening line): {hook}

Web search results:
{snippets}

Return ONLY a JSON object (no markdown):
{{"fact_check": "consistent" | "unverified" | "contradicted",
  "title": "accurate, punchy title of at most 6 words (keep the original if it is fine)",
  "note": "one sentence of useful context a viewer would want, citing nothing you did not see above"}}
"""


class TavilyClient:
    def __init__(self, api_key: str, base_url: str = "https://api.tavily.com", http_fn: Callable[..., dict] | None = None):
        if not api_key:
            raise ClipperError("TAVILY_API_KEY is not set.")
        self.api_key, self.base_url = api_key, base_url.rstrip("/")
        self._http = http_fn or http.request_json

    def search(self, query: str, *, max_results: int = 3) -> dict:
        return self._http("POST", f"{self.base_url}/search",
                          headers={"Authorization": f"Bearer {self.api_key}"},
                          body={"query": query[:400], "max_results": max_results, "search_depth": "basic",
                                "include_answer": True, "topic": "general"},
                          timeout=30, retries=1)


def build_query(clip: dict) -> str:
    title = str(clip.get("title", "")).strip()
    hook = str(clip.get("hook", "")).strip()
    entities = [e["name"] for e in (clip.get("audience_fit") or {}).get("entities", []) if e.get("name")]
    parts = [title, hook] + entities[:3]
    return " ".join(p for p in parts if p)[:400]


def enrich_clips(clips: list[dict], *, settings: config.Settings | None = None,
                 client: TavilyClient | None = None, call: Callable[[str], str] | None = None) -> list[dict]:
    """Attach ``enrichment`` (sources, fact-check verdict, note) and possibly a corrected title."""
    from .pipeline import _extract_json, log

    s = settings or config.settings
    client = client or TavilyClient(s.tavily_api_key, s.tavily_base_url)
    out = []
    for clip in clips:
        clip = dict(clip)
        query = build_query(clip)
        try:
            resp = client.search(query)
        except ClipperError as e:
            log(f"Tavily search failed for '{clip.get('title')}': {e}", "WARN")
            out.append(clip)
            continue
        results = [r for r in (resp.get("results") or []) if isinstance(r, dict)][:3]
        sources = [{"title": str(r.get("title", ""))[:120], "url": r.get("url", "")} for r in results if r.get("url")]
        enrichment = {"provider": "tavily", "query": query, "sources": sources}
        if resp.get("answer"):
            enrichment["answer"] = str(resp["answer"])[:400]
        if call and results:
            snippets = "\n".join(f"- {r.get('title', '')}: {str(r.get('content', ''))[:400]}" for r in results)
            try:
                verdict = json.loads(_extract_json(call(ENRICH_PROMPT.format(
                    title=clip.get("title", ""), hook=clip.get("hook", ""), snippets=snippets)), prefer="object"))
            except Exception as e:  # LLM or JSON failure: keep the sources, skip the verdict
                log(f"Title fact-check skipped for '{clip.get('title')}': {e}", "WARN")
                verdict = {}
            if isinstance(verdict, dict):
                fc = str(verdict.get("fact_check", "")).lower()
                if fc in ("consistent", "unverified", "contradicted"):
                    enrichment["fact_check"] = fc
                if verdict.get("note"):
                    enrichment["note"] = str(verdict["note"])[:300]
                new_title = str(verdict.get("title", "")).strip()
                if new_title and new_title != clip.get("title") and len(new_title.split()) <= 8:
                    enrichment["original_title"] = clip.get("title", "")
                    clip["title"] = new_title[:80]
        clip["enrichment"] = enrichment
        out.append(clip)
    return out

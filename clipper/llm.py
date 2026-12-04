"""Pluggable LLM provider layer.

Every clip-picking / caption / critique call goes through :func:`complete`,
which resolves a provider by name from a small registry. Built-ins:

- ``glm``      OpenAI-compatible GLM (optional; Ollama stays the default)
- ``ollama``   local Ollama server (streaming, with timeouts)
- ``claude``   Anthropic Messages API (``anthropic`` package)
- ``gemini``   Google Generative Language REST API
- ``nebius``   Nebius Token Factory (OpenAI-compatible) serving NVIDIA Nemotron
- ``openai``   any other OpenAI-compatible ``/chat/completions`` endpoint
- ``heuristic`` no model at all (callers must not ask it to complete text)

Add a provider with :func:`register_provider` without touching the pipeline.
"""
from __future__ import annotations

import json
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from typing import Callable, Protocol

from . import config, http
from .errors import ClipperError, HTTPRequestError, ModelUnavailableError

CompleteFn = Callable[[str], str]


def _log(msg: str, level: str = "INFO") -> None:
    from .pipeline import log  # late import: pipeline imports this module

    log(msg, level)


class LLMProvider(Protocol):
    name: str
    model: str

    def complete(self, prompt: str, *, system: str | None = None, temperature: float = 0.3,
                 max_tokens: int | None = None) -> str: ...


# ─────────────────────────────────────────────────────────────────────────────
# OpenAI-compatible (Nebius Token Factory, generic)
# ─────────────────────────────────────────────────────────────────────────────

_THINK_RE = re.compile(r"<think>.*?</think>", re.DOTALL | re.IGNORECASE)
_MODEL_ERROR_HINTS = ("model not found", "does not exist", "unknown model", "model_not_found",
                      "no such model", "invalid model", "not available in")


def normalize_base_url(url: str) -> str:
    """``https://host`` and ``https://host/`` -> ``https://host/v1``; keep explicit paths."""
    url = (url or "").strip().rstrip("/")
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme and parsed.netloc and parsed.path in ("", "/"):
        return url + "/v1"
    return url


def strip_reasoning(text: str) -> str:
    """Drop ``<think>...</think>`` blocks some reasoning models put in ``content``."""
    text = _THINK_RE.sub("", text or "")
    if "</think>" in text.lower():  # unterminated opening tag: keep what follows the close
        text = re.split(r"</think>", text, flags=re.IGNORECASE)[-1]
    return text.strip()


@dataclass
class OpenAICompatProvider:
    name: str
    base_url: str
    api_key: str
    model: str
    extra_body: dict = field(default_factory=dict)
    max_tokens: int = 2048
    timeout: float = 600.0
    http_fn: Callable[..., dict] | None = None

    def chat(self, messages: list[dict], *, temperature: float = 0.3, max_tokens: int | None = None) -> dict:
        if not self.api_key:
            raise ClipperError(f"{self.name}: API key is not set.")
        if not self.model:
            raise ClipperError(f"{self.name}: no model configured.")
        body = {"model": self.model, "messages": messages, "temperature": temperature,
                "max_tokens": max_tokens or self.max_tokens}
        body.update(self.extra_body)
        fn = self.http_fn or http.request_json
        try:
            return fn("POST", f"{normalize_base_url(self.base_url)}/chat/completions",
                      headers={"Authorization": f"Bearer {self.api_key}"}, body=body, timeout=self.timeout)
        except HTTPRequestError as e:
            low = (e.body or "").lower()
            if e.status == 404 or (e.status in (400, 403, 422) and any(h in low for h in _MODEL_ERROR_HINTS)):
                raise ModelUnavailableError(f"{self.name}: model {self.model!r} unavailable at "
                                            f"{normalize_base_url(self.base_url)} ({e})",
                                            status=e.status, body=e.body, url=e.url) from e
            raise ClipperError(f"{self.name} request failed: {e}") from e

    def complete(self, prompt: str, *, system: str | None = None, temperature: float = 0.3,
                 max_tokens: int | None = None) -> str:
        messages = ([{"role": "system", "content": system}] if system else []) + [
            {"role": "user", "content": prompt}]
        data = self.chat(messages, temperature=temperature, max_tokens=max_tokens)
        try:
            msg = data["choices"][0]["message"]
        except (KeyError, IndexError, TypeError) as e:
            raise ClipperError(f"{self.name}: unexpected response shape: {str(data)[:300]}") from e
        content = msg.get("content")
        if isinstance(content, list):  # content-part arrays
            content = "".join(p.get("text", "") for p in content if isinstance(p, dict))
        text = strip_reasoning(content or "")
        if not text:
            finish = data["choices"][0].get("finish_reason")
            if finish == "length" and self.name == "nebius":
                hint = " (output ran out of tokens while reasoning; raise NEBIUS_MAX_TOKENS)"
            elif finish == "length":
                hint = " (output ran out of tokens; raise the provider max_tokens)"
            else:
                hint = ""
            raise ClipperError(f"{self.name}: model {self.model!r} returned no answer text{hint}")
        usage = data.get("usage") or {}
        if usage:
            _log(f"{self.name}/{self.model}: {usage.get('prompt_tokens', '?')} in / "
                 f"{usage.get('completion_tokens', '?')} out tokens")
        return text


def _extra_body(raw: str) -> dict:
    if not raw:
        return {}
    try:
        val = json.loads(raw)
    except json.JSONDecodeError as e:
        raise ClipperError("NEBIUS_EXTRA_BODY must be a JSON object") from e
    if not isinstance(val, dict):
        raise ClipperError("NEBIUS_EXTRA_BODY must be a JSON object")
    return val


# ─────────────────────────────────────────────────────────────────────────────
# GLM (OpenAI-compatible)
# Thinking stays off by omitting every thinking/reasoning flag. Short prompts
# are non-streaming with a small max_tokens; long prompts stream. At most two
# requests are in flight, and timeouts / 5xx / slow replies are retried.
# ─────────────────────────────────────────────────────────────────────────────

_THINKING_KEYS = ("thinking", "reasoning", "reasoning_effort", "enable_thinking", "chat_template_kwargs")
_GLM_GATE = threading.BoundedSemaphore(2)
GLM_STREAM_AFTER_CHARS = 4000
GLM_SHORT_TOKENS = 512
GLM_TOKEN_CEILING = 2048


def normalize_glm_base(url: str) -> str:
    """``https://host`` -> ``https://host/api/v1``; keep an explicit path."""
    url = (url or "").strip().rstrip("/")
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme and parsed.netloc and parsed.path in ("", "/"):
        return url + "/api/v1"
    return url


def _message_chars(messages: list[dict]) -> int:
    total = 0
    for message in messages:
        content = message.get("content") or ""
        if isinstance(content, list):
            content = "".join(part.get("text", "") for part in content if isinstance(part, dict))
        total += len(str(content))
    return total


def assemble_chat_sse(text: str) -> dict:
    """Fold an OpenAI ``text/event-stream`` body into one chat-completion dict."""
    parts: list[str] = []
    finish = None
    usage = None
    for raw in text.splitlines():
        line = raw.strip()
        if not line.startswith("data:"):
            continue
        payload = line[5:].strip()
        if payload == "[DONE]":
            break
        if not payload:
            continue
        try:
            chunk = json.loads(payload)
        except json.JSONDecodeError:
            continue
        choices = chunk.get("choices") or [{}]
        choice = choices[0] if choices else {}
        delta = choice.get("delta") or {}
        content = delta.get("content")
        if content is None and isinstance(choice.get("message"), dict):
            content = choice["message"].get("content")
        if isinstance(content, str) and content:
            parts.append(content)
        if choice.get("finish_reason"):
            finish = choice["finish_reason"]
        if chunk.get("usage"):
            usage = chunk["usage"]
    out = {"choices": [{"message": {"role": "assistant", "content": "".join(parts)},
                        "finish_reason": finish or "stop"}]}
    if usage:
        out["usage"] = usage
    return out


def _post_stream(url: str, headers: dict, body: dict, timeout: float) -> dict:
    """POST a streaming chat completion and return it in the non-stream shape."""
    data = json.dumps(body).encode("utf-8")
    hdrs = {"Accept": "text/event-stream", "Content-Type": "application/json",
            "User-Agent": "open-source-clipper/2", **headers}
    req = urllib.request.Request(url, data=data, headers=hdrs, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        text = ""
        try:
            text = e.read().decode("utf-8", "replace")[:2000]
        except Exception:
            pass
        host = urllib.parse.urlparse(url).netloc
        raise HTTPRequestError(f"HTTP {e.code} from {host}: {text[:300]}",
                               status=e.code, body=text, url=url.split("?", 1)[0]) from e
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        host = urllib.parse.urlparse(url).netloc
        raise HTTPRequestError(f"Network error calling {host}: {e}", url=url.split("?", 1)[0]) from e
    stripped = raw.strip()
    host = urllib.parse.urlparse(url).netloc
    safe_url = url.split("?", 1)[0]
    if stripped.startswith("{"):
        try:
            parsed = json.loads(stripped)
        except json.JSONDecodeError as e:
            raise HTTPRequestError(f"Non-JSON response from {host}", url=safe_url) from e
        if not isinstance(parsed, dict):
            raise HTTPRequestError(f"Unexpected response from {host}", url=safe_url)
        return parsed
    return assemble_chat_sse(raw)


def _retryable_http(err: HTTPRequestError) -> bool:
    return err.status is None or err.status in http.RETRY_STATUSES or err.status >= 500 or err.status == 408


@dataclass
class GLMProvider(OpenAICompatProvider):
    """OpenAI-compatible GLM client. Shares one process-wide semaphore of two in-flight calls."""

    timeout: float = 90.0
    slow_seconds: float = 45.0
    retries: int = 2
    stream_after_chars: int = GLM_STREAM_AFTER_CHARS

    def api_root(self) -> str:
        return normalize_glm_base(self.base_url)

    def _budget(self, messages: list[dict], requested: int | None) -> tuple[bool, int]:
        streaming = _message_chars(messages) > self.stream_after_chars
        cap = min(self.max_tokens, GLM_TOKEN_CEILING)
        if not streaming:
            cap = min(cap, GLM_SHORT_TOKENS)
        if requested:
            cap = min(int(requested), cap)
        return streaming, max(1, cap)

    def _dispatch(self, body: dict) -> dict:
        url = f"{self.api_root()}/chat/completions"
        headers = {"Authorization": f"Bearer {self.api_key}"}
        if self.http_fn:
            return self.http_fn("POST", url, headers=headers, body=body, timeout=self.timeout, retries=0)
        if body.get("stream"):
            return _post_stream(url, headers, body, self.timeout)
        return http.request_json("POST", url, headers=headers, body=body, timeout=self.timeout, retries=0)

    def chat(self, messages: list[dict], *, temperature: float = 0.3, max_tokens: int | None = None) -> dict:
        if not self.api_key:
            raise ClipperError(f"{self.name}: API key is not set.")
        if not self.model:
            raise ClipperError(f"{self.name}: no model configured.")
        streaming, budget = self._budget(messages, max_tokens)
        body = {"model": self.model, "messages": messages, "temperature": temperature,
                "max_tokens": budget, "stream": streaming}
        if self.extra_body:
            body.update(self.extra_body)
        for key in _THINKING_KEYS:
            body.pop(key, None)
        attempt = 0
        while True:
            with _GLM_GATE:
                started = time.monotonic()
                err: HTTPRequestError | None = None
                data: dict | None = None
                try:
                    data = self._dispatch(body)
                except HTTPRequestError as e:
                    err = e
                elapsed = time.monotonic() - started
            if err is None and elapsed <= self.slow_seconds:
                return data or {}
            if err is not None and not _retryable_http(err):
                self._raise_http(err)
            if attempt >= self.retries:
                if err is not None:
                    self._raise_http(err)
                return data or {}
            attempt += 1
            http._sleep(min(8.0, 2 ** (attempt - 1)))

    def _raise_http(self, err: HTTPRequestError) -> None:
        low = (err.body or "").lower()
        if err.status == 404 or (err.status in (400, 403, 422) and any(h in low for h in _MODEL_ERROR_HINTS)):
            raise ModelUnavailableError(
                f"{self.name}: model {self.model!r} unavailable at {self.api_root()} ({err})",
                status=err.status, body=err.body, url=err.url) from err
        raise ClipperError(f"{self.name} request failed: {err}") from err


def glm_provider(s: config.Settings) -> GLMProvider:
    return GLMProvider(name="glm", base_url=s.glm_base_url, api_key=s.glm_api_key,
                       model=s.glm_model, max_tokens=s.glm_max_tokens)


def nebius_provider(s: config.Settings, *, role: str = "default", model: str | None = None) -> OpenAICompatProvider:
    """Nebius Token Factory client for a role: ``default`` | ``proposer`` | ``critic``."""
    base = s.nebius_base_url
    if role == "critic":
        model = model or s.nebius_critic_model
        base = s.nebius_critic_base_url or base
    elif role == "proposer":
        model = model or s.nebius_proposer_model or s.nebius_model
    else:
        model = model or s.nebius_model
    return OpenAICompatProvider(name="nebius", base_url=base, api_key=s.nebius_api_key, model=model,
                                extra_body=_extra_body(s.nebius_extra_body), max_tokens=s.nebius_max_tokens)


# ─────────────────────────────────────────────────────────────────────────────
# Ollama / Claude / Gemini (moved from pipeline.py, behaviour unchanged)
# ─────────────────────────────────────────────────────────────────────────────

@dataclass
class OllamaProvider:
    host: str
    model: str
    name: str = "ollama"

    def complete(self, prompt: str, *, system: str | None = None, temperature: float = 0.3,
                 max_tokens: int | None = None) -> str:
        """Stream from a local Ollama server with wall-clock / first-token / inactivity timeouts."""
        wall_clock_s, first_token_s, inactivity_s = 1500, 900, 60
        payload = {"model": self.model, "prompt": prompt, "stream": True, "options": {"temperature": temperature}}
        if system:
            payload["system"] = system
        req = urllib.request.Request(
            f"{self.host}/api/generate", data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"}, method="POST",
        )
        try:
            resp = urllib.request.urlopen(req, timeout=first_token_s + 60)
            start_ts = last_ts = time.monotonic()
            chunks: list[str] = []
            count = 0
            for raw_line in resp:
                now = time.monotonic()
                if now - start_ts > wall_clock_s:
                    resp.close()
                    raise RuntimeError(f"Ollama wall-clock timeout after {now - start_ts:.0f}s")
                if count == 0 and now - start_ts > first_token_s:
                    resp.close()
                    raise RuntimeError(f"Ollama first-token timeout after {now - start_ts:.0f}s")
                if count and now - last_ts > inactivity_s:
                    resp.close()
                    raise RuntimeError(f"Ollama inactivity timeout after {now - last_ts:.0f}s")
                line = raw_line.decode("utf-8").strip()
                if not line:
                    continue
                try:
                    chunk = json.loads(line)
                except json.JSONDecodeError:
                    continue
                token = chunk.get("response", "")
                if token:
                    chunks.append(token)
                    count += 1
                    last_ts = now
                if chunk.get("done", False):
                    break
            resp.close()
            text = "".join(chunks)
            _log(f"Ollama responded ({count} tokens, {len(text)} chars)", "OK")
            return text
        except Exception as e:
            raise ClipperError(
                f"Ollama request failed: {e}\nIs Ollama running (`ollama serve`) and is the model pulled "
                f"(`ollama pull {self.model}`)?"
            ) from e


@dataclass
class ClaudeProvider:
    api_key: str
    model: str
    name: str = "claude"

    def complete(self, prompt: str, *, system: str | None = None, temperature: float = 0.3,
                 max_tokens: int | None = None) -> str:
        if not self.api_key:
            raise ClipperError("ANTHROPIC_API_KEY is not set.")
        try:
            import anthropic
        except ImportError as e:
            raise ClipperError("anthropic package not installed. Run: pip install anthropic") from e
        client = anthropic.Anthropic(api_key=self.api_key)
        kwargs = {"system": system} if system else {}
        message = client.messages.create(
            model=self.model, max_tokens=max_tokens or 2048,
            messages=[{"role": "user", "content": prompt}], **kwargs,
        )
        return message.content[0].text


@dataclass
class GeminiProvider:
    api_key: str
    model: str
    name: str = "gemini"

    def complete(self, prompt: str, *, system: str | None = None, temperature: float = 0.3,
                 max_tokens: int | None = None) -> str:
        if not self.api_key:
            raise ClipperError("GEMINI_API_KEY is not set.")
        endpoint = f"https://generativelanguage.googleapis.com/v1beta/models/{self.model}:generateContent"
        payload: dict = {"contents": [{"parts": [{"text": prompt}]}], "generationConfig": {"temperature": temperature}}
        if system:
            payload["systemInstruction"] = {"parts": [{"text": system}]}
        req = urllib.request.Request(
            endpoint, data=json.dumps(payload).encode("utf-8"), method="POST",
            headers={"Content-Type": "application/json", "x-goog-api-key": self.api_key},
        )
        try:
            with urllib.request.urlopen(req, timeout=600) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                return data["candidates"][0]["content"]["parts"][0]["text"]
        except Exception as e:
            raise ClipperError(f"Gemini request failed: {e}") from e


@dataclass
class HeuristicProvider:
    name: str = "heuristic"
    model: str = "heuristic"

    def complete(self, prompt: str, **_kwargs) -> str:
        raise ClipperError("The heuristic picker does not call an AI model.")


# ─────────────────────────────────────────────────────────────────────────────
# Registry
# ─────────────────────────────────────────────────────────────────────────────

ProviderFactory = Callable[[config.Settings], LLMProvider]

_REGISTRY: dict[str, ProviderFactory] = {
    "glm": lambda s: glm_provider(s),
    "ollama": lambda s: OllamaProvider(host=s.ollama_host, model=s.ollama_model),
    "claude": lambda s: ClaudeProvider(api_key=s.claude_api_key, model=s.claude_model),
    "gemini": lambda s: GeminiProvider(api_key=s.gemini_api_key, model=s.gemini_model),
    "nebius": lambda s: nebius_provider(s),
    "openai": lambda s: OpenAICompatProvider(name="openai", base_url=s.openai_base_url,
                                             api_key=s.openai_api_key, model=s.openai_model),
    "heuristic": lambda s: HeuristicProvider(),
}


def register_provider(name: str, factory: ProviderFactory) -> None:
    """Add or replace a provider. Also add the name to ``config.PROVIDER_NAMES`` validation."""
    _REGISTRY[name] = factory
    if name not in config.PROVIDER_NAMES:
        config.PROVIDER_NAMES = (*config.PROVIDER_NAMES, name)


def provider_names() -> list[str]:
    return list(_REGISTRY)


def get_provider(name: str | None = None, settings: config.Settings | None = None) -> LLMProvider:
    s = settings or config.settings
    name = name or s.ai_provider
    if name == "auto":
        name = "glm" if s.has_key_for("glm") else "heuristic"
    try:
        factory = _REGISTRY[name]
    except KeyError:
        raise ValueError(f"Unknown AI provider: {name!r}") from None
    return factory(s)


def complete(prompt: str, *, provider: str | None = None, system: str | None = None,
             temperature: float = 0.3) -> str:
    return get_provider(provider).complete(prompt, system=system, temperature=temperature)


def model_label(settings: config.Settings | None = None) -> str:
    s = settings or config.settings
    try:
        return getattr(get_provider(settings=s), "model", s.ai_provider) or s.ai_provider
    except Exception:
        return s.ai_provider


def complete_with_fallback(providers: list[LLMProvider], prompt: str, *, system: str | None = None,
                           temperature: float = 0.2) -> tuple[str, LLMProvider]:
    """Try providers in order, moving on only when a model is unavailable (404 / unknown model)."""
    last: Exception | None = None
    for p in providers:
        try:
            return p.complete(prompt, system=system, temperature=temperature), p
        except ModelUnavailableError as e:
            _log(f"{e} - trying the next model", "WARN")
            last = e
    raise last or ClipperError("no providers configured")

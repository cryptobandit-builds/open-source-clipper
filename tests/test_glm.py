"""GLM client rules. No network."""
import io
import json
import threading
import urllib.error

import pytest

from clipper import config, http, llm
from clipper.errors import ClipperError, HTTPRequestError, ModelUnavailableError


class FakeHTTP:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def __call__(self, method, url, **kw):
        self.calls.append({"method": method, "url": url, **kw})
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


def chat(content, finish="stop"):
    return {"choices": [{"message": {"role": "assistant", "content": content}, "finish_reason": finish}],
            "usage": {"prompt_tokens": 3, "completion_tokens": 2}}


_GLM_BASE = "https://glm.example.com/api/v1"


def provider(fake, **kw):
    fields = {"glm_api_key": "sk-test", "glm_base_url": _GLM_BASE}
    fields.update(kw)
    made = llm.glm_provider(config.Settings(**fields))
    made.http_fn = fake
    return made


def test_normalize_glm_base():
    assert llm.normalize_glm_base("https://glm.example.com") == "https://glm.example.com/api/v1"
    assert llm.normalize_glm_base("https://glm.example.com/api/v1/") == "https://glm.example.com/api/v1"
    assert llm.normalize_glm_base("https://glm.example.com/api/v1") == "https://glm.example.com/api/v1"


def test_short_call_is_non_streaming_and_omits_thinking():
    fake = FakeHTTP([chat("hello")])
    made = provider(fake)
    made.extra_body = {"thinking": {"type": "enabled"},
                       "chat_template_kwargs": {"enable_thinking": True},
                       "top_p": 0.9}
    out = made.complete("hi", system="sys")
    assert out == "hello"
    call = fake.calls[0]
    assert call["url"] == _GLM_BASE + "/chat/completions"
    assert call["headers"] == {"Authorization": "Bearer sk-test"}
    body = call["body"]
    assert body["stream"] is False
    assert body["model"] == "GLM-5.3-Flash-EXL3"
    assert body["max_tokens"] <= llm.GLM_SHORT_TOKENS
    assert body["top_p"] == 0.9
    for key in llm._THINKING_KEYS:
        assert key not in body
    assert body["messages"][0]["role"] == "system"


def test_long_call_streams_with_modest_cap():
    fake = FakeHTTP([chat("long-ok")])
    prompt = "word " * 1200  # well over GLM_STREAM_AFTER_CHARS
    assert provider(fake).complete(prompt) == "long-ok"
    body = fake.calls[0]["body"]
    assert body["stream"] is True
    assert body["max_tokens"] == 1024
    assert body["max_tokens"] <= llm.GLM_TOKEN_CEILING


def test_retries_timeout_and_5xx_then_succeeds(monkeypatch):
    monkeypatch.setattr(http, "_sleep", lambda _s: None)
    fake = FakeHTTP([
        HTTPRequestError("timeout", status=None),
        HTTPRequestError("busy", status=503, body="unavailable"),
        chat("recovered"),
    ])
    assert provider(fake).complete("hi") == "recovered"
    assert len(fake.calls) == 3


def test_slow_response_is_retried(monkeypatch):
    monkeypatch.setattr(http, "_sleep", lambda _s: None)
    fake = FakeHTTP([chat("slow"), chat("fast")])
    made = provider(fake)
    made.slow_seconds = -1  # any finished call counts as slow until the last attempt
    made.retries = 1
    assert made.complete("hi") == "fast"
    assert len(fake.calls) == 2


def test_client_error_is_not_retried(monkeypatch):
    monkeypatch.setattr(http, "_sleep", lambda _s: None)
    fake = FakeHTTP([HTTPRequestError("bad", status=400, body="nope")])
    with pytest.raises(ClipperError):
        provider(fake).complete("hi")
    assert len(fake.calls) == 1


def test_unknown_model_is_model_unavailable():
    fake = FakeHTTP([HTTPRequestError("missing", status=404, body="model not found")])
    with pytest.raises(ModelUnavailableError):
        provider(fake).complete("hi")


def test_concurrency_is_capped_at_two():
    state = {"in_flight": 0, "max": 0}
    lock = threading.Lock()

    def http_fn(method, url, **kw):
        with lock:
            state["in_flight"] += 1
            state["max"] = max(state["max"], state["in_flight"])
        try:
            threading.Event().wait(0.05)
            return chat("ok")
        finally:
            with lock:
                state["in_flight"] -= 1

    made = provider(FakeHTTP([]))
    made.http_fn = http_fn
    threads = [threading.Thread(target=made.complete, args=("hi",)) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=5)
        assert not thread.is_alive()
    assert state["max"] == 2


def test_assemble_sse_and_post_stream(monkeypatch):
    sse = "\n".join([
        'data: {"choices":[{"delta":{"content":"Hel"},"finish_reason":null}]}',
        'data: {"choices":[{"delta":{"content":"lo"},"finish_reason":"stop"}]}',
        "data: [DONE]",
        "",
    ])
    assert llm.assemble_chat_sse(sse)["choices"][0]["message"]["content"] == "Hello"

    class Resp(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    def fake_urlopen(req, timeout):
        assert req.get_header("Authorization") == "Bearer sk-test"
        assert json.loads(req.data.decode())["stream"] is True
        return Resp(sse.encode())

    monkeypatch.setattr(llm.urllib.request, "urlopen", fake_urlopen)
    made = llm.glm_provider(config.Settings(glm_api_key="sk-test", glm_base_url=_GLM_BASE))
    made.stream_after_chars = 1  # force the streaming HTTP path
    assert made.complete("a long enough prompt " * 5) == "Hello"


def test_stream_http_error_retries(monkeypatch):
    monkeypatch.setattr(http, "_sleep", lambda _s: None)

    class Resp(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    calls = {"n": 0}

    def fake_urlopen(req, timeout):
        calls["n"] += 1
        if calls["n"] == 1:
            raise urllib.error.HTTPError(req.full_url, 502, "bad gateway", {}, io.BytesIO(b"down"))
        body = json.dumps(chat("via-json")).encode()
        return Resp(body)

    monkeypatch.setattr(llm.urllib.request, "urlopen", fake_urlopen)
    made = llm.glm_provider(config.Settings(glm_api_key="sk-test", glm_base_url=_GLM_BASE))
    made.stream_after_chars = 0
    assert made.complete("stream this please") == "via-json"
    assert calls["n"] == 2

"""Provider layer: OpenAI-compatible client (Nebius Token Factory), registry, config. No network."""
import io
import json
import urllib.error

import pytest

from clipper import config, http, llm, pipeline
from clipper.errors import ClipperError, HTTPRequestError, ModelUnavailableError


class FakeHTTP:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def __call__(self, method, url, **kw):
        self.calls.append({"method": method, "url": url, **kw})
        r = self.responses.pop(0)
        if isinstance(r, Exception):
            raise r
        return r


def chat(content, finish="stop"):
    return {"choices": [{"message": {"role": "assistant", "content": content}, "finish_reason": finish}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 5}}


@pytest.mark.parametrize("raw,expected", [
    ("https://api.tokenfactory.nebius.com", "https://api.tokenfactory.nebius.com/v1"),
    ("https://api.tokenfactory.nebius.com/", "https://api.tokenfactory.nebius.com/v1"),
    ("https://api.tokenfactory.nebius.com/v1/", "https://api.tokenfactory.nebius.com/v1"),
    ("https://api.tokenfactory.us-central1.nebius.com/v1", "https://api.tokenfactory.us-central1.nebius.com/v1"),
    ("http://localhost:8000/openai/v1", "http://localhost:8000/openai/v1"),
])
def test_normalize_base_url(raw, expected):
    assert llm.normalize_base_url(raw) == expected


def test_strip_reasoning():
    assert llm.strip_reasoning("<think>hmm\nlong</think>\n[1, 2]") == "[1, 2]"
    assert llm.strip_reasoning("still thinking...</think>{\"a\": 1}") == '{"a": 1}'
    assert llm.strip_reasoning("plain") == "plain"


class TestOpenAICompat:
    def make(self, fake, **kw):
        return llm.OpenAICompatProvider(name="nebius", base_url="https://api.tokenfactory.nebius.com/v1/",
                                        api_key="sk-test", model="nvidia/test-model", http_fn=fake, **kw)

    def test_request_shape(self):
        fake = FakeHTTP([chat("hello")])
        out = self.make(fake, extra_body={"top_p": 0.9}).complete("hi", system="sys", temperature=0.1)
        assert out == "hello"
        call = fake.calls[0]
        assert call["method"] == "POST"
        assert call["url"] == "https://api.tokenfactory.nebius.com/v1/chat/completions"
        assert call["headers"] == {"Authorization": "Bearer sk-test"}
        body = call["body"]
        assert body["model"] == "nvidia/test-model" and body["temperature"] == 0.1 and body["top_p"] == 0.9
        assert body["messages"] == [{"role": "system", "content": "sys"}, {"role": "user", "content": "hi"}]

    def test_content_parts_and_think(self):
        fake = FakeHTTP([chat([{"type": "text", "text": "<think>x</think>"}, {"type": "text", "text": "[]"}])])
        assert self.make(fake).complete("p") == "[]"

    def test_reasoning_only_hints_tokens(self):
        fake = FakeHTTP([chat("", finish="length")])
        with pytest.raises(ClipperError, match="NEBIUS_MAX_TOKENS"):
            self.make(fake).complete("p")

    @pytest.mark.parametrize("err", [
        HTTPRequestError("x", status=404, body="not found"),
        HTTPRequestError("x", status=400, body='{"detail": "Model nvidia/foo does not exist"}'),
    ])
    def test_model_unavailable(self, err):
        with pytest.raises(ModelUnavailableError):
            self.make(FakeHTTP([err])).complete("p")

    def test_other_errors_are_clipper_errors(self):
        with pytest.raises(ClipperError) as ei:
            self.make(FakeHTTP([HTTPRequestError("boom", status=500, body="oops")])).complete("p")
        assert not isinstance(ei.value, ModelUnavailableError)

    def test_missing_key(self):
        p = llm.OpenAICompatProvider(name="nebius", base_url="https://x", api_key="", model="m")
        with pytest.raises(ClipperError, match="API key"):
            p.complete("p")

    def test_bad_shape(self):
        with pytest.raises(ClipperError, match="unexpected response"):
            self.make(FakeHTTP([{"error": "nope"}])).complete("p")


class TestNebiusRoles:
    def settings(self, **kw):
        return config.Settings(nebius_api_key="k", **kw)

    def test_roles(self):
        s = self.settings(nebius_proposer_model="prop", nebius_critic_base_url="https://api.tokenfactory.us-central1.nebius.com/v1")
        assert llm.nebius_provider(s).model == s.nebius_model
        assert llm.nebius_provider(s, role="proposer").model == "prop"
        critic = llm.nebius_provider(s, role="critic")
        assert critic.model == "nvidia/Nemotron-3-Ultra-550b-a55b"
        assert "us-central1" in critic.base_url
        assert llm.nebius_provider(self.settings(), role="proposer").model == s.nebius_model

    def test_critic_defaults_to_catalog_region(self):
        # Ultra/Super are listed in us-central1; Nano stays on the global base.
        critic = llm.nebius_provider(self.settings(), role="critic")
        assert critic.model == "nvidia/Nemotron-3-Ultra-550b-a55b"
        assert critic.base_url == "https://api.tokenfactory.us-central1.nebius.com/v1"
        assert "us-central1" not in llm.nebius_provider(self.settings()).base_url

    def test_extra_body(self):
        s = self.settings(nebius_extra_body='{"chat_template_kwargs": {"enable_thinking": false}}')
        assert llm.nebius_provider(s).extra_body == {"chat_template_kwargs": {"enable_thinking": False}}
        with pytest.raises(ClipperError):
            llm.nebius_provider(self.settings(nebius_extra_body="[1]"))


class TestRegistry:
    def test_builtin_names(self):
        assert {"ollama", "claude", "gemini", "glm", "nebius", "openai", "heuristic"} <= set(llm.provider_names())

    def test_unknown(self):
        with pytest.raises(ValueError):
            llm.get_provider("nope")

    def test_register_custom_provider(self, monkeypatch):
        class Echo:
            name, model = "echo", "echo-1"

            def complete(self, prompt, **kw):
                return "ECHO:" + prompt

        monkeypatch.setattr(llm, "_REGISTRY", dict(llm._REGISTRY))
        monkeypatch.setattr(config, "PROVIDER_NAMES", config.PROVIDER_NAMES)
        llm.register_provider("echo", lambda s: Echo())
        pipeline.configure(config.settings.update(ai_provider="echo"))
        assert pipeline._call_ai("x") == "ECHO:x"

    def test_call_ai_routes_to_nebius(self, monkeypatch):
        fake = FakeHTTP([chat("ok")])
        monkeypatch.setattr(http, "request_json", fake)
        pipeline.configure(config.settings.update(ai_provider="nebius", nebius_api_key="k"))
        assert pipeline._call_ai("prompt") == "ok"
        assert fake.calls[0]["body"]["model"] == "nvidia/NVIDIA-Nemotron-3-Nano-30B-A3B"

    def test_fallback_chain(self):
        bad = llm.OpenAICompatProvider("nebius", "https://x/v1", "k", "ultra",
                                       http_fn=FakeHTTP([HTTPRequestError("x", status=404)]))
        good = llm.OpenAICompatProvider("nebius", "https://x/v1", "k", "super", http_fn=FakeHTTP([chat("yes")]))
        text, used = llm.complete_with_fallback([bad, good], "p")
        assert text == "yes" and used.model == "super"


class TestConfig:
    def test_from_env(self, monkeypatch):
        for k, v in {"CLIPPER_AI_PROVIDER": "nebius", "NEBIUS_API_KEY": "nk", "NEBIUS_MODEL": "m1",
                     "NEBIUS_CRITIC_MODEL": "c1", "NEBIUS_CRITIC_FALLBACK_MODELS": "c2,c3",
                     "CLIPPER_PICKER": "agentic", "TAVILY_API_KEY": "tk", "CLIPPER_TAVILY_ENRICH": "1",
                     "QLOO_API_KEY": "qk", "CLIPPER_AUDIENCE_LOCATION": "Austin",
                     "CLIPPER_AUDIENCE_IDS": "urn:audience:a,urn:audience:b"}.items():
            monkeypatch.setenv(k, v)
        s = config.Settings.from_env()
        assert (s.ai_provider, s.nebius_model, s.nebius_critic_model) == ("nebius", "m1", "c1")
        assert s.nebius_critic_fallback_models == ["c2", "c3"] and s.picker == "agentic"
        assert s.tavily_enrich and s.qloo_api_key == "qk" and s.audience_ids == ["urn:audience:a", "urn:audience:b"]
        s.validate()

    def test_provider_env_and_auto(self, monkeypatch):
        monkeypatch.delenv("PROVIDER", raising=False)
        monkeypatch.delenv("CLIPPER_AI_PROVIDER", raising=False)
        monkeypatch.delenv("GLM_API_KEY", raising=False)
        monkeypatch.delenv("GLM_BASE_URL", raising=False)
        assert config.Settings.from_env().ai_provider == "ollama"

        # A configured GLM endpoint does not replace the Ollama default.
        monkeypatch.setenv("GLM_API_KEY", "sk")
        monkeypatch.setenv("GLM_BASE_URL", "https://glm.example.com/api/v1")
        s = config.Settings.from_env()
        assert s.ai_provider == "ollama"
        assert s.glm_model == "GLM-5.3-Flash-EXL3"
        assert s.glm_base_url == "https://glm.example.com/api/v1"

        monkeypatch.setenv("PROVIDER", "auto")
        assert config.Settings.from_env().ai_provider == "glm"
        monkeypatch.delenv("GLM_API_KEY")
        assert config.Settings.from_env().ai_provider == "heuristic"

        monkeypatch.setenv("PROVIDER", "glm")
        assert config.Settings.from_env().ai_provider == "heuristic"  # no key -> offline picker
        monkeypatch.setenv("GLM_API_KEY", "sk")
        monkeypatch.setenv("CLIPPER_AI_PROVIDER", "ollama")
        assert config.Settings.from_env().ai_provider == "glm"  # PROVIDER wins over CLIPPER_AI_PROVIDER
        monkeypatch.delenv("PROVIDER")
        assert config.Settings.from_env().ai_provider == "ollama"

    def test_demo_prefers_glm_then_nebius(self):
        s = config.Settings(public_demo=True, glm_api_key="s", glm_base_url="https://glm.example.com/api/v1",
                            nebius_api_key="n").apply_public_demo()
        assert s.ai_provider == "glm"

    def test_demo_prefers_nebius(self):
        s = config.Settings(public_demo=True, nebius_api_key="n", gemini_api_key="g").apply_public_demo()
        assert s.ai_provider == "nebius"
        s = config.Settings(public_demo=True, ai_provider="nebius").apply_public_demo()
        assert s.ai_provider == "heuristic"

    def test_validation(self):
        with pytest.raises(ValueError, match="picker"):
            config.Settings(picker="swarm").validate()
        with pytest.raises(ValueError, match="Qloo"):
            config.Settings(audience_fit=True, audience_location="Paris").validate()
        with pytest.raises(ValueError, match="audience signal"):
            config.Settings(audience_fit=True, qloo_api_key="k").validate()
        with pytest.raises(ValueError, match="age"):
            config.Settings(audience_fit=True, qloo_api_key="k", audience_age="teens").validate()
        config.Settings(audience_fit=True, qloo_api_key="k", audience_age="25_to_29").validate()

    def test_qloo_cache_dir_defaults_under_work_dir(self, tmp_path):
        s = config.Settings(work_dir=str(tmp_path))
        assert s.qloo_cache_dir == str(tmp_path / "qloo_cache")


class TestHTTP:
    def test_build_url(self):
        assert http.build_url("https://h/p", {"a": "1", "b": None, "c": ["x", "y"]}) == "https://h/p?a=1&c=x%2Cy"

    def test_retry_then_success_and_no_key_leak(self, monkeypatch):
        calls = []

        class Resp(io.BytesIO):
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        def fake_urlopen(req, timeout):
            calls.append(req)
            if len(calls) == 1:
                raise urllib.error.HTTPError(req.full_url, 429, "slow down", {}, io.BytesIO(b"rate"))
            return Resp(json.dumps({"ok": True}).encode())

        monkeypatch.setattr(http.urllib.request, "urlopen", fake_urlopen)
        monkeypatch.setattr(http, "_sleep", lambda s: None)
        assert http.request_json("GET", "https://h/x", headers={"X-Api-Key": "secret"}) == {"ok": True}
        assert len(calls) == 2

        def always_401(req, timeout):
            raise urllib.error.HTTPError(req.full_url, 401, "no", {}, io.BytesIO(b"No API key found"))

        monkeypatch.setattr(http.urllib.request, "urlopen", always_401)
        with pytest.raises(HTTPRequestError) as ei:
            http.request_json("GET", "https://h/x", headers={"X-Api-Key": "secret"}, params={"q": "1"})
        assert ei.value.status == 401 and "secret" not in str(ei.value) and "?" not in ei.value.url

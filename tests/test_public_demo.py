import io
import shutil
from pathlib import Path

import pytest

from clipper import config, pipeline

pytest.importorskip("flask")
from web import server  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
SAMPLE = ROOT / "tests" / "fixtures" / "sample_talk.mp4"


@pytest.fixture
def demo(tmp_path, monkeypatch):
    s = config.Settings(output_dir=str(tmp_path / "clips"), work_dir=str(tmp_path / "work"),
                        public_demo=True, ytdlp_cookies_browser="chrome").apply_public_demo()
    pipeline.configure(s)
    monkeypatch.setattr(server._queue, "put", lambda _id: None)
    server._jobs.clear()
    server.app.config["TESTING"] = True
    yield server.app.test_client()
    server._jobs.clear()


class TestDemoSettings:
    def test_default_local_behaviour_unchanged(self):
        s = config.Settings()
        assert not s.public_demo and s.ai_provider == "ollama" and s.whisper_model == "medium"

    def test_demo_hardening_without_keys(self):
        s = config.Settings(public_demo=True, ytdlp_cookies_browser="firefox").apply_public_demo()
        assert s.ai_provider == "heuristic" and s.whisper_model == "tiny" and s.ytdlp_cookies_browser == ""
        s.validate()

    @pytest.mark.parametrize("keys,expected", [
        ({"gemini_api_key": "g"}, "gemini"),
        ({"claude_api_key": "c"}, "claude"),
        ({"gemini_api_key": "g", "claude_api_key": "c"}, "gemini"),
    ])
    def test_demo_prefers_hosted_api(self, keys, expected):
        assert config.Settings(public_demo=True, **keys).apply_public_demo().ai_provider == expected

    def test_demo_rejects_ollama_and_big_models(self):
        s = config.Settings(public_demo=True).apply_public_demo()
        with pytest.raises(ValueError):
            s.update(ai_provider="ollama").validate()
        with pytest.raises(ValueError):
            s.update(whisper_model="large-v3").validate()

    def test_from_env(self, monkeypatch):
        monkeypatch.setenv("PUBLIC_DEMO", "1")
        monkeypatch.setenv("GEMINI_API_KEY", "x")
        monkeypatch.setenv("CLIPPER_YTDLP_COOKIES_BROWSER", "chrome")
        s = config.Settings.from_env()
        assert s.public_demo and s.ai_provider == "gemini" and not s.ytdlp_cookies_browser

    def test_paypal_defaults_to_sandbox_and_reads_client_secret(self, monkeypatch):
        monkeypatch.setenv("PUBLIC_DEMO", "0")
        monkeypatch.setenv("PAYPAL_CLIENT_ID", "cid")
        monkeypatch.setenv("PAYPAL_CLIENT_SECRET", "csec")
        monkeypatch.delenv("PAYPAL_SECRET", raising=False)
        monkeypatch.delenv("PAYPAL_ENV", raising=False)
        s = config.Settings.from_env()
        assert s.paypal_env == "sandbox" and s.paypal_secret == "csec" and s.paypal_enabled

    def test_public_demo_drops_live_paypal_credentials(self):
        live = config.Settings(public_demo=True, paypal_client_id="id", paypal_secret="sec",
                               paypal_env="live").apply_public_demo()
        assert live.paypal_env == "sandbox" and live.paypal_enabled is False
        assert live.paypal_client_id == "" and live.paypal_secret == ""
        kept = config.Settings(public_demo=True, paypal_client_id="id", paypal_secret="sec",
                               paypal_env="sandbox").apply_public_demo()
        assert kept.paypal_enabled is True and kept.paypal_secret == "sec"

    def test_pipeline_refuses_urls(self):
        pipeline.configure(config.Settings(public_demo=True).apply_public_demo())
        with pytest.raises(pipeline.ClipperError, match="URL downloads are disabled"):
            pipeline._acquire_source("https://youtu.be/abcdefghijk", "/tmp")

    def test_duration_cap(self):
        pipeline.configure(config.Settings(public_demo=True, demo_max_video_seconds=60).apply_public_demo())
        pipeline.enforce_demo_duration(59)
        with pytest.raises(pipeline.ClipperError, match="up to 1 minutes"):
            pipeline.enforce_demo_duration(61)


class TestDemoServer:
    def test_config_flags(self, demo):
        data = demo.get("/api/config").get_json()
        assert data["public_demo"] is True and data["allow_url"] is False
        assert data["providers"]["ollama"] is False and data["whisper_models"] == ["tiny", "base"]
        assert data["clippay"]["enabled"] is False and data["clippay"]["sandbox"] is True
        assert "secret" not in data["clippay"]

    def test_healthz(self, demo):
        assert demo.get("/healthz").get_json()["public_demo"] is True

    def test_url_rejected(self, demo):
        r = demo.post("/api/jobs", data={"url": "https://youtu.be/abcdefghijk"})
        assert r.status_code == 400 and "only accepts" in r.get_json()["error"]

    def test_big_model_rejected(self, demo):
        r = demo.post("/api/jobs", data={"video": (io.BytesIO(b"x"), "a.mp4"), "whisper_model": "medium"},
                      content_type="multipart/form-data")
        assert r.status_code == 400

    @pytest.mark.skipif(not shutil.which("ffprobe"), reason="ffprobe not installed")
    def test_too_long_rejected(self, demo):
        pipeline.configure(config.settings.update(demo_max_video_seconds=30))
        r = demo.post("/api/jobs", data={"video": (SAMPLE.open("rb"), "talk.mp4")},
                      content_type="multipart/form-data")
        assert r.status_code == 400 and "minutes" in r.get_json()["error"]

    @pytest.mark.skipif(not shutil.which("ffprobe"), reason="ffprobe not installed")
    def test_sample_upload_queued_and_ollama_ignored(self, demo):
        r = demo.post("/api/jobs", data={"video": (SAMPLE.open("rb"), "talk.mp4"), "provider": "ollama"},
                      content_type="multipart/form-data")
        assert r.status_code == 202
        job = server._jobs[r.get_json()["id"]]
        assert job["options"]["ai_provider"] is None  # falls back to the server's hosted/heuristic picker

    def test_queue_cap(self, demo):
        pipeline.configure(config.settings.update(demo_max_queued_jobs=0))
        r = demo.post("/api/jobs", data={"video": (io.BytesIO(b"x"), "a.mp4")}, content_type="multipart/form-data")
        assert r.status_code == 429


class TestHeuristicPicker:
    def test_deterministic_and_within_policy(self):
        pipeline.configure(config.settings.update(min_clip_seconds=10, max_clip_seconds=20, ai_provider="heuristic"))
        transcript = "\n".join(f"[{i * 4:.1f}s - {i * 4 + 3.5:.1f}s] Sentence number {i}." for i in range(40))
        a = pipeline.select_clips_with_ai(transcript, 160)
        b = pipeline.select_clips_with_ai(transcript, 160)
        assert a == b and 1 <= len(a) <= 4
        assert all(10 <= c["end"] - c["start"] <= 20 for c in a)

    def test_no_ai_call_for_captions(self, monkeypatch):
        pipeline.configure(config.settings.update(ai_provider="heuristic"))
        monkeypatch.setattr(pipeline, "_call_ai", lambda *_: pytest.fail("AI called"))
        cap = pipeline.generate_caption({"title": "T", "start": 0, "end": 12, "reason": "R"})
        assert cap["title"] == "T" and len(cap["hashtags"]) == 3

    def test_empty_transcript(self):
        pipeline.configure(config.settings.update(ai_provider="heuristic"))
        assert pipeline.select_clips_with_ai("", 600) == []

"""Unit tests for voice clip tools, URL checks, and the simulated Alexa+ turn."""
from __future__ import annotations

import io
import shutil
import urllib.error
from pathlib import Path

import pytest

from clipper import config, pipeline
from clipper.errors import ClipperError
from clipper.mcp_jobs import ClipService, bearer_matches, mcp_auth_required, normalize_age
from clipper.sources import classify_remote_url, host_is_public

pytest.importorskip("flask")
from web import server  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
SAMPLE = ROOT / "tests" / "fixtures" / "sample_talk.mp4"
YOUTUBE = "https://www.youtube.com/watch?v=abcdefghijk"


class MemoryBackend:
    def __init__(self, jobs=None, active=0):
        self.jobs = list(jobs or [])
        self.started = []
        self._active = active

    def start_job(self, source, label, options):
        job_id = f"{len(self.jobs) + 1:012x}"
        job = {
            "id": job_id, "status": "queued", "stage": "queued", "stage_label": "Waiting in line…",
            "progress": 0.0, "error": None, "source_label": label, "results": [],
        }
        self.jobs.insert(0, job)
        self.started.append((source, label, options))
        return job

    def get_job(self, job_id):
        for job in self.jobs:
            if job["id"] == job_id:
                return job
        return None

    def list_jobs(self):
        return list(self.jobs)

    def active_jobs(self):
        return self._active


def _done_job():
    return {
        "id": "abc123abc123", "status": "done", "stage": "done", "stage_label": "Done",
        "progress": 1.0, "error": None, "source_label": "Talk",
        "results": [{
            "title": "The hook",
            "description": "A clear point you can share on its own.",
            "start": 12.0, "end": 54.0,
            "video_url": "/api/jobs/abc123abc123/files/clip.mp4",
            "locked": False,
            "audience_fit": {
                "audience": "listeners in Austin",
                "score": 0.8,
                "why": "Austin listeners over-index on this city story.",
                "entities": [{"name": "Austin", "affinity": 0.8}],
            },
        }],
    }


class TestSources:
    def test_youtube_and_direct_media(self):
        assert classify_remote_url(YOUTUBE) == "youtube"
        assert classify_remote_url("https://cdn.example.com/show/episode.mp3") == "media"
        assert classify_remote_url("https://cdn.example.com/episode.mp4?download=1") == "media"

    def test_rejects_private_and_non_media(self):
        assert host_is_public("cdn.example.com") is True
        assert host_is_public("127.0.0.1") is False
        assert host_is_public("169.254.169.254") is False
        assert host_is_public("10.1.2.3") is False
        assert host_is_public("localhost") is False
        with pytest.raises(ClipperError, match="public web address"):
            classify_remote_url("http://127.0.0.1/secret.mp4")
        with pytest.raises(ClipperError, match="YouTube"):
            classify_remote_url("https://example.com/watch")
        with pytest.raises(ClipperError, match="username"):
            classify_remote_url("https://user:pass@cdn.example.com/a.mp4")

    def test_public_demo_still_refuses_direct_urls(self, monkeypatch, tmp_path):
        pipeline.configure(config.Settings(public_demo=True).apply_public_demo())

        def boom(*_args, **_kwargs):
            raise AssertionError("direct download should not start")

        monkeypatch.setattr(pipeline, "_open_direct", boom)
        with pytest.raises(ClipperError, match="URL downloads are disabled"):
            pipeline._acquire_source("https://cdn.example.com/a.mp4", str(tmp_path))

    def test_download_writes_bytes_and_rejects_oversize(self, monkeypatch, tmp_path):
        class Body:
            def __init__(self, payload, length=None):
                self._payload = payload
                self._sent = False
                self.headers = {} if length is None else {"Content-Length": str(length)}

            def read(self, _n):
                if self._sent:
                    return b""
                self._sent = True
                return self._payload

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

        monkeypatch.setattr(pipeline, "_ensure_video", lambda path: path)
        monkeypatch.setattr(pipeline, "_open_direct", lambda _req, _timeout: Body(b"data"))
        path = pipeline.download_direct_media("https://cdn.example.com/episode.mp4", str(tmp_path))
        assert Path(path).read_bytes() == b"data"

        monkeypatch.setattr(pipeline, "_open_direct", lambda _req, _timeout: Body(b"xxxx", length=10))
        with pytest.raises(ClipperError, match="too large"):
            pipeline.download_direct_media(
                "https://cdn.example.com/big.mp4", str(tmp_path), max_bytes=3,
            )

    def test_redirect_is_rechecked(self, monkeypatch, tmp_path):
        calls = []

        def open_direct(req, _timeout):
            calls.append(req.full_url)
            if len(calls) == 1:
                raise pipeline._Redirect("https://cdn.example.com/real.mp3")
            raise urllib.error.HTTPError(req.full_url, 404, "no", None, io.BytesIO(b""))

        monkeypatch.setattr(pipeline, "_open_direct", open_direct)
        with pytest.raises(ClipperError, match="Download failed"):
            pipeline.download_direct_media("https://cdn.example.com/start.mp3", str(tmp_path))
        assert calls[-1].endswith("/real.mp3")

        monkeypatch.setattr(
            pipeline, "_open_direct",
            lambda _req, _timeout: (_ for _ in ()).throw(pipeline._Redirect("http://127.0.0.1/secret.mp4")),
        )
        with pytest.raises(ClipperError, match="public web address"):
            pipeline.download_direct_media("https://cdn.example.com/start.mp4", str(tmp_path))

    @pytest.mark.skipif(not shutil.which("ffmpeg") or not shutil.which("ffprobe"), reason="ffmpeg not installed")
    def test_audio_is_wrapped_as_video(self, tmp_path):
        wav = tmp_path / "tone.wav"
        pipeline.run([
            "ffmpeg", "-y", "-f", "lavfi", "-i", "sine=frequency=440:duration=0.4",
            "-c:a", "pcm_s16le", str(wav),
        ])
        video = pipeline._ensure_video(str(wav))
        assert pipeline._has_video_stream(video)


class TestClipService:
    def test_sample_and_youtube_jobs(self):
        backend = MemoryBackend()
        service = ClipService(backend)
        sample = service.start_clip_job(use_sample=True)
        assert sample.is_error is False and "sample" in sample.spoken.lower()
        assert backend.started[0][2]["transcriber"] == "sidecar"
        assert backend.started[0][2]["max_clips"] == 3
        queued = service.start_clip_job(url=YOUTUBE, max_clips=99, audience_age="25 to 29")
        assert queued.is_error is True and "Qloo" in queued.spoken
        plain = service.start_clip_job(url=YOUTUBE, max_clips=99)
        assert plain.data["job_id"]
        assert backend.started[-1][2]["max_clips"] == 8
        assert backend.started[-1][0] == YOUTUBE

    def test_public_demo_refuses_links_and_allows_sample(self, monkeypatch):
        pipeline.configure(config.Settings(public_demo=True).apply_public_demo())
        monkeypatch.setattr(pipeline, "probe_media_duration", lambda _path: 30.0)
        backend = MemoryBackend()
        service = ClipService(backend)
        refused = service.start_clip_job(url=YOUTUBE)
        assert refused.is_error is True and "public demo" in refused.spoken
        assert backend.started == []
        started = service.start_clip_job(use_sample=True)
        assert started.is_error is False and backend.started

    def test_list_top_clips_trims_why_on_a_word_or_sentence(self):
        """A long why must not be spoken as a chopped word like 'keep people w'."""
        lead = ("and " * 60)
        space = lead.rfind(" ", 0, 178)
        midword = lead[: space + 1] + "watching the rest of this explanation for the demo audience."
        naive = midword[:180].split()[-1]
        assert naive != "watching"
        assert any(token.startswith(naive) and token != naive for token in midword.split())

        sentence = "Keep people watching this idea. " + ("More detail follows after the sentence. " * 12)
        unfinished = "keep people " + ("watching " * 40)

        job = _done_job()
        job["results"] = []
        for index, why in enumerate((midword, sentence, unfinished), start=1):
            clip = dict(_done_job()["results"][0])
            clip["title"] = f"Moment {index}"
            clip["audience_fit"] = dict(clip["audience_fit"])
            clip["audience_fit"]["why"] = why
            job["results"].append(clip)

        result = ClipService(MemoryBackend([job])).list_top_clips()
        spoken = result.spoken
        assert len(spoken) <= 500
        assert naive not in spoken.split()
        assert not spoken.endswith(" w")
        tail = spoken[:-3].rstrip() if spoken.endswith("...") else spoken.rstrip()
        last = tail.split()[-1].strip(".,;:!?")
        source_words = {"Clip", "seconds", "Moment"}
        for why in (midword, sentence, unfinished):
            source_words.update(why.split())
        assert last in source_words or last.isdigit()

        rows = result.data["clips"]
        assert rows[0]["why"].endswith("...")
        assert rows[0]["why"].split()[-1].rstrip(".") in source_words
        assert naive not in rows[0]["why"].split()
        assert len(rows[0]["why"]) <= 180
        assert rows[1]["why"].startswith("Keep people watching this idea.")
        assert rows[1]["why"].endswith((".", "..."))
        assert naive not in rows[1]["why"].split()
        assert rows[2]["why"].endswith("...")
        assert len(rows[2]["why"]) <= 180
        assert naive not in rows[2]["why"].split()

    def test_spoken_clips_audience_and_links(self, monkeypatch):
        monkeypatch.setenv("CLIPPER_PUBLIC_BASE_URL", "https://clips.example")
        service = ClipService(MemoryBackend([_done_job()]))
        status = service.get_job_status()
        assert status.data["job_id"] == "abc123abc123" and "done" in status.spoken.lower()
        clips = service.list_top_clips()
        assert "The hook" in clips.spoken and "42 seconds" in clips.spoken
        assert "city story" in clips.spoken
        fit = service.get_audience_fit()
        assert "80 percent" in fit.spoken and fit.data["notes"][0]["audience"].startswith("listeners")
        links = service.get_clip_links()
        assert links.data["links"][0]["url"] == "https://clips.example/api/jobs/abc123abc123/files/clip.mp4"
        assert "https://" not in links.spoken
        missing = service.get_job_status("nope")
        assert missing.is_error is True

    def test_rate_and_queue_caps(self, monkeypatch):
        monkeypatch.setenv("MCP_RATE_LIMIT_PER_MINUTE", "2")
        service = ClipService(MemoryBackend())
        assert service.get_job_status().is_error is True
        assert service.get_job_status().is_error is True
        limited = service.get_job_status()
        assert "too many requests" in limited.spoken

        monkeypatch.setenv("MCP_RATE_LIMIT_PER_MINUTE", "100")
        monkeypatch.setenv("MCP_MAX_STARTS_PER_HOUR", "1")
        capped = ClipService(MemoryBackend())
        assert capped.start_clip_job(use_sample=True).is_error is False
        again = capped.start_clip_job(use_sample=True)
        assert again.is_error is True and "this hour" in again.spoken

        busy = ClipService(MemoryBackend(active=8))
        assert "busy" in busy.start_clip_job(use_sample=True).spoken

    def test_auth_is_optional_and_open_in_demo(self, monkeypatch):
        monkeypatch.delenv("MCP_AUTH_TOKEN", raising=False)
        monkeypatch.delenv("MCP_REQUIRE_AUTH", raising=False)
        assert mcp_auth_required() is False
        assert bearer_matches(None) is True
        monkeypatch.setenv("MCP_AUTH_TOKEN", "secret-token")
        assert mcp_auth_required() is True
        assert bearer_matches("Bearer secret-token") is True
        assert bearer_matches("Bearer wrong-token") is False
        assert bearer_matches(None) is False
        pipeline.configure(config.Settings(public_demo=True).apply_public_demo())
        assert mcp_auth_required() is False
        assert bearer_matches(None) is True
        monkeypatch.setenv("MCP_REQUIRE_AUTH", "1")
        assert mcp_auth_required() is True

    def test_age_alias(self):
        assert normalize_age("under 35") == "35_and_younger"
        assert normalize_age("") == ""


class TestAlexaPage:
    @pytest.fixture
    def client(self, monkeypatch):
        server._jobs.clear()
        server.get_clip_service().limiter.reset()
        monkeypatch.setattr(server._queue, "put", lambda _job_id: None)
        server.app.config["TESTING"] = True
        yield server.app.test_client()
        server._jobs.clear()

    def test_page_and_rules_turn(self, client):
        page = client.get("/alexa")
        assert page.status_code == 200
        assert b"Simulated Alexa+" in page.data and b"/api/alexa" in page.data
        assert b"SpeechRecognition" in page.data
        started = client.post("/api/alexa", json={"utterance": "Clip the sample talk"})
        body = started.get_json()
        assert started.status_code == 200
        assert body["provider"] == "rules"
        assert body["tool_calls"][0]["name"] == "start_clip_job"
        assert body["tool_calls"][0]["arguments"]["use_sample"] is True
        assert body["tool_calls"][0]["is_error"] is False
        status = client.post("/api/alexa", json={"utterance": "What's the status?"})
        assert status.get_json()["tool_calls"][0]["name"] == "get_job_status"
        bad = client.post("/api/alexa", json={"utterance": 12})
        assert bad.status_code == 400

    def test_glm_plan_is_used_when_configured(self, client, monkeypatch):
        class Fake:
            model = "fake-glm"

            def complete(self, prompt, **_kwargs):
                if prompt.startswith("Tool result"):
                    return '{"spoken": "Clipping the sample now."}'
                return '{"tool": "start_clip_job", "arguments": {"use_sample": true}}'

        monkeypatch.setattr(config.Settings, "has_key_for", lambda self, name: name == "glm")
        monkeypatch.setattr("clipper.alexa_agent.llm.get_provider", lambda name=None, settings=None: Fake())
        body = client.post("/api/alexa", json={"utterance": "clip the best moments from this podcast"}).get_json()
        assert body["provider"] == "glm" and body["model"] == "fake-glm"
        assert body["spoken"] == "Clipping the sample now."
        assert body["tool_calls"][0]["name"] == "start_clip_job"
        assert "GLM_API_KEY" not in str(body)

    def test_link_on_the_home_page(self, client):
        assert b"/alexa" in client.get("/").data
        assert client.get("/healthz").get_json()["mcp"] == "/mcp"

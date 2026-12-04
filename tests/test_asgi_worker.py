"""The ASGI server (Railway's uvicorn process) must consume clip jobs itself.

``python -m web.server`` does not go through Flask's development server. Jobs
are queued on ``web.server`` and only move when the ASGI lifespan starts the
worker in that same module.
"""
from __future__ import annotations

import json
import shutil
import socket
import threading
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path

import pytest

pytest.importorskip("flask")

from clipper import config, pipeline  # noqa: E402
from web import asgi, server  # noqa: E402
from web.asgi import create_asgi  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
SAMPLE = ROOT / "tests" / "fixtures" / "sample_talk.mp4"


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _multipart(fields: dict, path: Path) -> tuple[bytes, str]:
    boundary = uuid.uuid4().hex
    parts = []
    for key, value in fields.items():
        parts.append(
            f'--{boundary}\r\nContent-Disposition: form-data; name="{key}"\r\n\r\n{value}\r\n'.encode()
        )
    header = (
        f'--{boundary}\r\nContent-Disposition: form-data; name="video"; '
        f'filename="{path.name}"\r\nContent-Type: video/mp4\r\n\r\n'
    )
    parts.append(header.encode() + path.read_bytes() + b"\r\n")
    parts.append(f"--{boundary}--\r\n".encode())
    return b"".join(parts), f"multipart/form-data; boundary={boundary}"


def _request(url: str, data: bytes | None = None, headers: dict | None = None):
    req = urllib.request.Request(url, data=data, headers=headers or {}, method="POST" if data else "GET")
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read()


def _wait(base: str, job_id: str, predicate, timeout: float = 10):
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        status, body = _request(f"{base}/api/jobs/{job_id}")
        assert status == 200, body
        last = json.loads(body)
        if predicate(last):
            return last
        time.sleep(0.05)
    raise AssertionError(last)


def _fake_clip(out_dir: str) -> list[dict]:
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    video = out / "clip.mp4"
    sidecar = out / "clip.json"
    video.write_bytes(b"0" * 12000)
    sidecar.write_text("{}", encoding="utf-8")
    return [{
        "title": "Sample moment",
        "description": "A point that stands on its own.",
        "hashtags": ["#shorts"],
        "start": 1.0,
        "end": 20.0,
        "video": str(video),
        "sidecar": str(sidecar),
    }]


@pytest.mark.skipif(not SAMPLE.is_file(), reason="sample talk fixture is missing")
@pytest.mark.skipif(not shutil.which("ffprobe"), reason="ffprobe not installed")
def test_asgi_sample_job_leaves_queued_and_honors_demo_cap(monkeypatch):
    """Smoke-staging uploads this sample and waits until the job is no longer queued."""
    pipeline.configure(config.settings.update(
        public_demo=True,
        ai_provider="heuristic",
        whisper_model="tiny",
        demo_max_queued_jobs=1,
    ))
    assert config.settings.demo_max_queued_jobs == 1
    server._jobs.clear()
    server.get_clip_service().limiter.reset()

    hold = threading.Event()
    entered = threading.Event()
    calls = {"n": 0}

    def fake_run(_source, out_dir=None, **_kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            entered.set()
            assert hold.wait(10), "worker stayed blocked"
        assert out_dir
        return _fake_clip(out_dir)

    monkeypatch.setattr(pipeline, "run_full_pipeline", fake_run)

    import uvicorn
    port = _free_port()
    asgi._app = None  # a previous server already ran this process's MCP session manager
    running = uvicorn.Server(uvicorn.Config(create_asgi(), host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=running.run, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{port}"
    deadline = time.time() + 10
    while time.time() < deadline:
        try:
            status, body = _request(base + "/healthz")
            if status == 200 and json.loads(body).get("public_demo") is True:
                break
        except (urllib.error.URLError, TimeoutError, OSError):
            time.sleep(0.05)
    else:
        running.should_exit = True
        raise RuntimeError("ASGI server did not start")

    try:
        assert server._worker_thread is not None and server._worker_thread.is_alive()
        payload, content_type = _multipart({"whisper_model": "tiny"}, SAMPLE)
        status, body = _request(base + "/api/jobs", data=payload, headers={"Content-Type": content_type})
        assert status == 202, body
        job = json.loads(body)
        assert job["status"] == "queued"
        assert job["payment_status"] == "not_required"
        running_job = _wait(base, job["id"], lambda item: item["status"] == "running")
        assert running_job["status"] != "queued"
        assert entered.is_set()

        again, busy_body = _request(
            base + "/api/jobs", data=payload, headers={"Content-Type": content_type},
        )
        assert again == 429, busy_body
        assert b"busy" in busy_body

        sample = server.get_clip_service().start_clip_job(use_sample=True)
        assert sample.is_error is True
        assert "busy" in sample.spoken.lower()

        hold.set()
        done = _wait(base, job["id"], lambda item: item["status"] in {"done", "error"})
        assert done["status"] == "done", done.get("error")
        assert done["payment_status"] == "not_required"
        assert done["results"] and done["results"][0]["video_url"]

        started = server.get_clip_service().start_clip_job(use_sample=True)
        assert started.is_error is False
        sample_job = _wait(
            base, started.data["job_id"], lambda item: item["status"] in {"done", "error"},
        )
        assert sample_job["status"] == "done", sample_job.get("error")
        assert calls["n"] == 2
    finally:
        hold.set()
        running.should_exit = True
        thread.join(5)
        server._jobs.clear()

"""Integration: official MCP client over Streamable HTTP against a mocked clip pipeline."""
from __future__ import annotations

import asyncio
import os
import socket
import threading
import time
import urllib.error
import urllib.request

import pytest

pytest.importorskip("mcp")
pytest.importorskip("flask")

from mcp.client.session import ClientSession  # noqa: E402
from mcp.client.streamable_http import streamable_http_client  # noqa: E402

from web import asgi, server  # noqa: E402
from web.asgi import create_asgi  # noqa: E402

YOUTUBE = "https://www.youtube.com/watch?v=abcdefghijk"
TOOL_NAMES = {
    "start_clip_job", "get_job_status", "list_top_clips", "get_audience_fit", "get_clip_links",
}


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _finish(job_id: str) -> None:
    job = server._jobs[job_id]
    out = job["out_dir"]
    os.makedirs(out, exist_ok=True)
    job["results"] = [{
        "title": "The hook",
        "description": "A clear point you can share on its own.",
        "hashtags": ["#shorts"],
        "start": 12.0,
        "end": 54.0,
        "video": os.path.join(out, "clip.mp4"),
        "sidecar": os.path.join(out, "clip.json"),
        "watermarked": False,
        "audience_fit": {
            "audience": "listeners in Austin",
            "score": 0.8,
            "why": "Austin listeners over-index on this city story.",
            "entities": [{"name": "Austin", "type": "place", "affinity": 0.8}],
        },
    }]
    job.update(status="done", stage="done", progress=1.0, error=None)


@pytest.fixture
def mcp_url(monkeypatch):
    server._jobs.clear()
    server.get_clip_service().limiter.reset()
    monkeypatch.delenv("MCP_AUTH_TOKEN", raising=False)
    monkeypatch.delenv("MCP_REQUIRE_AUTH", raising=False)
    monkeypatch.setattr(server._queue, "put", _finish)
    monkeypatch.setattr(server.pipeline, "run_full_pipeline", lambda *_a, **_k: (_ for _ in ()).throw(
        AssertionError("the clip pipeline should be mocked")))
    port = _free_port()
    import uvicorn
    asgi._app = None  # a previous server already ran this process's MCP session manager
    config = uvicorn.Config(create_asgi(), host="127.0.0.1", port=port, log_level="warning")
    running = uvicorn.Server(config)
    thread = threading.Thread(target=running.run, daemon=True)
    thread.start()
    deadline = time.time() + 10
    url = f"http://127.0.0.1:{port}"
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(url + "/healthz", timeout=0.5) as resp:
                if resp.status == 200:
                    break
        except (urllib.error.URLError, TimeoutError, OSError):
            time.sleep(0.05)
    else:
        running.should_exit = True
        raise RuntimeError("MCP test server did not start")
    yield url + "/mcp"
    running.should_exit = True
    thread.join(5)
    server._jobs.clear()


def test_streamable_http_lists_and_calls_tools(mcp_url, monkeypatch):
    asyncio.run(_exercise(mcp_url))
    monkeypatch.setenv("MCP_AUTH_TOKEN", "judge-token")
    request = urllib.request.Request(
        mcp_url, data=b"{}", method="POST",
        headers={"Content-Type": "application/json", "Accept": "application/json, text/event-stream"},
    )
    with pytest.raises(urllib.error.HTTPError) as caught:
        urllib.request.urlopen(request, timeout=5)
    assert caught.value.code == 401


async def _exercise(url: str) -> None:
    async with streamable_http_client(url) as (read, write):
        async with ClientSession(read, write) as session:
            init = await session.initialize()
            assert str(init.protocol_version) >= "2025-11-25"
            listed = await session.list_tools()
            names = {tool.name for tool in listed.tools}
            assert TOOL_NAMES <= names
            started = await session.call_tool("start_clip_job", {"url": YOUTUBE, "max_clips": 3})
            assert started.is_error is False
            assert "started" in started.content[0].text.lower()
            job_id = started.structured_content["job_id"]
            assert job_id
            status = await session.call_tool("get_job_status", {"job_id": job_id})
            assert "done" in status.content[0].text.lower()
            clips = await session.call_tool("list_top_clips", {"job_id": job_id})
            assert "The hook" in clips.content[0].text
            assert "42 seconds" in clips.content[0].text
            assert clips.structured_content["clips"][0]["why"]
            fit = await session.call_tool("get_audience_fit", {"job_id": job_id})
            assert "Austin" in fit.content[0].text
            links = await session.call_tool("get_clip_links", {"job_id": job_id})
            assert links.structured_content["links"][0]["url"].endswith("clip.mp4")
            assert "http" not in links.content[0].text.lower()
            guide = await session.read_resource("clipper://guide")
            assert "start_clip_job" in guide.contents[0].text
            prompt = await session.get_prompt("clip_a_video", {"url": YOUTUBE, "audience": "Austin"})
            blob = " ".join(block.text for message in prompt.messages for block in _blocks(message))
            assert YOUTUBE in blob and "Austin" in blob
            prompts = await session.list_prompts()
            assert {"clip_a_video", "recap_job"} <= {item.name for item in prompts.prompts}


def _blocks(message):
    content = message.content
    return content if isinstance(content, list) else [content]

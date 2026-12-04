"""MCP server (official Python SDK, Streamable HTTP) for the clipper voice tools."""
from __future__ import annotations

import os
from collections.abc import Callable
from urllib.parse import urlparse

from mcp.server import MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import CallToolResult, TextContent

from . import __version__, config
from .mcp_jobs import ClipService, ToolPayload

ServiceGetter = Callable[[], ClipService]

_LOCAL_HOSTS = ["127.0.0.1", "127.0.0.1:*", "localhost", "localhost:*", "[::1]", "[::1]:*"]
_LOCAL_ORIGINS = [
    "http://127.0.0.1:*", "http://localhost:*", "http://[::1]:*",
    "https://127.0.0.1:*", "https://localhost:*", "https://[::1]:*",
]


def _result(payload: ToolPayload) -> CallToolResult:
    return CallToolResult(
        content=[TextContent(type="text", text=payload.spoken)],
        structured_content=payload.as_dict(),
        is_error=payload.is_error,
    )


def _host_from_url(value: str) -> str:
    text = (value or "").strip()
    if not text:
        return ""
    if "://" not in text:
        return text.split("/")[0].strip()
    return (urlparse(text).hostname or "").strip()


def transport_security() -> TransportSecuritySettings:
    """Allow localhost plus the hosts this deploy actually serves.

    The SDK rejects other Host headers with 421. Railway's public domain is
    included automatically when the platform sets it.
    """
    hosts = list(_LOCAL_HOSTS)
    origins = list(_LOCAL_ORIGINS)
    extras: list[str] = []
    for piece in os.environ.get("MCP_ALLOWED_HOSTS", "").split(","):
        item = piece.strip()
        if item:
            extras.append(item)
    for name in ("RAILWAY_PUBLIC_DOMAIN", "RAILWAY_PRIVATE_DOMAIN"):
        host = _host_from_url(os.environ.get(name, ""))
        if host:
            extras.append(host)
    for name in ("CLIPPER_PUBLIC_BASE_URL",):
        host = _host_from_url(os.environ.get(name, ""))
        if host:
            extras.append(host)
    host = _host_from_url(config.settings.clippay_public_base_url)
    if host:
        extras.append(host)
    static = os.environ.get("RAILWAY_STATIC_URL", "")
    host = _host_from_url(static)
    if host:
        extras.append(host)
    seen: set[str] = set(hosts)
    for host in extras:
        if host not in seen:
            hosts.append(host)
            seen.add(host)
        starred = host if host.endswith(":*") else host + ":*"
        if ":" not in host.strip("[]") and starred not in seen:
            hosts.append(starred)
            seen.add(starred)
        for scheme in ("https", "http"):
            origin = f"{scheme}://{host}"
            if origin not in origins:
                origins.append(origin)
            starred_origin = origin if origin.endswith(":*") else origin + ":*"
            if starred_origin not in origins:
                origins.append(starred_origin)
    for piece in os.environ.get("MCP_ALLOWED_ORIGINS", "").split(","):
        item = piece.strip()
        if item and item not in origins:
            origins.append(item)
    return TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=hosts,
        allowed_origins=origins,
    )


def build_mcp(service_getter: ServiceGetter) -> MCPServer:
    """Register clip tools, a guide resource, a per-job resource, and two prompts."""
    mcp = MCPServer(
        name="Open Source Clipper",
        instructions=(
            "Voice tools for turning a long video or podcast the caller owns into short clips. "
            "Speak the tool's spoken field. Job ids and links are in the structured result; "
            "do not spell long URLs aloud. The public demo does not download remote links."
        ),
        version=__version__ or "0.1.0",
    )

    @mcp.tool(description=(
        "Start clipping a video or podcast the caller owns. Pass a YouTube link or a direct "
        "media URL (mp4, webm, mov, mkv, m4v, avi, mp3, m4a, wav). Set use_sample to true to "
        "clip the built-in sample talk instead of a link. The public demo refuses remote links. "
        "audience_age, audience_gender, and audience_location are optional and turn on Qloo "
        "audience fit. max_clips defaults to 3 and cannot exceed 8."
    ))
    def start_clip_job(
        url: str = "",
        use_sample: bool = False,
        max_clips: int = 3,
        audience_age: str = "",
        audience_gender: str = "",
        audience_location: str = "",
    ) -> CallToolResult:
        """Queue a clip job and return a short spoken confirmation plus the job id."""
        payload = service_getter().start_clip_job(
            url=url, use_sample=use_sample, max_clips=max_clips, audience_age=audience_age,
            audience_gender=audience_gender, audience_location=audience_location,
        )
        return _result(payload)

    @mcp.tool(description=(
        "Check a clip job. Leave job_id empty to use the most recent job. "
        "The spoken line is a status a voice assistant can read; progress is also structured."
    ))
    def get_job_status(job_id: str = "") -> CallToolResult:
        """Read status, stage, and progress for one clip job."""
        return _result(service_getter().get_job_status(job_id))

    @mcp.tool(description=(
        "List the top clips from a job as a spoken summary: title, duration, and why the moment "
        "works. Leave job_id empty for the latest job. limit is 1 to 5, default 3."
    ))
    def list_top_clips(job_id: str = "", limit: int = 3) -> CallToolResult:
        """Summarize the strongest clips for a voice reply."""
        return _result(service_getter().list_top_clips(job_id, limit))

    @mcp.tool(description=(
        "Read audience-fit notes for a job: who the clip is for, the Qloo score, and a short why. "
        "Leave job_id empty for the latest job. If the job was not started with an audience, say so."
    ))
    def get_audience_fit(job_id: str = "") -> CallToolResult:
        """Speak the Qloo audience notes attached to a job's clips."""
        return _result(service_getter().get_audience_fit(job_id))

    @mcp.tool(description=(
        "Fetch shareable clip links for a job. The spoken reply names the first clip and stays "
        "short. Full URLs are in the structured result. Leave job_id empty for the latest job."
    ))
    def get_clip_links(job_id: str = "") -> CallToolResult:
        """Return share links without reading the raw URLs aloud."""
        return _result(service_getter().get_clip_links(job_id))

    @mcp.resource("clipper://guide", name="guide", mime_type="text/plain",
                  description="How a voice assistant should use the clipper tools.")
    def guide() -> str:
        """Short guide for Alexa+ or any MCP client."""
        return service_getter().guide_text()

    @mcp.resource("clipper://jobs/{job_id}", name="job", mime_type="text/plain",
                  description="Spoken status and top clips for one job id.")
    def job(job_id: str) -> str:
        """One job, as plain text a client can read aloud."""
        return service_getter().job_resource_text(job_id)

    @mcp.prompt(description="Ask the assistant to clip a video the caller owns and then recap it.")
    def clip_a_video(url: str, audience: str = "a general audience") -> str:
        """Prompt: clip a link and recap the best moments."""
        return (
            f"Clip the best short moments from this video I own: {url}. "
            f"Aim them at {audience}. Then tell me the top clips, why each one works, "
            "how long they are, and where the share links are. Do not read the raw URLs aloud."
        )

    @mcp.prompt(description="Ask the assistant to recap a clip job for a voice reply.")
    def recap_job(job_id: str) -> str:
        """Prompt: status, top clips, audience notes, and links for one job."""
        return (
            f"Look up clip job {job_id}. If it is still running, tell me the status in one sentence. "
            "If it is done, read the top clips with duration and why each moment works, then the "
            "audience-fit notes, and say that the share links are available. Do not spell the links."
        )

    return mcp

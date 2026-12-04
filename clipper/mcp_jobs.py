"""Voice-friendly clip tools shared by the MCP server and the simulated Alexa+ page.

The tools talk to a small job backend. The Flask app supplies the real one;
tests pass a fake. Nothing here imports the MCP SDK.
"""
from __future__ import annotations

import os
import re
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Protocol

from . import config
from .errors import ClipperError
from .sources import classify_remote_url

_JOB_ID = re.compile(r"^[a-f0-9]{12}$")
_AGE_ALIASES = {
    "24_and_younger": "24_and_younger",
    "under 25": "24_and_younger",
    "younger than 25": "24_and_younger",
    "25_to_29": "25_to_29",
    "25 to 29": "25_to_29",
    "30_to_34": "30_to_34",
    "30 to 34": "30_to_34",
    "35_to_44": "35_to_44",
    "35 to 44": "35_to_44",
    "45_to_54": "45_to_54",
    "45 to 54": "45_to_54",
    "55_and_older": "55_and_older",
    "55 and older": "55_and_older",
    "over 55": "55_and_older",
    "35_and_younger": "35_and_younger",
    "35 and younger": "35_and_younger",
    "under 35": "35_and_younger",
    "36_to_55": "36_to_55",
    "36 to 55": "36_to_55",
}
_GENDER_ALIASES = {"male": "male", "man": "male", "men": "male", "female": "female", "woman": "female", "women": "female"}
_MAX_VOICE_CLIPS = 8


class ClipBackend(Protocol):
    def start_job(self, source: str, label: str, options: dict) -> dict: ...

    def get_job(self, job_id: str) -> dict | None: ...

    def list_jobs(self) -> list[dict]: ...

    def active_jobs(self) -> int: ...


@dataclass
class ToolPayload:
    """Spoken line plus structured fields. ``is_error`` is a tool failure Alexa can still read."""

    spoken: str
    data: dict = field(default_factory=dict)
    is_error: bool = False

    def as_dict(self) -> dict:
        body = {"spoken": self.spoken, "is_error": self.is_error}
        body.update(self.data)
        return body


class SlidingWindow:
    """In-process caps. One Railway replica is the public demo, so a single window is enough."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._calls: deque[float] = deque()
        self._starts: deque[float] = deque()

    def allow_call(self, limit: int, now: float) -> bool:
        return self._allow(self._calls, limit, now, 60.0)

    def allow_start(self, limit: int, now: float) -> bool:
        return self._allow(self._starts, limit, now, 3600.0)

    def reset(self) -> None:
        with self._lock:
            self._calls.clear()
            self._starts.clear()

    def _allow(self, bucket: deque[float], limit: int, now: float, window: float) -> bool:
        with self._lock:
            while bucket and now - bucket[0] > window:
                bucket.popleft()
            if len(bucket) >= limit:
                return False
            bucket.append(now)
            return True


def mcp_auth_token() -> str:
    return os.environ.get("MCP_AUTH_TOKEN", "").strip()


def mcp_auth_required() -> bool:
    """Bearer auth is on when a token is set, except the public demo stays open unless forced."""
    if not mcp_auth_token():
        return False
    force = os.environ.get("MCP_REQUIRE_AUTH", "").strip().lower() in {"1", "true", "yes", "on"}
    if config.settings.public_demo and not force:
        return False
    return True


def bearer_matches(header: str | None) -> bool:
    if not mcp_auth_required():
        return True
    token = mcp_auth_token()
    prefix = "Bearer "
    value = header or ""
    if not value.startswith(prefix):
        return False
    got = value[len(prefix):].strip()
    if len(got) != len(token):
        return False
    # Local import keeps this module light for tests that never check a header.
    import secrets
    return secrets.compare_digest(got, token)


def public_base_url() -> str:
    """Origin used for share links. Railway's public domain is used when no explicit origin is set."""
    for candidate in (
        os.environ.get("CLIPPER_PUBLIC_BASE_URL", ""),
        config.settings.clippay_public_base_url,
    ):
        text = (candidate or "").strip().rstrip("/")
        if text:
            return text
    domain = os.environ.get("RAILWAY_PUBLIC_DOMAIN", "").strip()
    if domain:
        return "https://" + domain.split("/")[0]
    return ""


def sample_video_path() -> str | None:
    env = os.environ.get("CLIPPER_SAMPLE_VIDEO", "").strip()
    if env and os.path.isfile(env):
        return env
    for relative in ("samples/sample_talk.mp4", "tests/fixtures/sample_talk.mp4"):
        path = config.PROJECT_ROOT / relative
        if path.is_file():
            return str(path)
    return None


def calls_per_minute() -> int:
    default = 20 if config.settings.public_demo else 60
    return _env_int("MCP_RATE_LIMIT_PER_MINUTE", default)


def starts_per_hour() -> int:
    default = 6 if config.settings.public_demo else 30
    return _env_int("MCP_MAX_STARTS_PER_HOUR", default)


def max_queued() -> int:
    if config.settings.public_demo:
        return max(1, config.settings.demo_max_queued_jobs)
    return _env_int("MCP_MAX_QUEUED", 8)


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or not str(raw).strip():
        return default
    try:
        value = int(str(raw).strip())
    except ValueError:
        return default
    return value if value > 0 else default


def normalize_age(value: str) -> str:
    text = " ".join((value or "").replace("_", " ").split()).lower()
    if not text:
        return ""
    code = _AGE_ALIASES.get(text) or _AGE_ALIASES.get(text.replace(" ", "_"))
    if code:
        return code
    underscored = text.replace(" ", "_")
    if underscored in config.AUDIENCE_AGES:
        return underscored
    raise ClipperError("I didn't catch that age band. Try 25 to 29, under 35, or leave age out.")


def normalize_gender(value: str) -> str:
    text = (value or "").strip().lower()
    if not text:
        return ""
    code = _GENDER_ALIASES.get(text)
    if not code:
        raise ClipperError("Say male or female, or leave gender out.")
    return code


def normalize_location(value: str) -> str:
    text = " ".join((value or "").split())
    if len(text) > 80:
        raise ClipperError("That place name is too long. Keep it under 80 characters.")
    return text


def _as_bool(value: object) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on"}
    return bool(value)


def _clip_count(value: object) -> int:
    try:
        count = int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return 3
    if count < 1:
        return 3
    return min(count, _MAX_VOICE_CLIPS)


def _duration_phrase(clip: dict) -> str:
    try:
        seconds = max(0, int(round(float(clip["end"]) - float(clip["start"]))))
    except (KeyError, TypeError, ValueError):
        return "a short moment"
    if seconds < 60:
        unit = "second" if seconds == 1 else "seconds"
        return f"{seconds} {unit}"
    minutes, rest = divmod(seconds, 60)
    unit = "minute" if minutes == 1 else "minutes"
    if rest == 0:
        return f"{minutes} {unit}"
    return f"{minutes} {unit} {rest} seconds"


def _sentence_end(text: str) -> int:
    """Index of the first ``.`` ``!`` or ``?`` that ends a sentence, or -1."""
    for index, char in enumerate(text):
        if char not in ".!?":
            continue
        nxt = index + 1
        if nxt < len(text) and not text[nxt].isspace():
            continue
        return index
    return -1


def _trim_for_speech(text: str, limit: int) -> str:
    """Fit ``text`` into ``limit`` characters without ending mid-word.

    Whole sentences are kept while they fit. Any leftover words stop on a word
    boundary, with an ellipsis when that leftover sentence is unfinished.
    """
    cleaned = " ".join((text or "").split())
    if limit <= 0 or not cleaned:
        return ""
    if len(cleaned) <= limit:
        return cleaned

    ellipsis = "..."
    sentences: list[str] = []
    rest = cleaned
    while rest:
        end = _sentence_end(rest)
        if end < 0:
            break
        sentence = rest[: end + 1]
        gap = 1 if end + 1 < len(rest) and rest[end + 1].isspace() else 0
        candidate = " ".join([*sentences, sentence])
        if len(candidate) > limit:
            break
        sentences.append(sentence)
        rest = rest[end + 1 + gap:]

    prefix = " ".join(sentences)
    if not rest:
        return prefix

    chosen: list[str] = []
    for word in rest.split():
        body = " ".join(part for part in (prefix, " ".join([*chosen, word])) if part)
        if body[-1] in ".!?" and len(body) <= limit:
            chosen.append(word)
            continue
        if len(body) + len(ellipsis) <= limit:
            chosen.append(word)
            continue
        break

    if chosen:
        body = " ".join(part for part in (prefix, " ".join(chosen)) if part)
        if body[-1] in ".!?":
            return body
        return body + ellipsis
    if prefix:
        return prefix
    return ellipsis[:limit]


def _why(clip: dict) -> str:
    fit = clip.get("audience_fit") or {}
    text = (fit.get("why") or clip.get("description") or "A self-contained moment.").strip()
    return _trim_for_speech(text, 180)


def _share_url(clip: dict) -> str | None:
    relative = clip.get("video_url")
    if not relative:
        return None
    if str(relative).startswith("http://") or str(relative).startswith("https://"):
        return str(relative)
    base = public_base_url()
    path = str(relative)
    if not base:
        return path
    return base + path if path.startswith("/") else base + "/" + path


def _clip_row(index: int, clip: dict) -> dict:
    return {
        "index": index,
        "title": clip.get("title") or "Untitled moment",
        "duration_seconds": _duration_seconds(clip),
        "duration": _duration_phrase(clip),
        "why": _why(clip),
        "start": clip.get("start"),
        "end": clip.get("end"),
        "share_url": _share_url(clip),
        "locked": bool(clip.get("locked")),
    }


def _duration_seconds(clip: dict) -> int:
    try:
        return max(0, int(round(float(clip["end"]) - float(clip["start"]))))
    except (KeyError, TypeError, ValueError):
        return 0


def _safe_error(message: str) -> str:
    text = " ".join((message or "").split())
    if not text or "Traceback" in text or len(text) > 300:
        return "I couldn't start that clip."
    return text


class ClipService:
    """The five voice tools. Each returns a short spoken line and a structured payload."""

    def __init__(self, backend: ClipBackend, *, clock=time.time) -> None:
        self.backend = backend
        self.clock = clock
        self.limiter = SlidingWindow()

    def start_clip_job(
        self,
        url: str = "",
        use_sample: bool = False,
        max_clips: int = 3,
        audience_age: str = "",
        audience_gender: str = "",
        audience_location: str = "",
    ) -> ToolPayload:
        blocked = self._gate_call()
        if blocked:
            return blocked
        try:
            use_sample = _as_bool(use_sample)
            count = _clip_count(max_clips)
            age = normalize_age(audience_age)
            gender = normalize_gender(audience_gender)
            location = normalize_location(audience_location)
        except ClipperError as exc:
            return ToolPayload(str(exc), {}, True)

        if use_sample:
            source = sample_video_path()
            if not source:
                return ToolPayload(
                    "The sample talk is not on this server. Upload a video you own, or set CLIPPER_SAMPLE_VIDEO.",
                    {},
                    True,
                )
            label = "Sample talk"
        else:
            link = (url or "").strip()
            if not link:
                return ToolPayload(
                    "Paste a video or podcast link you own, or ask me to clip the sample talk.",
                    {},
                    True,
                )
            if config.settings.public_demo:
                return ToolPayload(
                    "I can't download a link from the public demo. Upload the file you own on the Clipper page, "
                    "or ask me to clip the sample talk.",
                    {"url": link},
                    True,
                )
            try:
                classify_remote_url(link)
            except ClipperError as exc:
                return ToolPayload(str(exc), {"url": link}, True)
            source = link
            label = link if len(link) <= 180 else link[:177] + "..."

        audience_on = bool(age or gender or location)
        if audience_on and not config.settings.qloo_api_key:
            return ToolPayload(
                "Audience fit needs a Qloo key on this server. I can still clip it if you leave the audience out.",
                {},
                True,
            )
        options: dict = {"max_clips": count}
        if audience_on:
            options["audience_fit"] = True
            if age:
                options["audience_age"] = age
            if gender:
                options["audience_gender"] = gender
            if location:
                options["audience_location"] = location
        if use_sample:
            srt = os.path.splitext(source)[0] + ".srt"
            if os.path.isfile(srt):
                options["transcriber"] = "sidecar"

        if config.settings.public_demo and os.path.isfile(source):
            refused = self._demo_duration(source)
            if refused:
                return refused
        if self.backend.active_jobs() >= max_queued():
            return ToolPayload("The demo is busy right now. Please try again in a few minutes.", {}, True)
        if not self.limiter.allow_start(starts_per_hour(), self.clock()):
            return ToolPayload("I've started enough clip jobs for this hour. Try again later.", {}, True)
        try:
            job = self.backend.start_job(source, label, options)
        except ClipperError as exc:
            return ToolPayload(_safe_error(str(exc)), {}, True)
        spoken = "I've started clipping the sample talk." if use_sample else "I've started clipping that."
        spoken += " Ask me for the best moments when you want an update. The job id is on screen."
        return ToolPayload(spoken, {
            "job_id": job.get("id"),
            "status": job.get("status"),
            "source_label": job.get("source_label") or label,
            "max_clips": count,
            "audience": {"age": age, "gender": gender, "location": location} if audience_on else None,
        })

    def get_job_status(self, job_id: str = "") -> ToolPayload:
        blocked = self._gate_call()
        if blocked:
            return blocked
        job, missing = self._job(job_id)
        if missing:
            return missing
        assert job is not None
        spoken = _status_sentence(job)
        return ToolPayload(spoken, {
            "job_id": job.get("id"),
            "status": job.get("status"),
            "stage": job.get("stage"),
            "stage_label": job.get("stage_label"),
            "progress": job.get("progress"),
            "source_label": job.get("source_label"),
            "clip_count": len(job.get("results") or []),
            "error": job.get("error"),
        })

    def list_top_clips(self, job_id: str = "", limit: int = 3) -> ToolPayload:
        blocked = self._gate_call()
        if blocked:
            return blocked
        job, missing = self._job(job_id)
        if missing:
            return missing
        assert job is not None
        try:
            cap = int(limit)
        except (TypeError, ValueError):
            cap = 3
        cap = min(5, max(1, cap))
        rows = [_clip_row(index, clip) for index, clip in enumerate(job.get("results") or [], start=1)]
        rows = rows[:cap]
        if not rows:
            spoken = "No clips yet. " + _status_sentence(job)
            return ToolPayload(spoken, {"job_id": job.get("id"), "clips": []})
        lines = [f"Clip {row['index']}, {row['duration']}. {row['title']}. {row['why']}" for row in rows]
        spoken = _trim_for_speech(" ".join(lines), 500)
        return ToolPayload(spoken, {"job_id": job.get("id"), "clips": rows})

    def get_audience_fit(self, job_id: str = "") -> ToolPayload:
        blocked = self._gate_call()
        if blocked:
            return blocked
        job, missing = self._job(job_id)
        if missing:
            return missing
        assert job is not None
        notes = []
        for clip in (job.get("results") or [])[:5]:
            fit = clip.get("audience_fit") or {}
            if not fit:
                continue
            notes.append({
                "title": clip.get("title") or "Untitled moment",
                "audience": fit.get("audience") or "",
                "score": fit.get("score"),
                "why": (fit.get("why") or "")[:180],
                "entities": [
                    {"name": entity.get("name"), "affinity": entity.get("affinity")}
                    for entity in (fit.get("entities") or [])[:3]
                    if isinstance(entity, dict)
                ],
            })
        if not notes:
            return ToolPayload(
                "This job wasn't ranked for a specific audience. Start another and tell me a city or an age band.",
                {"job_id": job.get("id"), "notes": []},
            )
        first = notes[0]
        score_bit = ""
        if isinstance(first.get("score"), (int, float)):
            score_bit = f" Fit is about {int(round(float(first['score']) * 100))} percent."
        why = first.get("why") or "Qloo ranked this moment for that audience."
        spoken = f"{first['title']}.{score_bit} {why}".strip()
        if len(notes) > 1:
            spoken += f" I have notes for {len(notes)} clips on screen."
        return ToolPayload(spoken, {"job_id": job.get("id"), "notes": notes})

    def get_clip_links(self, job_id: str = "") -> ToolPayload:
        blocked = self._gate_call()
        if blocked:
            return blocked
        job, missing = self._job(job_id)
        if missing:
            return missing
        assert job is not None
        links = []
        for index, clip in enumerate(job.get("results") or [], start=1):
            url = _share_url(clip)
            if not url:
                continue
            links.append({
                "index": index,
                "title": clip.get("title") or "Untitled moment",
                "url": url,
                "duration": _duration_phrase(clip),
                "locked": bool(clip.get("locked")),
            })
        if not links:
            return ToolPayload(
                "No shareable clips yet. " + _status_sentence(job),
                {"job_id": job.get("id"), "links": []},
            )
        first = links[0]
        spoken = (
            f"I have {len(links)} share link{'s' if len(links) != 1 else ''} on screen. "
            f"The first is {first['title']}, {first['duration']}."
        )
        return ToolPayload(spoken, {"job_id": job.get("id"), "links": links})

    def guide_text(self) -> str:
        demo = "The public demo does not download links. Upload a file you own, or ask to clip the sample talk."
        local = "This server can clip a YouTube link or a direct media file you have the rights to use."
        policy = demo if config.settings.public_demo else local
        return (
            "Open Source Clipper, voice tools. "
            "start_clip_job begins a job from a link you own, or from the built-in sample. "
            "get_job_status checks the latest job, or a job id. "
            "list_top_clips reads the strongest moments, how long they are, and why they work. "
            "get_audience_fit reads Qloo notes when the job was started with an age, gender, or city. "
            "get_clip_links returns shareable clip URLs. "
            + policy
        )

    def job_resource_text(self, job_id: str) -> str:
        payload = self.get_job_status(job_id)
        if payload.is_error:
            raise ClipperError(payload.spoken)
        clips = self.list_top_clips(job_id, limit=5)
        lines = [payload.spoken]
        for row in clips.data.get("clips") or []:
            lines.append(f"{row['index']}. {row['title']} ({row['duration']}). {row['why']}")
        return "\n".join(lines)

    def _gate_call(self) -> ToolPayload | None:
        if self.limiter.allow_call(calls_per_minute(), self.clock()):
            return None
        return ToolPayload("I'm getting too many requests. Wait a minute and try again.", {}, True)

    def _demo_duration(self, source: str) -> ToolPayload | None:
        from . import pipeline

        try:
            pipeline.enforce_demo_duration(pipeline.probe_media_duration(source))
        except ClipperError as exc:
            return ToolPayload(_safe_error(str(exc)), {}, True)
        return None

    def _job(self, job_id: str) -> tuple[dict | None, ToolPayload | None]:
        text = (job_id or "").strip().lower()
        if text:
            if not _JOB_ID.fullmatch(text):
                return None, ToolPayload(
                    "That job id doesn't look right. It should be 12 letters or numbers.",
                    {"job_id": text},
                    True,
                )
            job = self.backend.get_job(text)
            if not job:
                return None, ToolPayload("I can't find that job. It may have expired.", {"job_id": text}, True)
            return job, None
        jobs = self.backend.list_jobs()
        if not jobs:
            return None, ToolPayload(
                "There isn't a clip job yet. Give me a video link, or ask me to clip the sample.",
                {},
                True,
            )
        return jobs[0], None


def _status_sentence(job: dict) -> str:
    status = job.get("status") or ""
    label = (job.get("stage_label") or job.get("stage") or "working")
    try:
        percent = int(round(float(job.get("progress") or 0) * 100))
    except (TypeError, ValueError):
        percent = 0
    count = len(job.get("results") or [])
    if status == "done":
        noun = "clip" if count == 1 else "clips"
        verb = "is" if count == 1 else "are"
        return f"It's done. {count} {noun} {verb} ready."
    if status == "error":
        return "Something went wrong while clipping."
    if status == "cancelled":
        return "That job was cancelled."
    if status in {"queued", "running", "preview_ready", "awaiting_payment"}:
        plain = str(label).replace("…", "").replace("...", "").strip().lower()
        return f"It's {plain}, about {percent} percent."
    return f"The job status is {status or 'unknown'}."

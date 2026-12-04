"""Core Clipper pipeline.

download/import -> transcribe (faster-whisper) -> AI clip selection ->
ffmpeg cut with burned-in captions -> per-platform caption sidecar JSON.
"""
from __future__ import annotations

import json
import math
import os
import re
import shlex
import shutil
import subprocess
import tempfile
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import Callable
from urllib.parse import urljoin, urlparse

from . import config, llm
from .errors import ClipperError, ClipPlanValidationError
from .sources import VIDEO_EXTENSIONS, classify_remote_url, extract_youtube_video_id

__all__ = ["ClipperError", "ClipPlanValidationError", "extract_youtube_video_id", "VIDEO_EXTENSIONS"]

CLIP_POLICY_VERSION = "2026-08-30"


def S() -> config.Settings:
    return config.settings


def configure(new_settings: config.Settings) -> None:
    """Swap the active settings (used by the web UI for per-job options).

    ``auto`` and a keyed provider with no key are resolved first, so clip
    selection falls back to the offline heuristic instead of calling out.
    """
    resolved = new_settings.normalized()
    if resolved.ai_provider != new_settings.ai_provider:
        level = "WARN" if new_settings.ai_provider in config.KEYED_PROVIDERS else "INFO"
        log(f"AI provider {new_settings.ai_provider!r} resolved to {resolved.ai_provider!r}.", level)
    resolved.validate()
    config.settings = resolved


# ─────────────────────────────────────────────────────────────────────────────
# Logging / progress hooks
# ─────────────────────────────────────────────────────────────────────────────

LogListener = Callable[[str, str], None]
ProgressListener = Callable[[str, float], None]
_log_listeners: list[LogListener] = []
_progress_listeners: list[ProgressListener] = []


def add_log_listener(fn: LogListener) -> None:
    _log_listeners.append(fn)


def remove_log_listener(fn: LogListener) -> None:
    if fn in _log_listeners:
        _log_listeners.remove(fn)


def add_progress_listener(fn: ProgressListener) -> None:
    _progress_listeners.append(fn)


def remove_progress_listener(fn: ProgressListener) -> None:
    if fn in _progress_listeners:
        _progress_listeners.remove(fn)


def log(msg: str, level: str = "INFO") -> None:
    icons = {"INFO": "i ", "OK": "OK", "WARN": "!!", "ERR": "XX", "STEP": ">>"}
    timestamp = datetime.now().strftime("%H:%M:%S")
    print(f"[{timestamp}] {icons.get(level, '  ')}  {msg}", flush=True)
    for fn in list(_log_listeners):
        try:
            fn(msg, level)
        except Exception:
            pass


def progress(stage: str, fraction: float) -> None:
    for fn in list(_progress_listeners):
        try:
            fn(stage, max(0.0, min(1.0, fraction)))
        except Exception:
            pass


def run(cmd: list[str], **kwargs) -> subprocess.CompletedProcess:
    log(f"Running: {' '.join(cmd[:6])}{'...' if len(cmd) > 6 else ''}")
    return subprocess.run(cmd, check=True, capture_output=True, text=True, **kwargs)


# ─────────────────────────────────────────────────────────────────────────────
# Source identification
# ─────────────────────────────────────────────────────────────────────────────

def is_local_video(source: str) -> bool:
    return bool(source) and os.path.isfile(os.path.expanduser(source))


# ─────────────────────────────────────────────────────────────────────────────
# Policy helpers
# ─────────────────────────────────────────────────────────────────────────────

def seconds_to_hms(secs: float) -> str:
    secs = max(0.0, float(secs))
    h = int(secs // 3600)
    m = int((secs % 3600) // 60)
    s = secs % 60
    return f"{h:02d}:{m:02d}:{s:06.3f}"


def clip_target_for_duration(source_duration_seconds: float) -> tuple[int, int]:
    """Return the (advisory minimum, binding maximum) clip target."""
    try:
        seconds = float(source_duration_seconds)
    except (TypeError, ValueError) as e:
        raise ValueError("source duration must be numeric") from e
    if not math.isfinite(seconds) or seconds <= 0:
        raise ValueError("source duration must be a finite positive number")

    if seconds < 15 * 60:
        target = (2, 4)
    elif seconds < 30 * 60:
        target = (4, 6)
    elif seconds < 45 * 60:
        target = (6, 8)
    elif seconds < 60 * 60:
        target = (8, 10)
    elif seconds < 90 * 60:
        target = (10, 14)
    elif seconds <= 120 * 60:
        target = (12, 18)
    else:
        target = (15, 25)

    override = S().max_clips
    if override and override > 0:
        return (min(target[0], override), override)
    return target


def probe_media_duration(video_path: str) -> float:
    try:
        result = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration",
             "-of", "default=noprint_wrappers=1:nokey=1", video_path],
            capture_output=True, text=True, check=True,
        )
        seconds = float(result.stdout.strip())
    except (OSError, subprocess.CalledProcessError, TypeError, ValueError) as e:
        raise ClipperError(f"Could not determine source duration with ffprobe: {video_path}") from e
    if not math.isfinite(seconds) or seconds <= 0:
        raise ClipperError(f"ffprobe returned an invalid source duration: {seconds!r}")
    return seconds


def enforce_demo_duration(seconds: float) -> None:
    """In public-demo mode, refuse sources longer than the configured cap."""
    cap = S().demo_max_video_seconds
    if S().public_demo and seconds > cap:
        raise ClipperError(f"The public demo accepts videos up to {cap / 60:g} minutes; this one is {seconds / 60:.1f}.")


def source_duration_from_meta(meta: dict, video_path: str) -> float:
    raw = meta.get("source_duration_seconds") if isinstance(meta, dict) else None
    try:
        seconds = float(raw)
    except (TypeError, ValueError):
        seconds = 0.0
    if math.isfinite(seconds) and seconds > 0:
        return seconds
    return probe_media_duration(video_path)


def build_clip_provenance(
    *,
    source_url: str,
    source_video_id: str | None,
    source_title: str,
    source_duration_seconds: float,
    clip: dict,
) -> dict:
    """Build and verify the source/clip provenance sidecar block.

    ``source_url`` is either a YouTube URL or ``file:<name>`` for local uploads.
    """
    if source_url.startswith("file:"):
        source_type, extracted_id = "file", None
        if source_video_id is not None:
            raise ValueError("local file sources do not carry a video ID")
    else:
        source_type = "youtube"
        extracted_id = extract_youtube_video_id(source_url)
        if extracted_id is None:
            raise ValueError(f"could not extract an exact YouTube video ID from: {source_url!r}")
        if source_video_id is not None and source_video_id != extracted_id:
            raise ValueError(
                f"source video ID mismatch: URL has {extracted_id!r}, supplied {source_video_id!r}"
            )

    try:
        source_duration = float(source_duration_seconds)
        start = float(clip["start"])
        end = float(clip["end"])
    except (KeyError, TypeError, ValueError) as e:
        raise ValueError("provenance requires numeric source duration and clip start/end") from e
    if not all(math.isfinite(v) for v in (source_duration, start, end)):
        raise ValueError("provenance duration and timestamps must be finite")
    if source_duration <= 0 or start < 0 or end <= start or end > source_duration:
        raise ValueError("provenance timestamps must be ordered and within the source")

    clip_duration = end - start
    if clip_duration < S().min_clip_seconds or clip_duration > S().max_clip_seconds:
        raise ValueError(
            f"provenance clip duration must be {S().min_clip_seconds:g}-{S().max_clip_seconds:g} seconds"
        )
    return {
        "source_type": source_type,
        "source_url": source_url,
        "source_video_id": extracted_id,
        "source_title": str(source_title),
        "source_duration_seconds": source_duration,
        "clip_start_seconds": start,
        "clip_end_seconds": end,
        "clip_duration_seconds": round(clip_duration, 6),
        "clip_policy_version": CLIP_POLICY_VERSION,
    }


def validate_clip_plan(raw_clips: list, source_duration_seconds: float) -> tuple[list[dict], list[str]]:
    """Normalize and validate a complete clip plan before rendering anything.

    Hard gates: finite numeric timestamps, source bounds, min/max duration,
    chronological output, no overlap, and the duration-tier maximum. The tier
    minimum is advisory because quality wins over quota.
    """
    try:
        source_duration = float(source_duration_seconds)
    except (TypeError, ValueError) as e:
        raise ClipPlanValidationError("source duration must be numeric") from e
    if not math.isfinite(source_duration) or source_duration <= 0:
        raise ClipPlanValidationError("source duration must be a finite positive number")
    if not isinstance(raw_clips, list):
        raise ClipPlanValidationError("clip plan must be a JSON array")

    lo, hi = S().min_clip_seconds, S().max_clip_seconds
    target_min, target_max = clip_target_for_duration(source_duration)
    normalized: list[dict] = []
    errors: list[str] = []

    for i, raw_clip in enumerate(raw_clips, start=1):
        if not isinstance(raw_clip, dict):
            errors.append(f"clip {i}: entry must be an object")
            continue
        if "start" not in raw_clip or "end" not in raw_clip:
            errors.append(f"clip {i}: missing start/end")
            continue
        try:
            start = float(raw_clip["start"])
            end = float(raw_clip["end"])
        except (TypeError, ValueError):
            errors.append(f"clip {i}: start/end must be numeric")
            continue
        if not math.isfinite(start) or not math.isfinite(end):
            errors.append(f"clip {i}: start/end must be finite")
            continue
        if start < 0:
            errors.append(f"clip {i}: start must be >= 0 (got {start:.3f})")
            continue
        if end <= start:
            errors.append(f"clip {i}: end must be greater than start")
            continue
        if end > source_duration:
            errors.append(f"clip {i}: end {end:.3f}s exceeds source duration {source_duration:.3f}s")
            continue
        duration = end - start
        if duration < lo or duration > hi:
            errors.append(f"clip {i}: duration {duration:.3f}s is outside the hard {lo:g}-{hi:g}s range")
            continue
        clip = dict(raw_clip)
        clip["start"] = start
        clip["end"] = end
        normalized.append(clip)

    normalized.sort(key=lambda c: (c["start"], c["end"]))
    for previous, current in zip(normalized, normalized[1:]):
        if current["start"] < previous["end"]:
            errors.append(
                "clips overlap: "
                f"'{previous.get('title', '?')}' [{previous['start']:.3f}, {previous['end']:.3f}] "
                f"and '{current.get('title', '?')}' [{current['start']:.3f}, {current['end']:.3f}]"
            )
    if len(normalized) > target_max:
        errors.append(
            f"plan has {len(normalized)} clips; source duration {source_duration:.3f}s "
            f"has a binding maximum of {target_max}. Curate the strongest clips; do not truncate by position"
        )
    if errors:
        raise ClipPlanValidationError("\n".join(errors))

    warnings: list[str] = []
    if len(normalized) < target_min:
        warnings.append(
            f"plan has {len(normalized)} clips, below the {target_min}-{target_max} target; "
            "proceeding because quality takes priority over quota"
        )
    return normalized, warnings


def sanitize_filename(name: str) -> str:
    name = re.sub(r"[^\w\s\-]", "", name)
    name = re.sub(r"\s+", "_", name.strip())
    return name[:50]


def slugify(name: str, max_len: int = 40) -> str:
    name = re.sub(r"[^\w\s\-]", "", name).lower()
    name = re.sub(r"[\s_]+", "-", name.strip())
    name = re.sub(r"-+", "-", name).strip("-")
    return (name or "clip")[:max_len]


def _load_rotation_counter() -> int:
    try:
        with open(S().rotation_state_file, "r", encoding="utf-8") as f:
            return int(json.load(f).get("rotation_counter", 0))
    except Exception:
        return 0


def _save_rotation_counter(counter: int) -> None:
    path = S().rotation_state_file
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"rotation_counter": int(counter)}, f)
        os.replace(tmp, path)
    except Exception as e:
        log(f"  (rotation counter save failed: {e})", "WARN")


def next_rotation_idx() -> int:
    idx = _load_rotation_counter()
    _save_rotation_counter(idx + 1)
    return idx


# ─────────────────────────────────────────────────────────────────────────────
# STEP 1 — DOWNLOAD / IMPORT
# ─────────────────────────────────────────────────────────────────────────────

def _ytdlp_base() -> list[str]:
    cmd = [S().ytdlp_bin]
    if S().ytdlp_cookies_browser:
        cmd += ["--cookies-from-browser", S().ytdlp_cookies_browser]
    if S().ytdlp_extra_args:
        cmd += shlex.split(S().ytdlp_extra_args)
    return cmd


def download_video(url: str, dest_dir: str) -> str:
    """Download best mp4+audio with yt-dlp. Returns path to merged file."""
    log("Downloading video with yt-dlp...", "STEP")
    output_template = os.path.join(dest_dir, "source.%(ext)s")
    cmd = _ytdlp_base() + [
        "--sleep-requests", "1",
        "--format", "bestvideo[ext=mp4]+bestaudio[ext=m4a]/best[ext=mp4]/best",
        "--merge-output-format", "mp4",
        "--output", output_template,
        "--no-playlist",
        url,
    ]
    try:
        run(cmd)
    except FileNotFoundError as e:
        raise ClipperError("yt-dlp is not installed. See README > Install.") from e
    except subprocess.CalledProcessError as e:
        log(f"yt-dlp failed:\n{e.stderr}", "ERR")
        raise ClipperError("Download failed. Check the URL and that yt-dlp is up to date.") from e
    candidates = sorted(Path(dest_dir).glob("source.*"))
    if not candidates:
        raise ClipperError("yt-dlp finished but no output file was found.")
    video_path = str(candidates[0])
    log(f"Downloaded -> {video_path}", "OK")
    return video_path


def import_local_video(path: str, dest_dir: str) -> str:
    """Copy (or link) a local video into the working directory."""
    src = Path(os.path.expanduser(path)).resolve()
    if not src.is_file():
        raise ClipperError(f"Video file not found: {path}")
    if src.suffix.lower() not in VIDEO_EXTENSIONS:
        raise ClipperError(f"Unsupported video type {src.suffix!r}; use one of {sorted(VIDEO_EXTENSIONS)}")
    dest = Path(dest_dir) / f"source{src.suffix.lower()}"
    if src != dest.resolve():
        shutil.copy2(src, dest)
    sidecar_srt = src.with_suffix(".srt")
    if S().transcriber == "sidecar" and sidecar_srt.is_file():
        shutil.copy2(sidecar_srt, dest.with_suffix(".srt"))
    log(f"Using local video -> {dest}", "OK")
    return str(dest)


def get_video_title(url: str) -> str:
    try:
        result = subprocess.run(
            _ytdlp_base() + ["--print", "title", "--no-playlist", url],
            capture_output=True, text=True, check=True,
        )
        return result.stdout.strip() or "video"
    except Exception:
        return "video"


# ─────────────────────────────────────────────────────────────────────────────
# STEP 2 — TRANSCRIBE
# ─────────────────────────────────────────────────────────────────────────────

def seconds_to_srt(secs: float) -> str:
    secs = max(0.0, secs)
    total_ms = int(round(secs * 1000))
    h, rem = divmod(total_ms, 3_600_000)
    m, rem = divmod(rem, 60_000)
    s, ms = divmod(rem, 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def parse_srt(srt_text: str) -> list[dict]:
    """Parse SRT text into ``[{"start", "end", "text"}]`` segments."""
    segs: list[dict] = []
    for block in re.split(r"\n\s*\n", srt_text.strip()):
        lines = block.strip().splitlines()
        if len(lines) < 3:
            continue
        m = re.match(r"(\d{2}):(\d{2}):(\d{2}),(\d{3})\s*-->\s*(\d{2}):(\d{2}):(\d{2}),(\d{3})", lines[1])
        if not m:
            continue
        g = m.groups()
        text = re.sub(r"<[^>]+>", "", " ".join(line.strip() for line in lines[2:]))
        segs.append({"start": _srt_ts_to_seconds(*g[:4]), "end": _srt_ts_to_seconds(*g[4:]), "text": text})
    return segs


def _transcribe_from_sidecar(video_path: str, work_dir: str) -> tuple[str, str, list[dict]]:
    """Deterministic 'transcription': reuse ``<video>.srt`` shipped next to the source (tests/CI)."""
    srt_in = Path(video_path).with_suffix(".srt")
    if not srt_in.is_file():
        raise ClipperError(f"CLIPPER_TRANSCRIBER=sidecar but no transcript found at {srt_in.name}")
    log(f"Using sidecar transcript {srt_in.name} (no speech model)...", "STEP")
    seg_dicts = parse_srt(srt_in.read_text(encoding="utf-8"))
    srt_path = os.path.join(work_dir, "transcript.srt")
    if os.path.abspath(srt_path) != str(srt_in.resolve()):
        shutil.copyfile(srt_in, srt_path)
    plain = "\n".join(f"[{s['start']:.1f}s - {s['end']:.1f}s] {s['text']}" for s in seg_dicts)
    log(f"Transcript loaded ({len(seg_dicts)} segments).", "OK")
    return plain, srt_path, seg_dicts


def transcribe_video(video_path: str, work_dir: str) -> tuple[str, str, list[dict]]:
    """Transcribe with faster-whisper. Returns (plain_text, srt_path, segments)."""
    if S().transcriber == "sidecar":
        return _transcribe_from_sidecar(video_path, work_dir)
    log(f"Transcribing with faster-whisper ({S().whisper_model} model)...", "STEP")
    try:
        from faster_whisper import WhisperModel
    except ImportError as e:
        raise ClipperError("faster-whisper is not installed. Run: pip install -r requirements.txt") from e

    model = WhisperModel(S().whisper_model, device=S().whisper_device, compute_type=S().whisper_compute_type)
    segments, info = model.transcribe(video_path, beam_size=5, language=None)
    log(f"Detected language: {info.language} (confidence {info.language_probability:.0%})", "OK")
    duration = float(getattr(info, "duration", 0) or 0)

    srt_lines, plain_lines, seg_dicts = [], [], []
    for i, seg in enumerate(segments, start=1):
        text = seg.text.strip()
        seg_dicts.append({"start": float(seg.start), "end": float(seg.end), "text": text})
        srt_lines.append(f"{i}\n{seconds_to_srt(seg.start)} --> {seconds_to_srt(seg.end)}\n{text}\n")
        plain_lines.append(f"[{seg.start:.1f}s - {seg.end:.1f}s] {text}")
        if duration > 0:
            progress("transcribe", float(seg.end) / duration)

    srt_path = os.path.join(work_dir, "transcript.srt")
    with open(srt_path, "w", encoding="utf-8") as f:
        f.write("\n".join(srt_lines))
    log(f"Transcription done ({len(seg_dicts)} segments).", "OK")
    return "\n".join(plain_lines), srt_path, seg_dicts


def _srt_ts_to_seconds(h: str, m: str, s: str, ms: str) -> float:
    return int(h) * 3600 + int(m) * 60 + int(s) + int(ms) / 1000.0


def _seconds_to_ass_ts(total: float) -> str:
    total = max(0.0, total)
    h = int(total // 3600)
    m = int((total % 3600) // 60)
    s = int(total % 60)
    cs = int((total * 100) % 100)
    return f"{h}:{m:02d}:{s:02d}.{cs:02d}"


def srt_to_ass(srt_path: str, clip_start: float = 0, clip_end: float = 0) -> str:
    """Convert SRT to styled ASS, optionally windowed and re-based to a clip."""
    tag = f"_clip_{int(clip_start)}_{int(clip_end)}" if (clip_start > 0 or clip_end > 0) else ""
    ass_path = srt_path.rsplit(".", 1)[0] + f"{tag}.ass"
    w, h = S().video_width, S().video_height
    font_size = max(24, int(h * 0.045))
    header = f"""\
[Script Info]
ScriptType: v4.00+
PlayResX: {w}
PlayResY: {h}
WrapStyle: 0

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Default,Arial,{font_size},&H00FFFFFF,&H000000FF,&H00000000,&H80000000,-1,0,0,0,100,100,0,0,1,4,2,2,20,20,60,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
    with open(srt_path, "r", encoding="utf-8") as f:
        srt_content = f.read()

    do_clip = clip_start > 0 or clip_end > 0
    events = []
    for block in re.split(r"\n\s*\n", srt_content.strip()):
        lines = block.strip().splitlines()
        if len(lines) < 3:
            continue
        text = re.sub(r"<[^>]+>", "", " ".join(l.strip() for l in lines[2:]))
        m = re.match(r"(\d{2}):(\d{2}):(\d{2}),(\d{3})\s*-->\s*(\d{2}):(\d{2}):(\d{2}),(\d{3})", lines[1])
        if not m:
            continue
        g = m.groups()
        sub_start = _srt_ts_to_seconds(*g[:4])
        sub_end = _srt_ts_to_seconds(*g[4:])
        if do_clip:
            if sub_end <= clip_start or sub_start >= clip_end:
                continue
            sub_start = max(sub_start, clip_start) - clip_start
            sub_end = min(sub_end, clip_end) - clip_start
        events.append(
            f"Dialogue: 0,{_seconds_to_ass_ts(sub_start)},{_seconds_to_ass_ts(sub_end)},Default,,0,0,0,,{text}"
        )
    with open(ass_path, "w", encoding="utf-8") as f:
        f.write(header)
        f.write("\n".join(events))
        f.write("\n")
    return ass_path


# ─────────────────────────────────────────────────────────────────────────────
# STEP 3 — AI CLIP SELECTION
# ─────────────────────────────────────────────────────────────────────────────

CLIP_SELECTION_PROMPT = """\
You are an expert short-form video editor. Your job is to find the strongest \
moments in the transcript below that would land as standalone short videos.

This source has a target range of {min_clips}-{max_clips} clips:
- Aim for at least {min_clips} only when that many moments genuinely clear the quality bar.
- NEVER return more than {max_clips} clips.
- Return fewer than {min_clips}, including zero, when the transcript does not contain \
enough strong standalone moments. NEVER pad with weak clips to reach the target.

Criteria for a clip that clears the bar:
- Self-contained: makes sense without surrounding context
- Has a strong hook in the first 3 seconds (question, claim, name drop, tension)
- Emotionally engaging, surprising, insightful, or highly informative
- Between {min_secs} and {max_secs} seconds long
- Ends on a satisfying beat (punchline, conclusion, insight, clean stop)
- Does not end mid-sentence or mid-thought

Transcript (each line shows [start_seconds - end_seconds] text):
{transcript}

Return ONLY a valid JSON array (no markdown, no explanation, no trailing commentary). \
The array can contain zero through {max_clips} objects. Each object must look like:
[
  {{
    "title": "Short punchy clip title (max 6 words)",
    "start": <float seconds>,
    "end": <float seconds>,
    "reason": "One sentence explaining why this clip works",
    "hook": "The opening line / hook of this clip"
  }},
  ...
]

Rules:
- start and end must be floating-point seconds from the transcript timestamps
- (end - start) must be between {min_secs} and {max_secs}
- Clips must not overlap each other
- Return clips in chronological order by start time
- Choose moments by quality, not by position in the video
"""


def _validate_clip_durations(clips: list) -> list[dict]:
    valid = []
    lo, hi = S().min_clip_seconds, S().max_clip_seconds
    for c in clips:
        if not isinstance(c, dict):
            continue
        try:
            start, end = float(c["start"]), float(c["end"])
        except (KeyError, TypeError, ValueError):
            log(f"Skipping clip '{c.get('title')}' - start/end must be numeric", "WARN")
            continue
        if not math.isfinite(start) or not math.isfinite(end):
            continue
        duration = end - start
        if duration < lo or duration > hi:
            log(f"Skipping clip '{c.get('title')}' - duration {duration:.1f}s outside {lo:g}-{hi:g}s", "WARN")
            continue
        candidate = dict(c)
        candidate["start"], candidate["end"] = start, end
        valid.append(candidate)
    return valid


def _dedupe_clips_by_start(clips: list[dict], tolerance_secs: float) -> list[dict]:
    out: list[dict] = []
    for c in sorted(clips, key=lambda c: float(c.get("start", 0.0))):
        s = float(c.get("start", 0.0))
        if out and abs(s - float(out[-1].get("start", 0.0))) < tolerance_secs:
            continue
        out.append(c)
    return out


def _ai_clip_pass(transcript_text: str, min_clips: int, max_clips_hint: int,
                  call: Callable[[str], str] | None = None) -> list[dict]:
    prompt = CLIP_SELECTION_PROMPT.format(
        min_clips=min_clips, max_clips=max_clips_hint,
        min_secs=f"{S().min_clip_seconds:g}", max_secs=f"{S().max_clip_seconds:g}",
        transcript=transcript_text,
    )
    raw_response = (call or _call_ai)(prompt)
    try:
        clips = json.loads(_extract_json(raw_response))
    except json.JSONDecodeError as e:
        log(f"Could not parse AI response as JSON:\n{raw_response[:500]}", "ERR")
        raise ClipperError("AI returned invalid JSON.") from e
    if not isinstance(clips, list):
        raise ClipperError("AI JSON response is not a list.")
    return clips


def _rank_down_to(clips: list[dict], limit: int) -> list[dict]:
    """Keep at most ``limit`` non-overlapping clips (earliest-wins on overlap)."""
    kept: list[dict] = []
    for c in sorted(clips, key=lambda c: c["start"]):
        if kept and c["start"] < kept[-1]["end"]:
            continue
        kept.append(c)
    if len(kept) > limit:
        step = len(kept) / limit
        kept = [kept[int(i * step)] for i in range(limit)]
    return kept


_TRANSCRIPT_LINE_RE = re.compile(r"^\[(\d+(?:\.\d+)?)s - (\d+(?:\.\d+)?)s\]\s?(.*)$")
_HOOK_WORDS = ("why", "how", "what", "here's", "here is", "the secret", "the truth", "imagine", "never", "stop")


def _parse_transcript_lines(transcript: str) -> list[dict]:
    segs = []
    for line in transcript.strip().splitlines():
        m = _TRANSCRIPT_LINE_RE.match(line.strip())
        if m:
            segs.append({"start": float(m.group(1)), "end": float(m.group(2)), "text": m.group(3).strip()})
    return segs


def _hook_score(text: str) -> float:
    t = text.lower().strip()
    score = 2.0 if t.endswith("?") else 0.0
    score += 1.0 if t.startswith(_HOOK_WORDS) else 0.0
    score += 0.5 if any(ch.isdigit() for ch in t) else 0.0
    return score


def heuristic_pick(transcript: str, source_duration_seconds: float, limit: int | None = None) -> list[dict]:
    """Deterministic, offline clip picker (no LLM).

    Builds one candidate window per segment start (the longest run of whole
    segments that fits the min/max length), scores it by hook strength, clean
    ending and speech density, then keeps the best non-overlapping windows up
    to the binding maximum. Same transcript in -> same plan out, which makes it
    the picker for golden-plan regression tests and the no-API-key demo fallback.
    ``limit`` widens/narrows the pool (default: the duration tier's binding maximum).
    """
    segs = _parse_transcript_lines(transcript)
    lo, hi = S().min_clip_seconds, S().max_clip_seconds
    _, target_max = clip_target_for_duration(source_duration_seconds)
    if limit is not None:
        target_max = limit
    candidates: list[dict] = []
    for i, first in enumerate(segs):
        best_j = None
        for j in range(i, len(segs)):
            dur = segs[j]["end"] - first["start"]
            if dur > hi:
                break
            if dur >= lo:
                best_j = j
        if best_j is None:
            continue
        window = segs[i:best_j + 1]
        start, end = first["start"], min(window[-1]["end"], float(source_duration_seconds))
        if end - start < lo:
            continue
        words = sum(len(s["text"].split()) for s in window)
        last = window[-1]["text"].rstrip()
        score = _hook_score(first["text"]) + (1.0 if last.endswith((".", "!")) else 0.0) + words / (end - start) / 3
        title_words = re.sub(r"[^\w\s'-]", "", first["text"]).split()[:6]
        candidates.append({
            "title": " ".join(title_words) or f"Clip at {start:.0f}s",
            "start": round(start, 3), "end": round(end, 3),
            "reason": f"Heuristic pick (score {score:.2f}): strong opening line and clean ending.",
            "hook": first["text"], "score": round(score, 4),
        })
    chosen: list[dict] = []
    for c in sorted(candidates, key=lambda c: (-c["score"], c["start"])):
        if len(chosen) >= target_max:
            break
        if all(c["end"] <= k["start"] or c["start"] >= k["end"] for k in chosen):
            chosen.append(c)
    return sorted(chosen, key=lambda c: c["start"])


def select_clips_with_ai(transcript: str, source_duration_seconds: float) -> list[dict]:
    resolved = S().normalized()
    if resolved is not S():
        configure(resolved)
    if S().picker == "agentic" or S().audience_fit or S().tavily_enrich:
        from .v2 import select_clips_v2  # agentic picker / Qloo audience fit / Tavily enrichment

        return select_clips_v2(transcript, source_duration_seconds)
    if S().ai_provider == "heuristic":
        log("Selecting clips with the deterministic heuristic picker (no AI)...", "STEP")
        valid_clips, warnings = validate_clip_plan(heuristic_pick(transcript, source_duration_seconds),
                                                   source_duration_seconds)
        for w in warnings:
            log(w, "WARN")
        log(f"Heuristic picker selected {len(valid_clips)} clips.", "OK")
        return valid_clips
    log(f"Selecting clips with AI ({S().ai_provider} / {llm.model_label()})...", "STEP")
    lines = transcript.strip().splitlines()
    n = len(lines)
    target_min, target_max = clip_target_for_duration(source_duration_seconds)
    log(f"  Source duration: {source_duration_seconds:.1f}s - target {target_min}-{target_max} clips")

    chunk_size, overlap = S().chunk_size, S().chunk_overlap
    if n <= chunk_size:
        candidates = _validate_clip_durations(_ai_clip_pass(transcript, target_min, target_max))
    else:
        step = max(1, chunk_size - overlap)
        chunks_total = max(1, (n - overlap + step - 1) // step)
        log(f"  Transcript: {n} segments - chunked selection across {chunks_total} windows")
        all_raw: list[dict] = []
        start, idx = 0, 0
        while start < n:
            end = min(start + chunk_size, n)
            idx += 1
            log(f"  Chunk {idx}/{chunks_total}: segments {start}-{end - 1}", "STEP")
            all_raw.extend(_ai_clip_pass("\n".join(lines[start:end]), 0, 4))
            progress("select", idx / chunks_total)
            if end >= n:
                break
            start = end - overlap
        candidates = _dedupe_clips_by_start(_validate_clip_durations(all_raw), S().dedup_tolerance_secs)
        if len(candidates) > target_max:
            log(f"  {len(candidates)} candidates exceed max {target_max}; thinning evenly across the source", "WARN")
            candidates = _rank_down_to(candidates, target_max)

    try:
        valid_clips, warnings = validate_clip_plan(candidates, source_duration_seconds)
    except ClipPlanValidationError as e:
        log(f"AI clip plan failed policy validation:\n{e}", "ERR")
        raise ClipperError("AI clip plan failed validation; try again or supply a clips.json manually.") from e
    for w in warnings:
        log(w, "WARN")
    log(f"AI selected {len(valid_clips)} clips.", "OK")
    for i, c in enumerate(valid_clips, 1):
        log(f"  Clip {i}: '{c.get('title', '?')}' [{c['start']:.1f}s -> {c['end']:.1f}s]")
    return valid_clips


def _extract_json(text: str, prefer: str = "array") -> str:
    text = re.sub(r"```(?:json)?\s*", "", text)
    text = re.sub(r"```", "", text)
    order = [r"\{.*\}", r"\[.*\]"] if prefer == "object" else [r"\[.*\]", r"\{.*\}"]
    for rx in order:
        m = re.search(rx, text, re.DOTALL)
        if m:
            return m.group(0)
    return text.strip()


def _call_ai(prompt: str) -> str:
    """Complete ``prompt`` with the configured provider (see clipper/llm.py)."""
    return llm.complete(prompt)


def _call_ollama(prompt: str) -> str:
    return llm.get_provider("ollama").complete(prompt)


def _call_claude(prompt: str) -> str:
    return llm.get_provider("claude").complete(prompt)


def _call_gemini(prompt: str) -> str:
    return llm.get_provider("gemini").complete(prompt)


# ─────────────────────────────────────────────────────────────────────────────
# STEP 4 — VIDEO PROCESSING
# ─────────────────────────────────────────────────────────────────────────────

_subtitle_filter_available: bool | None = None


def _ffmpeg_has_subtitles() -> bool:
    global _subtitle_filter_available
    if _subtitle_filter_available is None:
        try:
            r = subprocess.run(["ffmpeg", "-hide_banner", "-filters"], capture_output=True, text=True, timeout=10)
            _subtitle_filter_available = " subtitles " in (r.stdout + r.stderr)
        except Exception:
            _subtitle_filter_available = False
    return _subtitle_filter_available


def build_video_filter(width: int, height: int, *, captions_basename: str | None = None,
                       watermark: str = "") -> str:
    """ffmpeg ``-vf`` graph for one clip.

    An empty watermark reproduces the historical scale/pad/caption graph. A
    watermark is a drawtext line at the top so burned-in captions stay readable.
    Characters outside a small safe set are dropped so the text cannot add
    extra filters.
    """
    vf = (f"scale={width}:{height}:force_original_aspect_ratio=decrease,"
          f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2")
    if captions_basename:
        vf += (",drawbox=x=0:y=ih*0.78:w=iw:h=ih*0.22:color=black@0.45:t=fill,"
               f"subtitles={captions_basename}")
    text = _safe_watermark(watermark)
    if text:
        vf += (",drawtext=text='" + text + "':fontsize=h/18:fontcolor=white:borderw=2:"
               "bordercolor=black:x=(w-text_w)/2:y=h*0.08")
    return vf


def _safe_watermark(text: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9 ._-]", "", text or "")
    return " ".join(cleaned.split())[:48]


_drawtext_filter_available: bool | None = None


def _ffmpeg_has_drawtext() -> bool:
    global _drawtext_filter_available
    if _drawtext_filter_available is None:
        try:
            r = subprocess.run(["ffmpeg", "-hide_banner", "-filters"], capture_output=True, text=True, timeout=10)
            _drawtext_filter_available = " drawtext " in (r.stdout + r.stderr)
        except Exception:
            _drawtext_filter_available = False
    return _drawtext_filter_available


def process_clip(source_video: str, srt_path: str, clip: dict, out_path: str) -> str:
    """Cut one letterboxed clip at the configured resolution, optionally with burned-in captions."""
    start, end = clip["start"], clip["end"]
    duration = end - start
    w, h = S().video_width, S().video_height
    log(f"Processing clip '{clip.get('title', '?')}' ({duration:.1f}s)...", "STEP")

    source_video, out_path = os.path.abspath(source_video), os.path.abspath(out_path)
    ffmpeg_cwd = None
    captions_basename = None
    if S().burn_captions:
        if _ffmpeg_has_subtitles():
            ass_path = os.path.abspath(srt_to_ass(srt_path, clip_start=start, clip_end=end))
            # Run ffmpeg from the subtitle's folder and reference it by its (safe)
            # basename, so unusual characters in parent folders never need escaping.
            ffmpeg_cwd = os.path.dirname(ass_path)
            captions_basename = os.path.basename(ass_path)
        else:
            log("ffmpeg lacks the subtitles filter (libass) - producing clip WITHOUT captions", "WARN")
    watermark = S().clippay_watermark_text
    if watermark and not _ffmpeg_has_drawtext():
        raise ClipperError("ffmpeg lacks the drawtext filter, so ClipPay cannot burn the unpaid watermark.")
    vf = build_video_filter(w, h, captions_basename=captions_basename, watermark=watermark)

    tmp_out = out_path + ".part"
    cmd = [
        "ffmpeg", "-y", "-ss", str(start), "-i", source_video, "-t", str(duration),
        "-vf", vf, "-c:v", "libx264", "-preset", "fast", "-crf", "23",
        "-c:a", "aac", "-b:a", "128k", "-movflags", "+faststart", "-f", "mp4", tmp_out,
    ]
    try:
        subprocess.run(cmd, check=True, capture_output=True, text=True, cwd=ffmpeg_cwd)
    except FileNotFoundError as e:
        raise ClipperError("ffmpeg is not installed. See README > Install.") from e
    except subprocess.CalledProcessError as e:
        if os.path.exists(tmp_out):
            os.remove(tmp_out)
        log(f"ffmpeg failed:\n{e.stderr[-800:]}", "ERR")
        raise ClipperError(f"ffmpeg failed for clip '{clip.get('title', '?')}'") from e
    os.replace(tmp_out, out_path)
    log(f"Clip saved -> {out_path}", "OK")
    return out_path


# ─────────────────────────────────────────────────────────────────────────────
# STEP 5 — CAPTIONS / SIDECAR
# ─────────────────────────────────────────────────────────────────────────────

CAPTION_PROMPT = """\
You are a social media copywriter. Based on the short video clip below, produce \
one tight title, ONE description, and exactly 3 relevant hashtags. The SAME description \
will be reused on every platform, so it MUST fit within {desc_max} characters.

Clip context:
  Title (AI picked): {title}
  Hook (opening line): {hook}
  Why it works: {reason}

Return ONLY a JSON object with these exact fields (no markdown, no explanation):
{{
  "title": "catchy title, max 80 chars, no emojis at start",
  "description": "1-2 sentence description, HARD MAX {desc_max} characters, conversational",
  "hashtags": ["#tag1", "#tag2", "#tag3"]
}}

Rules:
- description MUST be <= {desc_max} characters
- Exactly 3 hashtags, each starting with #
- Hashtags must be specific and relevant, not generic like #viral #trending
- Plain ASCII punctuation only
"""


def _truncate(text: str, n: int) -> str:
    return text if len(text) <= n else text[: n - 1].rstrip() + "…"


def _fallback_caption(clip: dict) -> dict:
    return {
        "title": (clip.get("title") or "Watch this")[:80],
        "description": (clip.get("reason") or clip.get("hook") or "Worth a watch.")[: S().description_max_chars],
        "hashtags": list(S().fallback_hashtags[:3]),
    }


def _normalize_caption(obj: dict, clip: dict) -> dict:
    fb = _fallback_caption(clip)
    title = str(obj.get("title", "")).strip() or fb["title"]
    desc = str(obj.get("description", "")).strip() or fb["description"]
    desc = _truncate(desc, S().description_max_chars)
    clean: list[str] = []
    for t in obj.get("hashtags", []) or []:
        if not isinstance(t, str) or not t.strip():
            continue
        t = "#" + re.sub(r"[^\w]", "", t.strip().lstrip("#"))
        if t != "#" and t not in clean:
            clean.append(t)
    for pad in S().fallback_hashtags:
        if len(clean) >= 3:
            break
        if pad not in clean:
            clean.append(pad)
    return {"title": title[:80], "description": desc, "hashtags": clean[:3]}


def _parse_caption_json(raw: str, clip: dict) -> dict:
    try:
        obj = json.loads(_extract_json(raw, prefer="object"))
    except Exception:
        log("  Caption JSON parse failed - using fallback.", "WARN")
        return _fallback_caption(clip)
    if isinstance(obj, list):
        obj = next((x for x in obj if isinstance(x, dict)), None)
    if not isinstance(obj, dict):
        return _fallback_caption(clip)
    return _normalize_caption(obj, clip)


def generate_caption(clip: dict) -> dict:
    resolved = S().normalized()
    if resolved is not S():
        configure(resolved)
    if S().ai_provider == "heuristic":
        return _fallback_caption(clip)
    log(f"  Generating caption for '{clip.get('title', '?')}'...")
    prompt = CAPTION_PROMPT.format(
        title=clip.get("title", ""), hook=clip.get("hook", ""),
        reason=clip.get("reason", ""), desc_max=S().description_max_chars,
    )
    try:
        raw = _call_ai(prompt).strip()
        return _parse_caption_json(raw, clip) if raw else _fallback_caption(clip)
    except Exception as e:
        log(f"  Caption generation failed ({e}) - using fallback.", "WARN")
        return _fallback_caption(clip)


SIDECAR_EXTRA_KEYS = ("agent", "audience_fit", "enrichment")


def build_sidecar(cap: dict, rotation_idx: int, provenance: dict | None = None,
                  extras: dict | None = None) -> dict:
    """Per-platform caption block written next to each clip as JSON."""
    title, desc, tags = cap["title"], cap["description"], cap["hashtags"]
    tag_line = " ".join(tags)
    s = S()
    sidecar = {
        "source": s.source_tag,
        "captions": {
            "youtube": {"title": _truncate(title, 100), "description": f"{desc}\n\n{tag_line}"},
            "tiktok": {"caption": f"{desc} {tag_line}"},
            "instagram": {"caption": f"{desc}\n\n{tag_line}"},
            "threads": {"caption": desc, "topic": s.threads_topics[rotation_idx % len(s.threads_topics)]},
            "x": {"caption": desc},
            "pinterest": {
                "title": _truncate(title, 100), "description": desc,
                "board": s.pinterest_boards[rotation_idx % len(s.pinterest_boards)],
            },
            "reddit": {
                "title": _truncate(title, 300),
                "subreddit": s.reddit_subreddits[rotation_idx % len(s.reddit_subreddits)],
            },
        },
        "platforms": ["all"],
        "do_not_post_before": None,
    }
    if provenance is not None:
        sidecar["provenance"] = dict(provenance)
    for key in SIDECAR_EXTRA_KEYS:
        if extras and extras.get(key):
            sidecar[key] = extras[key]
    return sidecar


# ─────────────────────────────────────────────────────────────────────────────
# STEP 6 — WRITE OUTPUT
# ─────────────────────────────────────────────────────────────────────────────

def _unique_basename(out_dir: str, base: str) -> str:
    candidate, n = base, 2
    while any(os.path.exists(os.path.join(out_dir, candidate + ext)) for ext in (".mp4", ".json")):
        candidate = f"{base}_{n}"
        n += 1
    return candidate


def write_output(video_path: str, cap: dict, clip: dict, date_str: str, *,
                 provenance: dict | None = None, out_dir: str | None = None) -> tuple[str, str, dict]:
    """Atomically move a rendered clip into the output dir and write its sidecar JSON."""
    out_dir = out_dir or S().output_dir
    os.makedirs(out_dir, exist_ok=True)
    slug = slugify(cap.get("title") or clip.get("title") or "clip")
    base = _unique_basename(out_dir, f"{S().source_tag}_{date_str}_{slug}")
    final_mp4 = os.path.join(out_dir, base + ".mp4")
    final_json = os.path.join(out_dir, base + ".json")
    try:
        os.replace(video_path, final_mp4)
    except OSError:
        part = final_mp4 + ".part"
        shutil.copy2(video_path, part)
        os.replace(part, final_mp4)
        try:
            os.remove(video_path)
        except OSError:
            pass
    sidecar = build_sidecar(cap, next_rotation_idx(), provenance=provenance, extras=clip)
    tmp_json = final_json + ".tmp"
    with open(tmp_json, "w", encoding="utf-8") as f:
        json.dump(sidecar, f, ensure_ascii=False, indent=2)
    os.replace(tmp_json, final_json)
    log(f"  Output -> {os.path.basename(final_mp4)} (+ .json)", "OK")
    return final_mp4, final_json, sidecar


# ─────────────────────────────────────────────────────────────────────────────
# PENDING-DIR (two-stage / human-in-the-loop) HELPERS
# ─────────────────────────────────────────────────────────────────────────────

def _stamped_pending_dir(slug: str) -> str:
    return os.path.join(S().pending_dir, f"{slug}_{datetime.now().strftime('%Y%m%d-%H%M%S')}")


def _write_pending(pending_dir: str, url: str, title: str, video_path: str, srt_path: str,
                   seg_dicts: list[dict], date_str: str, source_duration_seconds: float | None = None,
                   source_video_id: str | None = None) -> None:
    os.makedirs(pending_dir, exist_ok=True)
    for name, data in (("transcript.json", {"segments": seg_dicts}),):
        p = os.path.join(pending_dir, name)
        with open(p + ".tmp", "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)
        os.replace(p + ".tmp", p)
    meta = {
        "url": url, "title": title, "slug": slugify(title),
        "video_path": os.path.relpath(video_path, pending_dir),
        "srt_path": os.path.relpath(srt_path, pending_dir),
        "date_str": date_str, "segment_count": len(seg_dicts),
        "created_at": datetime.now().isoformat(timespec="seconds"),
    }
    extracted = None if url.startswith("file:") else extract_youtube_video_id(url)
    if source_video_id is not None and source_video_id != extracted:
        raise ValueError(f"source video ID mismatch: URL has {extracted!r}, supplied {source_video_id!r}")
    if extracted is not None:
        meta["source_video_id"] = extracted
    if source_duration_seconds is not None:
        duration = float(source_duration_seconds)
        if not math.isfinite(duration) or duration <= 0:
            raise ValueError("source_duration_seconds must be finite and positive")
        tmin, tmax = clip_target_for_duration(duration)
        meta.update({"source_duration_seconds": duration, "clip_policy_version": CLIP_POLICY_VERSION,
                     "clip_target_min": tmin, "clip_target_max": tmax})
    p = os.path.join(pending_dir, "meta.json")
    with open(p + ".tmp", "w", encoding="utf-8") as f:
        json.dump(meta, f, ensure_ascii=False, indent=2)
    os.replace(p + ".tmp", p)


def _read_pending_meta(pending_dir: str) -> dict:
    meta_path = os.path.join(pending_dir, "meta.json")
    if not os.path.isfile(meta_path):
        raise ClipperError(f"meta.json not found in {pending_dir}. Was it produced by --stop-after-transcribe?")
    with open(meta_path, "r", encoding="utf-8") as f:
        meta = json.load(f)
    for key in ("video_path", "srt_path"):
        if key in meta and not os.path.isabs(meta[key]):
            meta[key] = os.path.join(pending_dir, meta[key])
    return meta


# ─────────────────────────────────────────────────────────────────────────────
# PIPELINES
# ─────────────────────────────────────────────────────────────────────────────

class _Redirect(Exception):
    def __init__(self, location: str) -> None:
        self.location = location


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Surface redirects so each hop can be checked before it is followed."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ARG002
        raise _Redirect(newurl)


_DIRECT_OPENER = urllib.request.build_opener(_NoRedirect)


def _open_direct(req: urllib.request.Request, timeout: float):
    return _DIRECT_OPENER.open(req, timeout=timeout)


def _has_video_stream(path: str) -> bool:
    try:
        result = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "v", "-show_entries", "stream=codec_type",
             "-of", "csv=p=0", path],
            capture_output=True, text=True, timeout=20,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return "video" in (result.stdout or "")


def _ensure_video(path: str) -> str:
    """Turn a direct audio download into a simple mp4 so the rest of the pipeline can cut it."""
    if _has_video_stream(path):
        return path
    dest = str(Path(path).with_suffix(".mp4"))
    if os.path.abspath(dest) == os.path.abspath(path):
        dest = path + ".video.mp4"
    cmd = [
        "ffmpeg", "-y", "-i", path,
        "-f", "lavfi", "-i", "color=c=0x12141c:s=1280x720:r=30",
        "-shortest", "-map", "1:v:0", "-map", "0:a:0",
        "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac",
        dest,
    ]
    try:
        run(cmd)
    except FileNotFoundError as exc:
        raise ClipperError("ffmpeg is not installed, so an audio file can't be turned into a clip.") from exc
    except subprocess.CalledProcessError as exc:
        raise ClipperError("That audio file could not be prepared for clipping.") from exc
    return dest


def _direct_max_bytes() -> int:
    raw = os.environ.get("CLIPPER_DIRECT_MAX_MB", "200").strip()
    try:
        mb = int(raw)
    except ValueError:
        mb = 200
    if mb < 1:
        mb = 200
    return mb * 1024 * 1024


def download_direct_media(url: str, dest_dir: str, *, max_bytes: int | None = None) -> str:
    """Download one public media file. Redirects are checked hop by hop and not followed blindly."""
    cap = _direct_max_bytes() if max_bytes is None else max_bytes
    current = url
    seen: set[str] = set()
    os.makedirs(dest_dir, exist_ok=True)
    for _hop in range(4):
        if current in seen:
            raise ClipperError("That link redirected in a loop.")
        seen.add(current)
        if classify_remote_url(current) != "media":
            raise ClipperError("The link redirected somewhere that is not a media file.")
        req = urllib.request.Request(current, headers={"User-Agent": "open-source-clipper"})
        try:
            resp = _open_direct(req, 60)
        except _Redirect as hop:
            current = urljoin(current, hop.location)
            continue
        except urllib.error.HTTPError as exc:
            raise ClipperError("Download failed. Check the link and try again.") from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise ClipperError("Download failed. Check the link and try again.") from exc
        suffix = Path(urlparse(current).path).suffix.lower() or ".mp4"
        dest = os.path.join(dest_dir, f"source{suffix}")
        total = 0
        try:
            with resp, open(dest, "wb") as out:
                announced = resp.headers.get("Content-Length") if resp.headers else None
                if announced and announced.isdigit() and int(announced) > cap:
                    raise ClipperError("That file is too large to clip here.")
                while True:
                    chunk = resp.read(256 * 1024)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > cap:
                        raise ClipperError("That file is too large to clip here.")
                    out.write(chunk)
        except ClipperError:
            if os.path.exists(dest):
                os.remove(dest)
            raise
        return _ensure_video(dest)
    raise ClipperError("That link redirected too many times.")


def _acquire_source(source: str, dest_dir: str, title: str | None = None) -> tuple[str, str, str | None, str]:
    """Return (video_path, source_url, source_video_id, title) for a URL or local file."""
    if is_local_video(source):
        video_path = import_local_video(source, dest_dir)
        name = Path(source).name
        return video_path, f"file:{name}", None, title or Path(source).stem
    if S().public_demo:
        raise ClipperError("The public demo only accepts uploaded files you own; URL downloads are disabled.")
    kind = classify_remote_url(source)
    if kind == "youtube":
        video_id = extract_youtube_video_id(source)
        log("Fetching video title...")
        resolved_title = title or get_video_title(source)
        log(f"Title: {resolved_title}", "OK")
        return download_video(source, dest_dir), source, video_id, resolved_title
    stem = Path(urlparse(source).path).stem or "audio"
    return download_direct_media(source, dest_dir), source, None, title or stem


def run_full_pipeline(source: str, *, title: str | None = None, out_dir: str | None = None) -> list[dict]:
    """End-to-end: acquire -> transcribe -> AI select -> render -> sidecars.

    ``source`` may be a YouTube URL or a path to a local video file.
    Returns a list of ``{"video": path, "sidecar": path, "title": ..., ...}``.
    """
    configure(S())
    log("=" * 60)
    log("  Open Source Clipper - full pipeline")
    log("=" * 60)
    log(f"Source:       {source if not is_local_video(source) else Path(source).name}")
    log(f"AI provider:  {S().ai_provider} ({llm.model_label()}) | picker: {S().picker} | "
        f"Whisper: {S().whisper_model}")
    if S().audience_fit:
        log(f"Audience fit: Qloo ({S().audience_location or 'any location'})")
    log(f"Clip length:  {S().min_clip_seconds:g}-{S().max_clip_seconds:g}s")
    log(f"Output:       {out_dir or S().output_dir}")

    date_str = datetime.now().strftime("%Y-%m-%d")
    os.makedirs(S().work_dir, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="clipper_", dir=S().work_dir) as tmp_dir:
        progress("download", 0.0)
        video_path, source_url, video_id, video_title = _acquire_source(source, tmp_dir, title)
        progress("download", 1.0)
        source_duration = probe_media_duration(video_path)
        enforce_demo_duration(source_duration)
        progress("transcribe", 0.0)
        transcript, srt_path, _ = transcribe_video(video_path, tmp_dir)
        progress("transcribe", 1.0)
        progress("select", 0.0)
        clips = select_clips_with_ai(transcript, source_duration)
        progress("select", 1.0)
        if not clips:
            raise ClipperError("The AI found no clips that meet the quality bar for this video.")
        return _process_clips(
            clips=clips, video_path=video_path, srt_path=srt_path, video_title=video_title,
            date_str=date_str, scratch_dir=tmp_dir, source_url=source_url,
            source_video_id=video_id, source_duration_seconds=source_duration, out_dir=out_dir,
        )


def run_stop_after_transcribe(source: str) -> str:
    """Stage 1: acquire + transcribe into a pending dir for human/agent review."""
    log("=" * 60)
    log("  Stage 1: source -> pending dir (stop after transcribe)")
    log("=" * 60)
    os.makedirs(S().pending_dir, exist_ok=True)
    date_str = datetime.now().strftime("%Y-%m-%d")
    staging = tempfile.mkdtemp(prefix="stage_", dir=S().pending_dir)
    video_path, source_url, video_id, video_title = _acquire_source(source, staging)
    pending = _stamped_pending_dir(slugify(video_title))
    os.replace(staging, pending)
    video_path = os.path.join(pending, os.path.basename(video_path))
    source_duration = probe_media_duration(video_path)
    tmin, tmax = clip_target_for_duration(source_duration)
    log(f"Source duration: {source_duration:.1f}s - clip target {tmin}-{tmax}", "OK")
    transcript, srt_path, segs = transcribe_video(video_path, pending)
    _write_pending(pending, source_url, video_title, video_path, srt_path, segs, date_str,
                   source_duration_seconds=source_duration, source_video_id=video_id)
    with open(os.path.join(pending, "transcript.txt"), "w", encoding="utf-8") as f:
        f.write(transcript)
    log("Stage 1 complete.", "OK")
    log(f"Pending dir: {pending}")
    log("Next: write clips.json into the pending dir, then run:")
    log(f"  python -m clipper --from-clips-json \"{os.path.join(pending, 'clips.json')}\"")
    return pending


def run_from_clips_json(clips_json_path: str, *, out_dir: str | None = None) -> list[dict]:
    """Stage 2: render a reviewed clips.json from a pending dir."""
    clips_json_path = os.path.abspath(os.path.expanduser(clips_json_path))
    if not os.path.isfile(clips_json_path):
        raise ClipperError(f"clips.json not found: {clips_json_path}")
    pending = os.path.dirname(clips_json_path)
    meta = _read_pending_meta(pending)
    source_url, video_title = meta["url"], meta["title"]
    video_path, srt_path = meta["video_path"], meta["srt_path"]
    date_str = meta.get("date_str") or datetime.now().strftime("%Y-%m-%d")

    if source_url.startswith("file:"):
        video_id = None
    else:
        video_id = extract_youtube_video_id(source_url)
        if video_id is None:
            raise ClipperError("Pending metadata has an unsupported source URL.")
        if meta.get("source_video_id") not in (None, video_id):
            raise ClipperError("Pending metadata source ID mismatch.")
    for p, label in ((video_path, "Source video"), (srt_path, "Transcript SRT")):
        if not os.path.isfile(p):
            raise ClipperError(f"{label} missing: {p}")
    source_duration = source_duration_from_meta(meta, video_path)

    with open(clips_json_path, "r", encoding="utf-8") as f:
        doc = json.load(f)
    if isinstance(doc, dict) and doc.get("source_video_id") not in (None, video_id):
        raise ClipperError("clips.json source ID mismatch.")
    raw_clips = doc.get("clips") if isinstance(doc, dict) else doc
    if not isinstance(raw_clips, list) or not raw_clips:
        raise ClipperError("clips.json has no usable 'clips' array.")
    try:
        clips, warnings = validate_clip_plan(raw_clips, source_duration)
    except ClipPlanValidationError as e:
        raise ClipperError(f"clips.json failed validation before rendering:\n{e}") from e
    for w in warnings:
        log(w, "WARN")

    scratch = os.path.join(pending, "scratch")
    os.makedirs(scratch, exist_ok=True)
    results = _process_clips(
        clips=clips, video_path=video_path, srt_path=srt_path, video_title=video_title,
        date_str=date_str, scratch_dir=scratch, source_url=source_url, source_video_id=video_id,
        source_duration_seconds=source_duration, out_dir=out_dir,
    )
    if len(results) == len(clips):
        shutil.rmtree(pending, ignore_errors=True)
        log(f"Pending dir cleaned up: {pending}", "OK")
    else:
        log(f"Kept pending dir ({len(clips) - len(results)} clip(s) failed): {pending}", "WARN")
    return results


def _process_clips(clips: list[dict], video_path: str, srt_path: str, video_title: str, date_str: str,
                   scratch_dir: str, source_url: str | None = None, source_video_id: str | None = None,
                   source_duration_seconds: float | None = None, out_dir: str | None = None) -> list[dict]:
    results: list[dict] = []
    total = len(clips)
    progress("render", 0.0)
    for i, clip in enumerate(clips, start=1):
        try:
            provenance = None
            if source_url is not None and source_duration_seconds is not None:
                try:
                    provenance = build_clip_provenance(
                        source_url=source_url, source_video_id=source_video_id, source_title=video_title,
                        source_duration_seconds=source_duration_seconds, clip=clip,
                    )
                except ValueError as e:
                    raise ClipperError(f"invalid provenance: {e}") from e
            scratch_mp4 = os.path.join(
                scratch_dir,
                f"clip_{i:02d}_{sanitize_filename(video_title)[:20]}_{sanitize_filename(clip.get('title', f'clip_{i}'))}.mp4",
            )
            process_clip(video_path, srt_path, clip, scratch_mp4)
            cap_in = clip.get("caption")
            if isinstance(cap_in, dict) and cap_in.get("title") and cap_in.get("description"):
                cap = _normalize_caption(cap_in, clip)
            else:
                cap = generate_caption(clip)
            mp4, js, sidecar = write_output(scratch_mp4, cap, clip, date_str,
                                            provenance=provenance, out_dir=out_dir)
            results.append({
                "video": mp4, "sidecar": js, "title": cap["title"],
                "description": cap["description"], "hashtags": cap["hashtags"],
                "start": clip["start"], "end": clip["end"],
                **{k: clip[k] for k in SIDECAR_EXTRA_KEYS if clip.get(k)},
            })
        except (ClipperError, RuntimeError) as e:
            log(f"Skipping clip {i} due to error: {e}", "WARN")
        progress("render", i / total)
    log(f"Pipeline complete! {len(results)} clip(s) written.", "OK")
    for i, r in enumerate(results, 1):
        log(f"  {i}. {os.path.basename(r['video'])} - {r['title']}")
    return results

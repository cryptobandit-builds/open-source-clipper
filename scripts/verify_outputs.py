#!/usr/bin/env python3
"""Verify rendered Clipper outputs: every clip has a matching sidecar, a sane
duration, a video + audio stream, and the expected resolution.

Usage:
    python scripts/verify_outputs.py [OUTPUT_DIR] [--width 1920 --height 1080]
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from clipper import config  # noqa: E402


def ffprobe(path: Path) -> dict:
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries",
         "format=duration:stream=codec_type,width,height", "-of", "json", str(path)],
        capture_output=True, text=True, check=True,
    ).stdout
    return json.loads(out)


def main() -> int:
    s = config.settings
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("output_dir", nargs="?", default=s.output_dir, type=Path)
    p.add_argument("--width", type=int, default=s.video_width)
    p.add_argument("--height", type=int, default=s.video_height)
    p.add_argument("--min-seconds", type=float, default=s.min_clip_seconds)
    p.add_argument("--max-seconds", type=float, default=s.max_clip_seconds)
    args = p.parse_args()

    videos = sorted(args.output_dir.rglob("*.mp4"))
    if not videos:
        print(f"No clips found in {args.output_dir}")
        return 1
    failures = 0
    for video in videos:
        problems: list[str] = []
        sidecar = video.with_suffix(".json")
        if not sidecar.is_file():
            problems.append("missing sidecar JSON")
        else:
            try:
                doc = json.loads(sidecar.read_text(encoding="utf-8"))
                if "captions" not in doc:
                    problems.append("sidecar has no 'captions' block")
            except json.JSONDecodeError:
                problems.append("sidecar is not valid JSON")
        try:
            info = ffprobe(video)
            duration = float(info["format"]["duration"])
            types = {st.get("codec_type") for st in info.get("streams", [])}
            vstream = next((st for st in info["streams"] if st.get("codec_type") == "video"), {})
            if not (args.min_seconds - 1 <= duration <= args.max_seconds + 1):
                problems.append(f"duration {duration:.1f}s outside {args.min_seconds:g}-{args.max_seconds:g}s")
            if {"video", "audio"} - types:
                problems.append(f"missing streams: {sorted({'video', 'audio'} - types)}")
            if (vstream.get("width"), vstream.get("height")) != (args.width, args.height):
                problems.append(f"resolution {vstream.get('width')}x{vstream.get('height')}")
        except (subprocess.CalledProcessError, KeyError, ValueError) as e:
            problems.append(f"ffprobe failed: {e}")
        status = "OK  " if not problems else "FAIL"
        failures += bool(problems)
        print(f"{status} {video.name}" + (f"  -> {'; '.join(problems)}" if problems else ""))
    print(f"\n{len(videos) - failures}/{len(videos)} clips passed.")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())

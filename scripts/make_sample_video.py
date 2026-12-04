#!/usr/bin/env python3
"""Generate the self-made, copyright-free sample video used by the golden-clip test.

Everything is synthetic: the narration is an original script spoken by the
open-source espeak-ng TTS engine, and the picture is a flat background with the
script burned in as on-screen text by ffmpeg. No third-party footage or music.

Outputs (default: tests/fixtures/):
    sample_talk.mp4   ~80 s, 640x360, 15 fps, mono AAC
    sample_talk.srt   exact per-sentence timings (used by CLIPPER_TRANSCRIBER=sidecar)

Usage:
    python scripts/make_sample_video.py [--out-dir tests/fixtures]

Requires: espeak-ng, ffmpeg (with libass). Re-running with a different
espeak-ng/ffmpeg version can change timings slightly; if you regenerate the
fixture, regenerate the golden plan too (scripts/golden_check.py --update).
"""
from __future__ import annotations

import argparse
import shutil
import subprocess
import sys
import tempfile
import wave
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from clipper.pipeline import seconds_to_srt  # noqa: E402

# Original narration written for this project (MIT, same as the repo).
SCRIPT = [
    "Why do most long videos never get watched to the end?",
    "Because the best moments are buried somewhere in the middle.",
    "Open Source Clipper finds those moments for you.",
    "First, it transcribes the speech on your own computer.",
    "Then it reads the transcript and picks the strongest standalone ideas.",
    "Every clip must be between thirty and sixty seconds in a real project.",
    "Here's the secret: a good clip starts with a hook.",
    "A question, a bold claim, or a surprising number.",
    "It also needs a clean ending, not a sentence cut in half.",
    "Finally, ffmpeg cuts the video and burns in readable captions.",
    "What happens if the AI makes a bad choice?",
    "A policy gate rejects overlapping or out of range clips before anything renders.",
    "That means no wasted render time and no broken uploads.",
    "How do we know a change did not break the picker?",
    "We run this exact video through the pipeline in continuous integration.",
    "The result is compared with a golden clip plan, every single time.",
    "Stop guessing whether your clips are good.",
    "Test them like code. Thanks for watching.",
]
GAP_S = 0.45          # silence between sentences
RATE = 22050
VOICE, SPEED, PITCH = "en-us", "150", "45"
W, H, FPS = 640, 360, 15


def wav_seconds(path: Path) -> float:
    with wave.open(str(path)) as w:
        return w.getnframes() / float(w.getframerate())


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out-dir", type=Path, default=ROOT / "tests" / "fixtures")
    args = ap.parse_args()
    for tool in ("espeak-ng", "ffmpeg"):
        if not shutil.which(tool):
            print(f"{tool} is required", file=sys.stderr)
            return 1
    args.out_dir.mkdir(parents=True, exist_ok=True)
    out_mp4, out_srt = args.out_dir / "sample_talk.mp4", args.out_dir / "sample_talk.srt"

    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        concat_lines, srt_blocks, t = [], [], 0.5
        lead = tmp / "lead.wav"
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", f"anullsrc=r={RATE}:cl=mono",
                        "-t", "0.5", str(lead)], check=True)
        gap = tmp / "gap.wav"
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", f"anullsrc=r={RATE}:cl=mono",
                        "-t", str(GAP_S), str(gap)], check=True)
        concat_lines.append(f"file '{lead}'")
        for i, sentence in enumerate(SCRIPT, 1):
            raw = tmp / f"s{i:02d}_raw.wav"
            wav = tmp / f"s{i:02d}.wav"
            subprocess.run(["espeak-ng", "-v", VOICE, "-s", SPEED, "-p", PITCH, "-w", str(raw), sentence], check=True)
            subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", str(raw), "-ar", str(RATE), "-ac", "1", str(wav)],
                           check=True)
            dur = wav_seconds(wav)
            srt_blocks.append(f"{i}\n{seconds_to_srt(t)} --> {seconds_to_srt(t + dur)}\n{sentence}\n")
            t += dur + GAP_S
            concat_lines += [f"file '{wav}'", f"file '{gap}'"]
        (tmp / "list.txt").write_text("\n".join(concat_lines) + "\n")
        audio = tmp / "narration.wav"
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "concat", "-safe", "0", "-i", str(tmp / "list.txt"),
                        "-c", "copy", str(audio)], check=True)
        out_srt.write_text("\n".join(srt_blocks), encoding="utf-8")
        total = wav_seconds(audio)
        shutil.copy(out_srt, tmp / "onscreen.srt")
        vf = ("drawbox=x=0:y=0:w=iw:h=ih*0.18:color=0x0ea5e9@0.9:t=fill,"
              "subtitles=onscreen.srt:force_style='Fontsize=24,Alignment=10,Outline=1,MarginL=30,MarginR=30'")
        subprocess.run([
            "ffmpeg", "-v", "error", "-y",
            "-f", "lavfi", "-i", f"color=c=0x1e293b:s={W}x{H}:r={FPS}:d={total:.3f}",
            "-i", str(audio), "-vf", vf, "-c:v", "libx264", "-preset", "veryslow", "-crf", "34",
            "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "48k", "-ac", "1", "-shortest",
            "-movflags", "+faststart", "-map_metadata", "-1", "-fflags", "+bitexact",
            str(out_mp4.resolve()),
        ], check=True, cwd=tmp)
    print(f"Wrote {out_mp4} ({out_mp4.stat().st_size / 1024:.0f} KB, {total:.1f}s) and {out_srt}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

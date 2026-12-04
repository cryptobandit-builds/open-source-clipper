#!/usr/bin/env python3
"""Golden-clip regression check.

Runs the full pipeline on the synthetic sample video with deterministic
settings (sidecar transcript + heuristic picker, no network, no GPU), compares
the resulting clip plan with the committed golden plan, then validates the
rendered files with scripts/verify_outputs.py.

Usage:
    python scripts/golden_check.py                 # check (exit 1 on drift)
    python scripts/golden_check.py --update        # rewrite the golden plan
    python scripts/golden_check.py --out-dir build/golden --report build/golden/report.json

The JSON report (and a Markdown summary next to it) is what the CI job keeps
as an artifact and what the Clip-QA Duo agent reads when reviewing an MR.
"""
from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from clipper import config, pipeline  # noqa: E402

SAMPLE = ROOT / "tests" / "fixtures" / "sample_talk.mp4"
GOLDEN = ROOT / "tests" / "golden" / "sample_talk.plan.json"
PROFILE = {  # deterministic golden profile; keep in sync with the golden file
    "ai_provider": "heuristic",
    "transcriber": "sidecar",
    "min_clip_seconds": 10.0,
    "max_clip_seconds": 20.0,
    "max_clips": 0,
    "video_width": 640,
    "video_height": 360,
    "burn_captions": True,
    "public_demo": False,
}


def run_pipeline(out_dir: Path, work_dir: Path) -> list[dict]:
    settings = config.Settings(output_dir=str(out_dir), work_dir=str(work_dir)).update(**PROFILE)
    pipeline.configure(settings)
    return pipeline.run_full_pipeline(str(SAMPLE), out_dir=str(out_dir))


def plan_of(results: list[dict]) -> list[dict]:
    return [{"title": r["title"], "start": round(float(r["start"]), 3), "end": round(float(r["end"]), 3)}
            for r in results]


def compare(actual: list[dict], golden: dict) -> list[str]:
    tol = float(golden.get("tolerance_seconds", 0.05))
    expected = golden["clips"]
    problems = []
    if len(actual) != len(expected):
        problems.append(f"clip count {len(actual)} != golden {len(expected)}")
    for i, (a, e) in enumerate(zip(actual, expected), 1):
        for key in ("start", "end"):
            if abs(a[key] - e[key]) > tol:
                problems.append(f"clip {i} {key} {a[key]:.3f}s != golden {e[key]:.3f}s (tol {tol:g}s)")
        if a["title"] != e["title"]:
            problems.append(f"clip {i} title {a['title']!r} != golden {e['title']!r}")
    return problems


def verify(out_dir: Path) -> tuple[int, str]:
    cmd = [sys.executable, str(ROOT / "scripts" / "verify_outputs.py"), str(out_dir),
           "--width", str(PROFILE["video_width"]), "--height", str(PROFILE["video_height"]),
           "--min-seconds", str(PROFILE["min_clip_seconds"]), "--max-seconds", str(PROFILE["max_clip_seconds"])]
    proc = subprocess.run(cmd, capture_output=True, text=True)
    return proc.returncode, proc.stdout + proc.stderr


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out-dir", type=Path, default=ROOT / "build" / "golden" / "clips")
    ap.add_argument("--report", type=Path, default=ROOT / "build" / "golden" / "report.json")
    ap.add_argument("--update", action="store_true", help="rewrite the golden plan from this run")
    args = ap.parse_args(argv)

    if not SAMPLE.is_file():
        print(f"Sample video missing: {SAMPLE}. Run scripts/make_sample_video.py", file=sys.stderr)
        return 2
    shutil.rmtree(args.out_dir, ignore_errors=True)
    work_dir = args.out_dir.parent / "work"
    shutil.rmtree(work_dir, ignore_errors=True)
    original = config.settings
    try:
        results = run_pipeline(args.out_dir, work_dir)
    finally:
        config.settings = original
    actual = plan_of(results)

    if args.update:
        GOLDEN.parent.mkdir(parents=True, exist_ok=True)
        GOLDEN.write_text(json.dumps({
            "source": "tests/fixtures/sample_talk.mp4",
            "profile": PROFILE,
            "clip_policy_version": pipeline.CLIP_POLICY_VERSION,
            "tolerance_seconds": 0.05,
            "clips": actual,
        }, indent=2) + "\n", encoding="utf-8")
        print(f"Golden plan updated: {GOLDEN.relative_to(ROOT)} ({len(actual)} clips)")

    golden = json.loads(GOLDEN.read_text(encoding="utf-8"))
    problems = compare(actual, golden)
    if golden.get("clip_policy_version") != pipeline.CLIP_POLICY_VERSION:
        problems.append(f"CLIP_POLICY_VERSION changed: {golden.get('clip_policy_version')} -> "
                        f"{pipeline.CLIP_POLICY_VERSION} (update the golden plan deliberately)")
    verify_rc, verify_out = verify(args.out_dir)
    if verify_rc != 0:
        problems.append("verify_outputs.py failed")

    report = {"passed": not problems, "problems": problems, "actual": actual, "golden": golden["clips"],
              "verify_outputs": verify_out.strip().splitlines()}
    args.report.parent.mkdir(parents=True, exist_ok=True)
    args.report.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    md = ["## Golden clip check: " + ("PASS" if report["passed"] else "FAIL"), "",
          "| # | golden | actual |", "|---|---|---|"]
    for i in range(max(len(actual), len(golden["clips"]))):
        g = golden["clips"][i] if i < len(golden["clips"]) else None
        a = actual[i] if i < len(actual) else None
        fmt = (lambda c: f"{c['start']:.2f}-{c['end']:.2f}s {c['title']}" if c else "—")
        md.append(f"| {i + 1} | {fmt(g)} | {fmt(a)} |")
    md += ["", *(f"- {p}" for p in problems), "", "```", verify_out.strip(), "```"]
    args.report.with_suffix(".md").write_text("\n".join(md) + "\n", encoding="utf-8")

    print("\n".join(md))
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())

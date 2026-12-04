"""Golden-clip regression: synthetic sample -> deterministic pipeline -> golden plan + verify_outputs."""
import importlib.util
import json
import shutil
import sys
from pathlib import Path

import pytest

from clipper import config, pipeline

ROOT = Path(__file__).resolve().parent.parent
needs_ffmpeg = pytest.mark.skipif(not (shutil.which("ffmpeg") and shutil.which("ffprobe")),
                                  reason="ffmpeg/ffprobe not installed")


def _golden_module():
    spec = importlib.util.spec_from_file_location("golden_check", ROOT / "scripts" / "golden_check.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_fixture_and_golden_exist():
    assert (ROOT / "tests/fixtures/sample_talk.mp4").is_file()
    assert (ROOT / "tests/fixtures/sample_talk.srt").is_file()
    golden = json.loads((ROOT / "tests/golden/sample_talk.plan.json").read_text())
    assert golden["clips"] and golden["profile"]["ai_provider"] == "heuristic"


def test_heuristic_plan_matches_golden_without_rendering():
    """Fast path: transcript -> heuristic picker -> policy gate == golden (no ffmpeg)."""
    gc = _golden_module()
    golden = json.loads(gc.GOLDEN.read_text())
    pipeline.configure(config.settings.update(**gc.PROFILE))
    segs = pipeline.parse_srt((ROOT / "tests/fixtures/sample_talk.srt").read_text())
    transcript = "\n".join(f"[{s['start']:.1f}s - {s['end']:.1f}s] {s['text']}" for s in segs)
    duration = segs[-1]["end"] + 0.4
    clips = pipeline.select_clips_with_ai(transcript, duration)
    actual = [{"title": c["title"], "start": c["start"], "end": c["end"]} for c in clips]
    assert gc.compare(actual, golden) == []


@needs_ffmpeg
def test_full_golden_pipeline(tmp_path):
    gc = _golden_module()
    report = tmp_path / "report.json"
    rc = gc.main(["--out-dir", str(tmp_path / "clips"), "--report", str(report)])
    data = json.loads(report.read_text())
    assert rc == 0, data["problems"]
    assert data["passed"] and len(list((tmp_path / "clips").glob("*.mp4"))) == len(data["golden"])
    sidecar = json.loads(next((tmp_path / "clips").glob("*.json")).read_text())
    assert sidecar["provenance"]["source_type"] == "file"


def test_whisper_tiny_transcribes_sample(tmp_path, request):
    """Opt-in smoke test: the real speech model hears the synthetic narration."""
    if not request.config.getoption("--run-whisper"):
        pytest.skip("needs --run-whisper (downloads the tiny model)")
    pytest.importorskip("faster_whisper")
    pipeline.configure(config.settings.update(whisper_model="tiny", transcriber="whisper"))
    text, _, segs = pipeline.transcribe_video(str(ROOT / "tests/fixtures/sample_talk.mp4"), str(tmp_path))
    lowered = text.lower()
    assert segs and "clip" in lowered and ("golden" in lowered or "pipeline" in lowered), text[:500]


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-v"]))

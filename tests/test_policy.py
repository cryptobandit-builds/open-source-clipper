import json
import math
from unittest.mock import patch

import pytest

from clipper import config, pipeline
from clipper.pipeline import ClipPlanValidationError, validate_clip_plan


def clip(start, end, title="clip"):
    return {"title": title, "start": start, "end": end}


class TestYouTubeIds:
    @pytest.mark.parametrize("url", [
        "https://www.youtube.com/watch?v=abcdefghijk",
        "https://youtu.be/abcdefghijk?si=share-token",
        "youtube.com/shorts/abcdefghijk",
        "https://m.youtube.com/embed/abcdefghijk",
    ])
    def test_supported_forms(self, url):
        assert pipeline.extract_youtube_video_id(url) == "abcdefghijk"

    @pytest.mark.parametrize("url", [
        "", "https://example.com/watch?v=abcdefghijk", "https://youtube.com/channel/xyz",
        "https://youtu.be/short", None,
    ])
    def test_rejected_forms(self, url):
        assert pipeline.extract_youtube_video_id(url) is None


class TestTargets:
    @pytest.mark.parametrize("minutes,expected", [
        (5, (2, 4)), (20, (4, 6)), (40, (6, 8)), (50, (8, 10)),
        (80, (10, 14)), (120, (12, 18)), (150, (15, 25)),
    ])
    def test_tiers(self, minutes, expected):
        assert pipeline.clip_target_for_duration(minutes * 60) == expected

    @pytest.mark.parametrize("bad", [0, -1, math.inf, math.nan, "x"])
    def test_invalid(self, bad):
        with pytest.raises(ValueError):
            pipeline.clip_target_for_duration(bad)

    def test_max_clips_override(self):
        pipeline.configure(config.settings.update(max_clips=3))
        assert pipeline.clip_target_for_duration(50 * 60) == (3, 3)


class TestPlanValidation:
    def test_exact_bounds_valid(self):
        clips, warnings = validate_clip_plan([clip(0, 30), clip(40, 100)], 600)
        assert len(clips) == 2 and warnings == []

    def test_outside_bounds_rejected(self):
        with pytest.raises(ClipPlanValidationError):
            validate_clip_plan([clip(0, 29.9)], 600)
        with pytest.raises(ClipPlanValidationError):
            validate_clip_plan([clip(0, 60.1)], 600)

    def test_sorted_without_mutation(self):
        raw = [clip(100, 140, "b"), clip(0, 40, "a")]
        clips, _ = validate_clip_plan(raw, 600)
        assert [c["title"] for c in clips] == ["a", "b"]
        assert raw[0]["title"] == "b"

    def test_touching_ok_overlap_rejected(self):
        validate_clip_plan([clip(0, 40), clip(40, 80)], 600)
        with pytest.raises(ClipPlanValidationError, match="overlap"):
            validate_clip_plan([clip(0, 40), clip(39, 80)], 600)

    def test_tier_max_is_binding(self):
        plan = [clip(i * 50, i * 50 + 40) for i in range(5)]
        with pytest.raises(ClipPlanValidationError, match="binding maximum"):
            validate_clip_plan(plan, 600)

    def test_below_min_is_warning(self):
        _, warnings = validate_clip_plan([clip(0, 40)], 600)
        assert warnings and "quality" in warnings[0]

    def test_exceeds_source(self):
        with pytest.raises(ClipPlanValidationError, match="exceeds"):
            validate_clip_plan([clip(580, 620)], 600)

    def test_custom_lengths(self):
        pipeline.configure(config.settings.update(min_clip_seconds=10, max_clip_seconds=20))
        validate_clip_plan([clip(0, 15)], 600)
        with pytest.raises(ClipPlanValidationError):
            validate_clip_plan([clip(0, 40)], 600)


class TestProvenanceAndSidecar:
    def test_youtube_provenance(self):
        p = pipeline.build_clip_provenance(
            source_url="https://youtu.be/abcdefghijk", source_video_id="abcdefghijk",
            source_title="T", source_duration_seconds=600, clip=clip(10, 50))
        assert p["source_type"] == "youtube" and p["clip_duration_seconds"] == 40

    def test_file_provenance(self):
        p = pipeline.build_clip_provenance(
            source_url="file:talk.mp4", source_video_id=None, source_title="talk",
            source_duration_seconds=600, clip=clip(10, 50))
        assert p["source_type"] == "file" and p["source_video_id"] is None

    def test_id_mismatch(self):
        with pytest.raises(ValueError, match="mismatch"):
            pipeline.build_clip_provenance(
                source_url="https://youtu.be/abcdefghijk", source_video_id="zzzzzzzzzzz",
                source_title="T", source_duration_seconds=600, clip=clip(10, 50))

    def test_sidecar_rotation_and_caps(self):
        cap = {"title": "A title", "description": "d" * 50, "hashtags": ["#a", "#b", "#c"]}
        sc = pipeline.build_sidecar(cap, 0)
        assert set(sc["captions"]) == {"youtube", "tiktok", "instagram", "threads", "x", "pinterest", "reddit"}
        assert sc["captions"]["x"]["caption"] == "d" * 50

    def test_caption_parsing_falls_back_and_pads(self):
        cap = pipeline._parse_caption_json('{"title": "T", "description": "D", "hashtags": ["one"]}', clip(0, 40))
        assert cap["hashtags"][0] == "#one" and len(cap["hashtags"]) == 3
        assert pipeline._parse_caption_json("garbage", clip(0, 40, "X"))["title"] == "X"


class TestPipelineWiring:
    def test_invalid_plan_never_renders(self, tmp_path):
        pending = tmp_path / "pending"
        pending.mkdir()
        (pending / "source.mp4").write_bytes(b"x")
        (pending / "transcript.srt").write_text("")
        pipeline._write_pending(str(pending), "file:source.mp4", "t", str(pending / "source.mp4"),
                                str(pending / "transcript.srt"), [], "2026-01-01",
                                source_duration_seconds=600)
        (pending / "clips.json").write_text(json.dumps({"clips": [clip(0, 10)]}))
        with patch.object(pipeline, "process_clip") as render:
            with pytest.raises(pipeline.ClipperError, match="validation"):
                pipeline.run_from_clips_json(str(pending / "clips.json"))
            render.assert_not_called()

    def test_from_clips_json_writes_outputs(self, tmp_path):
        pending = tmp_path / "p2"
        pending.mkdir()
        (pending / "source.mp4").write_bytes(b"x")
        (pending / "transcript.srt").write_text("")
        pipeline._write_pending(str(pending), "file:source.mp4", "Talk", str(pending / "source.mp4"),
                                str(pending / "transcript.srt"), [], "2026-01-01",
                                source_duration_seconds=600)
        cap = {"title": "Hello", "description": "World", "hashtags": ["#a", "#b", "#c"]}
        (pending / "clips.json").write_text(json.dumps({"clips": [dict(clip(0, 40), caption=cap)]}))

        def fake_render(src, srt, c, out):
            open(out, "wb").write(b"mp4")
            return out

        with patch.object(pipeline, "process_clip", side_effect=fake_render):
            results = pipeline.run_from_clips_json(str(pending / "clips.json"))
        assert len(results) == 1
        sidecar = json.loads(open(results[0]["sidecar"]).read())
        assert sidecar["provenance"]["source_type"] == "file"
        assert not pending.exists()

    def test_prompt_contents(self):
        with patch.object(pipeline, "_call_ai", return_value="[]") as ai:
            assert pipeline.select_clips_with_ai("[0.0s - 5.0s] hi", 600) == []
        prompt = ai.call_args[0][0]
        assert "NEVER return more than 4 clips" in prompt


class TestDotenv:
    def test_inline_comments_and_quotes(self, tmp_path, monkeypatch):
        env = tmp_path / ".env"
        env.write_text('A_TEST_KEY=ollama   # comment\nB_TEST_KEY="x # y"\n')
        monkeypatch.delenv("A_TEST_KEY", raising=False)
        monkeypatch.delenv("B_TEST_KEY", raising=False)
        config.load_dotenv(env)
        import os
        assert os.environ["A_TEST_KEY"] == "ollama"
        assert os.environ["B_TEST_KEY"] == "x # y"

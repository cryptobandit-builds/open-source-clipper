"""Command-line interface: ``python -m clipper`` (or the ``clipper`` entry point)."""
from __future__ import annotations

import argparse
import sys

from . import __version__, config, pipeline


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="clipper",
        description="Turn a long video (YouTube URL or local file) into short captioned clips.",
    )
    p.add_argument("source", nargs="?", help="YouTube URL or path to a local video file")
    mode = p.add_mutually_exclusive_group()
    mode.add_argument("--stop-after-transcribe", action="store_true",
                      help="Stage 1: download/import + transcribe into a pending dir, then stop")
    mode.add_argument("--from-clips-json", metavar="PATH",
                      help="Stage 2: render clips listed in a reviewed clips.json")
    p.add_argument("--output-dir", help="where finished clips are written (default: CLIPPER_OUTPUT_DIR or ./clips)")
    p.add_argument("--provider", choices=list(config.PROVIDER_CHOICES),
                   help="AI provider for clip selection. Default is Ollama. "
                        "auto = GLM when GLM_API_KEY and GLM_BASE_URL are set, "
                        "else the offline heuristic. heuristic = deterministic, no model. "
                        "glm = GLM-5.3-Flash-EXL3 via GLM_BASE_URL (OpenAI-compatible). "
                        "nebius = NVIDIA Nemotron on Nebius Token Factory")
    p.add_argument("--picker", choices=["single", "agentic"],
                   help="single LLM pass, or agentic: proposer model -> critic model re-rank")
    p.add_argument("--tavily", action="store_true", help="fact-check/enrich clip titles with Tavily web search")
    aud = p.add_argument_group("audience fit (Qloo; needs QLOO_API_KEY)")
    aud.add_argument("--audience-fit", action="store_true", help="re-rank clips by Qloo audience affinity")
    aud.add_argument("--audience-age", choices=list(config.AUDIENCE_AGES))
    aud.add_argument("--audience-gender", choices=["male", "female"])
    aud.add_argument("--audience-location", help='e.g. "Los Angeles"')
    aud.add_argument("--audience-ids", help="comma-separated Qloo urn:audience:... IDs")
    p.add_argument("--whisper-model", help="faster-whisper model (tiny, base, small, medium, large-v3)")
    p.add_argument("--min-seconds", type=float, help="minimum clip length in seconds")
    p.add_argument("--max-seconds", type=float, help="maximum clip length in seconds")
    p.add_argument("--max-clips", type=int, help="cap the number of clips (0 = automatic)")
    p.add_argument("--transcriber", choices=["whisper", "sidecar"],
                   help="whisper (default) or sidecar: reuse <video>.srt next to the file (tests/CI)")
    p.add_argument("--width", type=int, help="output width in pixels")
    p.add_argument("--height", type=int, help="output height in pixels")
    p.add_argument("--no-captions", action="store_true", help="do not burn captions into the video")
    p.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    return p


def main(argv: list[str] | None = None) -> None:
    args = build_parser().parse_args(argv)
    overrides = {
        "ai_provider": args.provider,
        "picker": args.picker,
        "tavily_enrich": True if args.tavily else None,
        "audience_fit": True if args.audience_fit else None,
        "audience_age": args.audience_age,
        "audience_gender": args.audience_gender,
        "audience_location": args.audience_location,
        "audience_ids": [a.strip() for a in args.audience_ids.split(",") if a.strip()] if args.audience_ids else None,
        "whisper_model": args.whisper_model,
        "min_clip_seconds": args.min_seconds,
        "max_clip_seconds": args.max_seconds,
        "max_clips": args.max_clips,
        "burn_captions": False if args.no_captions else None,
        "output_dir": args.output_dir,
        "transcriber": args.transcriber,
        "video_width": args.width,
        "video_height": args.height,
    }
    try:
        pipeline.configure(config.settings.update(**overrides))
        if args.from_clips_json:
            if args.source:
                raise pipeline.ClipperError("--from-clips-json cannot be combined with a source.")
            pipeline.run_from_clips_json(args.from_clips_json)
            return
        source = args.source or input("Enter a YouTube URL or video file path: ").strip()
        if not source:
            raise pipeline.ClipperError("No source provided.")
        if args.stop_after_transcribe:
            pipeline.run_stop_after_transcribe(source)
        else:
            pipeline.run_full_pipeline(source)
    except (pipeline.ClipperError, ValueError) as e:
        pipeline.log(str(e), "ERR")
        sys.exit(1)
    except KeyboardInterrupt:
        sys.exit(130)


if __name__ == "__main__":
    main()

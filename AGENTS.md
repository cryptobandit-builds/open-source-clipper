# AGENTS.md — Open Source Clipper

Context for AI coding agents (GitLab Duo Agent Platform, Duo Chat, and other tools that read AGENTS.md).

## What this is
Python 3.10+ tool that turns a long video into short captioned clips:
`clipper/pipeline.py` acquire → transcribe (faster-whisper, or `sidecar` .srt) → pick clips
(Ollama / Claude / Gemini, or the deterministic `heuristic` picker) → policy gate
(`validate_clip_plan`) → ffmpeg render → sidecar caption JSON. Flask UI in `web/`.

## Commands
- Install: `pip install -r requirements.txt pytest ruff` (system: ffmpeg with libass)
- Lint: `ruff check .`
- Tests: `pytest -q` (no network/GPU/API keys needed)
- Golden clip regression: `python scripts/golden_check.py` (update deliberately with `--update`)
- Whisper smoke (downloads tiny model): `pytest -q --run-whisper -k whisper`
- Regenerate the synthetic sample: `python scripts/make_sample_video.py` (needs espeak-ng)
- Run the hosted-demo mode locally: `PUBLIC_DEMO=1 python -m web.server`

## Rules
- Keep default local behaviour unchanged; hosted-only behaviour goes behind `PUBLIC_DEMO`.
- Public demo must never accept URLs/YouTube, never use browser cookies, and must keep upload
  and duration caps. Users clip only files they own.
- Never commit secrets, `.env`, or third-party media. Test media must be self-generated.
- New logic needs deterministic tests; use `ai_provider="heuristic"` + `transcriber="sidecar"`.
- If the golden plan changes, regenerate `tests/golden/sample_talk.plan.json` in the same MR and
  explain why in the MR description.

## GitLab Duo
Custom flows that declare `context:inputs.user_rule` receive this file. The Plan flow, the CI
triage flow, and the Clip Quality agent are documented in `docs/duo.md`. Do not weaken
`PUBLIC_DEMO` guards or skip the golden-plan update when a clip plan changes.

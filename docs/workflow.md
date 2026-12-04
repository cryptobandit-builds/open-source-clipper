# How Clipper works

```
source (file or YouTube URL)
   │  yt-dlp download / local copy
   ▼
work/…/source.mp4 ──► faster-whisper ──► transcript.srt + segments
   │
   ▼
AI clip selection (chunked for long transcripts)
   │  validate_clip_plan(): bounds, min/max length, no overlap, max count
   ▼
ffmpeg: cut, letterbox to WIDTHxHEIGHT, burn ASS captions
   │
   ▼
caption writer (AI or supplied) ──► clips/<tag>_<date>_<slug>.mp4 + .json
```

## Clip-count targets

| Source length | Target clips (advisory min – binding max) |
|---|---|
| < 15 min | 2 – 4 |
| 15–30 min | 4 – 6 |
| 30–45 min | 6 – 8 |
| 45–60 min | 8 – 10 |
| 60–90 min | 10 – 14 |
| 90–120 min | 12 – 18 |
| > 120 min | 15 – 25 |

The minimum is advisory (quality beats quota). `CLIPPER_MAX_CLIPS` overrides the maximum.

## Two-stage mode

`--stop-after-transcribe` writes a pending folder:

```
work/pending/<slug>_<YYYYMMDD-HHMMSS>/
├── source.mp4
├── transcript.srt / transcript.json / transcript.txt
├── meta.json        (source, title, duration, clip target; paths are relative)
└── clips.json       (you write this – see examples/clips.example.json)
```

`--from-clips-json` validates the whole plan first; if any rule fails nothing is
rendered. A clip may include a ready-made `caption` object
(`title`, `description`, `hashtags`) to skip AI caption generation. On full
success the pending folder is removed.

## Sidecar JSON

See `examples/sidecar.example.json`. The same description (≤ 280 chars by
default) is reused on every platform; hashtags are appended where they belong.
Pinterest board, Threads topic and subreddit rotate through the lists in
`CLIPPER_PINTEREST_BOARDS`, `CLIPPER_THREADS_TOPICS` and `CLIPPER_REDDIT_SUBREDDITS`.
The `provenance` block records the exact source and timestamps of each clip.

## Optional steps

Audience re-ranking (Qloo), PayPal sandbox checkout, and the MCP / Alexa+ tools sit beside this pipeline. Each one stays off until its setting or key is present. The hosted demo, the five `/mcp` tools, and the env vars are in [features.md](features.md).

## Web UI

`web/server.py` is a small Flask app bound to `127.0.0.1` by default. Jobs run
one at a time in a background thread; the page polls `/api/jobs/<id>` for stage,
progress and logs, then shows previews and download links. Uploaded source files
are deleted after each job; rendered clips stay in `clips/web-<job-id>/`.

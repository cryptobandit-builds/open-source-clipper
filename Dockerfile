# Open Source Clipper - CPU image for the hosted public demo (Railway).
#   docker build -t clipper .
#   docker run --rm -p 8080:8080 -e PORT=8080 -e GEMINI_API_KEY=... clipper
# Local/self-hosted users can run it with PUBLIC_DEMO=0 to get the full local feature set.

FROM python:3.12-slim-bookworm AS base

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    HF_HOME=/opt/models \
    HF_HUB_DISABLE_TELEMETRY=1

# ffmpeg (Debian build includes libass for burned-in captions) + a font for libass.
RUN apt-get update \
 && apt-get install -y --no-install-recommends ffmpeg fonts-dejavu-core fontconfig ca-certificates \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt pyproject.toml README.md LICENSE ./
RUN pip install -r requirements.txt "anthropic>=0.40"

# Bake the small CPU whisper models into the image so cold starts never download.
ARG WHISPER_MODELS="tiny base"
RUN python -c "import sys; from faster_whisper import WhisperModel; \
[WhisperModel(m, device='cpu', compute_type='int8') for m in sys.argv[1:]]" ${WHISPER_MODELS}
COPY clipper ./clipper
COPY web ./web
COPY scripts ./scripts
COPY examples ./examples
COPY tests/fixtures/sample_talk.mp4 tests/fixtures/sample_talk.srt ./samples/
RUN useradd --create-home --uid 10001 clipper \
 && mkdir -p /data/clips /data/work \
 && chown -R clipper:clipper /data /opt/models /app/samples

USER clipper

# Public-demo defaults. Override any of these in the Railway service variables.
ENV PUBLIC_DEMO=1 \
    CLIPPER_WHISPER_MODEL=tiny \
    CLIPPER_WHISPER_DEVICE=cpu \
    CLIPPER_WHISPER_COMPUTE_TYPE=int8 \
    CLIPPER_VIDEO_WIDTH=720 \
    CLIPPER_VIDEO_HEIGHT=1280 \
    CLIPPER_DEMO_MAX_UPLOAD_MB=100 \
    CLIPPER_DEMO_MAX_VIDEO_SECONDS=600 \
    CLIPPER_OUTPUT_DIR=/data/clips \
    CLIPPER_WORK_DIR=/data/work \
    CLIPPER_SAMPLE_VIDEO=/app/samples/sample_talk.mp4 \
    PORT=8080

EXPOSE 8080

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
  CMD python -c "import os,urllib.request; urllib.request.urlopen(f'http://127.0.0.1:{os.environ.get(\"PORT\",\"8080\")}/healthz', timeout=4)"

# web.server binds 0.0.0.0:$PORT automatically when PORT is set (Railway injects it).
CMD ["python", "-m", "web.server", "--no-browser"]

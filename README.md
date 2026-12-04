# Open Source Clipper

**Open Source Clipper — an open-source video clipping tool.**

Give it a long video (a local file or a YouTube link) and it hands back short,
self-contained, captioned clips ready for Shorts, Reels, TikTok and friends:

1. **Get the video** – upload/drag-and-drop a file, or download a YouTube URL with `yt-dlp`.
2. **Transcribe** – locally with [faster-whisper](https://github.com/SYSTRAN/faster-whisper).
3. **Pick the best moments** – an AI model chooses strong, standalone 30–60 s segments. Local [Ollama](https://ollama.com) is the default. Claude, Gemini, GLM (OpenAI-compatible), and NVIDIA Nemotron on Nebius Token Factory are optional. With no key, the offline heuristic picker is used.
4. **Cut + caption** – `ffmpeg` renders each clip (1920×1080 by default, letterboxed, captions burned in).
5. **Write captions** – a sidecar `.json` next to every clip with a title, description and hashtags for YouTube, TikTok, Instagram, Threads, X, Pinterest and Reddit.

Everything runs on your own machine unless you choose a cloud AI provider.
On the public demo, an unset picker prefers **GLM** when `GLM_API_KEY` and
`GLM_BASE_URL` are set, then Nebius, Gemini, Claude, or another
OpenAI-compatible endpoint, and otherwise the offline heuristic. A local
install with neither `PROVIDER` nor `CLIPPER_AI_PROVIDER` still uses Ollama.
`PROVIDER=auto` selects GLM when that key and base URL are set.

![Web UI](docs/screenshot.png)

## Live demo

The hosted demo clips a file you upload, or the built-in sample talk.

- App: <https://clipper-production-1dab.up.railway.app>
- Simulated Alexa+: <https://clipper-production-1dab.up.railway.app/alexa>
- MCP (Streamable HTTP): <https://clipper-production-1dab.up.railway.app/mcp>

Clips are free unless you opt in to PayPal sandbox checkout. A map of the current feature set is in [docs/features.md](docs/features.md).

---

## No terminal? Use the web UI

1. Install the prerequisites once:
   - **Python 3.10+** – <https://www.python.org/downloads/>
   - **ffmpeg** – macOS: `brew install ffmpeg` · Windows: `winget install Gyan.FFmpeg` · Linux: `sudo apt install ffmpeg`
   - *(Recommended)* **Ollama** for free local AI – <https://ollama.com/download>, then run `ollama pull llama3.1:8b` once.
2. Download this project (green **Code** button → **Download ZIP**) and unzip it.
3. Double-click the launcher:
   - **macOS:** `start.command` (first time: right-click → Open, to get past Gatekeeper)
   - **Windows:** `start.bat`
   - **Linux:** `./start.sh`
4. Your browser opens at <http://127.0.0.1:8765>. Drag a video onto the page (or paste a YouTube link), adjust **Clip options** if you like, and click **Make clips**.
5. Watch the progress bar. When it's done you can preview each clip and download the MP4 and its captions JSON.

The first launch creates a private `.venv` folder and installs the Python
packages; later launches start immediately. Finished clips are also saved in
the `clips/` folder.

| Web UI option | What it controls | Setting |
|---|---|---|
| Clip length | Hard min/max seconds per clip | `CLIPPER_MIN_CLIP_SECONDS` / `CLIPPER_MAX_CLIP_SECONDS` |
| Max number of clips | Cap on clips (0 = automatic by video length) | `CLIPPER_MAX_CLIPS` |
| Transcription accuracy | faster-whisper model size | `CLIPPER_WHISPER_MODEL` |
| AI that picks the clips | Ollama / GLM / Claude / Gemini / Nebius / heuristic | `PROVIDER` or `CLIPPER_AI_PROVIDER` |
| How the AI decides | One pass, or propose-then-critique | `CLIPPER_PICKER` (`single` or `agentic`) |
| Audience fit | Qloo age, gender, location, audience IDs | `CLIPPER_AUDIENCE_FIT` and `CLIPPER_AUDIENCE_*` |
| Burn captions | Subtitles rendered into the video | `CLIPPER_BURN_CAPTIONS` |

---

## Install (command line)

```bash
git clone https://github.com/cryptobandit-builds/open-source-clipper.git
cd open-source-clipper
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt          # or: pip install -e ".[dev]"
cp .env.example .env                     # optional – edit to taste
```

System tools: `ffmpeg` (with libass for captions) and optionally `ollama`.
`scripts/install_system_deps.sh` installs them on macOS (Homebrew) or Debian/Ubuntu.

## Usage

```bash
# One shot: local file or YouTube URL -> ./clips/
python -m clipper my-talk.mp4
python -m clipper "https://www.youtube.com/watch?v=VIDEO_ID"

# Options
python -m clipper my-talk.mp4 --provider claude --min-seconds 20 --max-seconds 45 --max-clips 5
python -m clipper my-talk.mp4 --no-captions --output-dir ~/Videos/clips

# Web UI from the terminal
python -m web.server                     # --port 9000 --no-browser also available
```

### Two-stage (human-in-the-loop) workflow

Prefer to choose clips yourself or with another tool?

```bash
python -m clipper --stop-after-transcribe my-talk.mp4
#  -> work/pending/<slug>_<timestamp>/ with source video, transcript.json/.srt/.txt
#  write clips.json there (see examples/clips.example.json), then:
python -m clipper --from-clips-json work/pending/<slug>_<timestamp>/clips.json
```

Every plan is validated before anything is rendered: numeric in-bounds
timestamps, min/max clip length, no overlaps, and a maximum clip count that
scales with source length. See [docs/workflow.md](docs/workflow.md).

## Configuration

All settings are environment variables (or a `.env` file). See
[`.env.example`](.env.example) for the full list with defaults. Highlights:

| Variable | Default | Purpose |
|---|---|---|
| `PROVIDER` | – | Wins over `CLIPPER_AI_PROVIDER`. Unset stays Ollama. `auto` = GLM if `GLM_API_KEY` and `GLM_BASE_URL` are set, else heuristic |
| `CLIPPER_AI_PROVIDER` | `ollama` | `ollama`, `glm`, `claude`, `gemini`, `nebius`, `openai`, `heuristic`, or `auto` |
| `CLIPPER_OLLAMA_MODEL` | `llama3.1:8b` | Any model you've pulled into Ollama |
| `ANTHROPIC_API_KEY` / `GEMINI_API_KEY` | – | Needed only for Claude / Gemini |
| `GLM_API_KEY` / `NEBIUS_API_KEY` / `QLOO_API_KEY` / `TAVILY_API_KEY` | – | Optional. Missing GLM/Nebius keys (or `GLM_BASE_URL`) use the heuristic; Tavily is skipped when unset; audience fit stays off without a Qloo key |
| `CLIPPER_WHISPER_MODEL` | `medium` | `tiny` … `large-v3` |
| `CLIPPER_OUTPUT_DIR` / `CLIPPER_WORK_DIR` | `./clips` / `./work` | Where clips and scratch files go |
| `CLIPPER_VIDEO_WIDTH` / `CLIPPER_VIDEO_HEIGHT` | `1920` / `1080` | Use `1080`/`1920` for vertical |
| `CLIPPER_YTDLP_COOKIES_BROWSER` | – | Only if YouTube requires sign-in for a video |

Never commit your `.env`; it is ignored by git.

## Output

For each clip you get `clipper_<date>_<slug>.mp4` plus `clipper_<date>_<slug>.json`
(per-platform captions + provenance). Example: [`examples/sidecar.example.json`](examples/sidecar.example.json).
Check a folder of results with `python scripts/verify_outputs.py clips/`.

## Project layout

```
clipper/        core pipeline, MCP tools (`mcp_server.py`, `mcp_jobs.py`), Alexa+ turn (`alexa_agent.py`)
web/            Flask UI, Streamable HTTP MCP at `/mcp`, simulated Alexa+ at `/alexa`
scripts/        helper scripts (system deps, output verifier, caption duplicate audit)
examples/       sample clips.json and sidecar JSON
docs/           feature guide, workflow notes, Duo flows, screenshot
tests/          pytest suite (no network / GPU needed) + synthetic golden fixtures
.gitlab/duo/    GitLab Duo flows, agents, flow runtime config, review instructions
start.*         double-click launchers for the web UI
```

## Development

```bash
pip install -e ".[dev]"
pytest
```

## GitLab Transcend: from local tool to tested, deployed service

### Before
Open Source Clipper worked well **on one laptop**: Ollama on `localhost`, a `medium`
whisper model, YouTube downloads with optional browser cookies, and a test suite that never
touched real media. There was no container, no CI, no deploy, and no way to tell whether a
change to the clip picker silently changed which moments get clipped.

### After
- **One container, two modes.** `Dockerfile` builds a CPU image (ffmpeg + libass, whisper
  `tiny`/`base` baked in). `PUBLIC_DEMO=1` turns the web UI into a safe public demo:
  uploads only (no YouTube/URL input, no browser cookies), upload and duration caps, a small
  job queue, auto-cleanup, and a hosted clip picker (Gemini or Claude via API key; falls back to
  the offline `heuristic` picker). Without `PUBLIC_DEMO`, local behaviour is unchanged.
- **Golden-clip regression.** A self-generated, copyright-free sample talk
  (`tests/fixtures/sample_talk.mp4`, espeak-ng narration + ffmpeg graphics, made by
  `scripts/make_sample_video.py`) runs through the full pipeline in CI with the deterministic
  `heuristic` picker. `scripts/golden_check.py` compares the plan to
  `tests/golden/sample_talk.plan.json` and validates the rendered clips with
  `scripts/verify_outputs.py`.
- **GitLab CI/CD.** `.gitlab-ci.yml`: lint (ruff + Duo config lint) → test (unit, golden clips,
  whisper smoke) → build (image to the GitLab Container Registry, booted and health-checked) →
  security (SAST, Secret Detection, Container Scanning) → deploy to Railway staging + smoke test →
  **manual** production deploy + smoke test.
- **GitLab Duo Agent Platform.** Custom flows in `.gitlab/duo/flows/`:
  **Plan** (turns a clip-request issue into a plan file and a merge request),
  **CI triage** (classifies a failed pipeline and posts one note),
  **Clip-QA** (re-runs the golden check on an MR and posts a PASS / INTENTIONAL DRIFT /
  REGRESSION verdict), **Test-Writer** (plans and pushes missing pytest tests), and
  **Release-notes** (opens a CHANGELOG MR since the last tag). The **Clip Quality** chat
  agent reviews policy, captions, and public-demo guards. Catalog wrappers with
  `public: true` live in `flows/` and `agents/`. How to run them, including the GitLab UI
  steps, is in [docs/duo.md](docs/duo.md). Flow runtime config is in
  `.gitlab/duo/agent-config.yml`, Code Review Flow rules are in
  `.gitlab/duo/mr-review-instructions.yaml`, and `AGENTS.md` gives every agent the
  project rules.

### Setup

```bash
# Local checks (same as CI)
pip install -r requirements.txt pytest ruff pyyaml
ruff check . && python scripts/check_duo_configs.py
pytest -q                                   # includes the golden pipeline test (needs ffmpeg)
python scripts/golden_check.py              # report in build/golden/report.md
pytest -q --run-whisper -k whisper          # optional: real whisper-tiny on the sample

# Demo mode locally
PUBLIC_DEMO=1 GEMINI_API_KEY=... python -m web.server
docker build -t clipper . && docker run --rm -p 8080:8080 -e GEMINI_API_KEY=... clipper
python scripts/smoke_test.py http://127.0.0.1:8080 --full
python scripts/smoke_test.py http://127.0.0.1:8080 --paypal   # opt-in sandbox order only; no approval
```

**Railway:** create a project with `staging` and `production` environments, each with one
service built from this repo's `Dockerfile` (`railway.json` sets the health check to `/healthz`).
Service variables: `GLM_API_KEY` and `GLM_BASE_URL` (the hosted demo prefers GLM),
or `NEBIUS_API_KEY`, `GEMINI_API_KEY`, or `ANTHROPIC_API_KEY`. The image already sets `PUBLIC_DEMO=1`. For Pay clippers
also set `PAYPAL_CLIENT_ID`, `PAYPAL_CLIENT_SECRET`, `PAYPAL_ENV=sandbox`, and
`PAYPAL_PAYOUT_ALLOWLIST` (comma-separated sandbox emails). `PAYPAL_PAYOUT_MAX` defaults
to `1.00`, and the public demo will not pay more than that. Checkout also needs
`PAYPAL_WEBHOOK_ID` and `CLIPPAY_PUBLIC_BASE_URL`. `PORT` is injected by Railway.

**GitLab CI/CD variables** (Settings > CI/CD > Variables):

| Variable | Scope | Flags | Purpose |
|---|---|---|---|
| `RAILWAY_TOKEN` | env `staging` | masked, protected | Railway project token for the staging environment |
| `RAILWAY_TOKEN` | env `production` | masked, protected | Railway project token for the production environment |
| `RAILWAY_SERVICE` | all | – | Railway service name |
| `STAGING_URL` / `PRODUCTION_URL` | all | – | Public URLs used by environments and smoke tests |

API keys stay in Railway, not GitLab: CI uses the deterministic picker and never calls an LLM.

**Duo flows and agents** must be registered in the GitLab UI (AI > Flows / AI > Agents); the
files hold the exact YAML and prompts to paste. See [docs/duo.md](docs/duo.md).

**Updating the golden plan** (only when a picker change is intentional):
`python scripts/golden_check.py --update`, commit the new `tests/golden/sample_talk.plan.json`, and
say why in the MR. Clip-QA will report it as INTENTIONAL DRIFT.

## Hackathon additions

These sit on top of the original local clipper (Ollama or Claude/Gemini, one LLM pass, ffmpeg). Local behaviour is unchanged unless you set the env vars below. Every new network call is skipped or replaced by the offline heuristic when its key is missing, so `pytest` and CI stay offline.

### GLM

OpenAI-compatible chat client in `clipper/llm.py` (`GLMProvider`). Ollama stays the default picker. Choose `PROVIDER=glm`, or `PROVIDER=auto` when both `GLM_API_KEY` and `GLM_BASE_URL` are set. A missing key or base URL uses the heuristic, not a failed request.

| Variable | Default | Purpose |
|---|---|---|
| `GLM_API_KEY` | – | Bearer token. No key → heuristic, not a failed request |
| `GLM_BASE_URL` | – | OpenAI-compatible origin. A host with no path is treated as `<host>/api/v1`. There is no built-in host |
| `GLM_MODEL` | `GLM-5.3-Flash-EXL3` | Served model id |
| `GLM_MAX_TOKENS` | `1024` | Modest cap. Short prompts are clamped to 512; nothing is sent above 2048 |

Runtime rules baked into the client: `stream: false` when the prompt is short and streaming when it is long, no thinking/reasoning flag (thinking stays off), at most two requests in flight, and backoff retries on timeouts, HTTP 5xx, and slow replies.

### Nebius Token Factory (NVIDIA Nemotron)

A second OpenAI-compatible backend, plus a two-step picker (`CLIPPER_PICKER=agentic`) in `clipper/agentic.py`: one call proposes moments, a second critiques and re-ranks them. The same two-step flow runs on GLM (one model, two calls) or on Nemotron (a fast proposer and a larger critic). Optional Tavily enrichment rewrites clip titles from web snippets when `TAVILY_API_KEY` is set; if the key is missing the step is skipped and the clips are unchanged.

Checked against Nebius docs in October 2026 (see `notes/FEEDBACK_LOG.md` for what was not called live):

| Variable | Default | Purpose |
|---|---|---|
| `NEBIUS_API_KEY` | – | Bearer token for Token Factory |
| `NEBIUS_BASE_URL` | `https://api.tokenfactory.nebius.com/v1` | Official OpenAI-compatible base from the API introduction |
| `NEBIUS_MODEL` | `nvidia/NVIDIA-Nemotron-3-Nano-30B-A3B` | Proposer / single-pass model (catalog: eu-north1) |
| `NEBIUS_CRITIC_MODEL` | `nvidia/Nemotron-3-Ultra-550b-a55b` | Critic (catalog: us-central1) |
| `NEBIUS_CRITIC_FALLBACK_MODELS` | `nvidia/nemotron-3-super-120b-a12b` | Tried when the critic id is rejected |
| `NEBIUS_CRITIC_BASE_URL` | `https://api.tokenfactory.us-central1.nebius.com/v1` | Regional host for Ultra/Super |
| `NEBIUS_MAX_TOKENS` | `4096` | Completion cap for Nemotron calls |
| `TAVILY_API_KEY` | – | Title fact-check. Unset → skip |
| `CLIPPER_TAVILY_ENRICH` | off | Turn enrichment on |
| `CLIPPER_PICKER` | `single` | `agentic` for propose-then-critique |

```bash
PROVIDER=nebius NEBIUS_API_KEY=... CLIPPER_PICKER=agentic python -m clipper talk.mp4
# same two-step flow on GLM:
PROVIDER=glm GLM_API_KEY=... GLM_BASE_URL=... CLIPPER_PICKER=agentic python -m clipper talk.mp4
```

### Qloo audience fit

`clipper/audience.py` reads the people, films, brands, and places in each candidate moment, resolves them on Qloo, and blends a taste-affinity score into the ranking. Each kept clip gets a short "why this audience cares" note (LLM when a provider is configured, otherwise a sentence built from the scores).

The client calls only:

- `GET /search` (hackathon quickstart parameter `type`)
- `GET /v2/tags` (`filter.query`)
- `GET /v2/insights` (`filter.type`, `filter.results.entities`, demographic signals, `filter.location.query`)

It does not call `/recs` or `/recommendations`. Responses are cached as JSON under `<work_dir>/qloo_cache` (or `CLIPPER_QLOO_CACHE_DIR`). That directory is gitignored; do not commit Qloo payloads.

The web UI's **Audience fit (Qloo)** panel and the CLI flags `--audience-fit`, `--audience-age`, `--audience-gender`, `--audience-location`, and `--audience-ids` set the same fields.

| Variable | Default | Purpose |
|---|---|---|
| `QLOO_API_KEY` | – | Sent as `X-Api-Key`. Audience fit refuses to run without it |
| `QLOO_BASE_URL` | `https://hackathon.api.qloo.com` | Hackathon host (keys for this host do not work on `api.qloo.com`) |
| `CLIPPER_AUDIENCE_FIT` | off | Re-rank clips by audience affinity |
| `CLIPPER_AUDIENCE_AGE` | – | `24_and_younger`, `25_to_29`, `30_to_34`, `35_to_44`, `45_to_54`, `55_and_older`, `35_and_younger`, `36_to_55` |
| `CLIPPER_AUDIENCE_GENDER` | – | `male` or `female` |
| `CLIPPER_AUDIENCE_LOCATION` | – | Free-text place, sent as `filter.location.query` |
| `CLIPPER_AUDIENCE_IDS` | – | Comma-separated `urn:audience:...` ids |
| `CLIPPER_AUDIENCE_WEIGHT` | `0.6` | Share of the Qloo score in the final rank (rest is clip quality) |
| `CLIPPER_QLOO_CACHE_DIR` | `<work_dir>/qloo_cache` | Private response cache |

```bash
QLOO_API_KEY=... CLIPPER_AUDIENCE_FIT=1 CLIPPER_AUDIENCE_LOCATION="Austin" \
  python -m clipper talk.mp4 --audience-fit --audience-location "Austin"
```

## PayPal AI Hackathon

Every upload is free, including when sandbox PayPal keys are set. Clean clips render and download without a charge. Checkout is opt-in per job: the web UI has an unchecked **Pay with PayPal (sandbox)** box, and the API accepts `pay=true` (also `1`, `on`, or `yes`). Only that request creates a sandbox order and holds clean clips until the webhook. If that opted-in checkout fails (auth, network, or any PayPal error), the upload still returns 202, a warning is logged, and the job renders free with `payment_status` `unavailable`. With no PayPal keys, ClipPay stays off and `pytest` does not call PayPal.

This is a self-contained demo. It refuses `PAYPAL_ENV=live` and the live API host. No client secret is written into the page, the repo, or log lines. `PUBLIC_DEMO=1` keeps that rule: PayPal stays on the sandbox host, and a non-sandbox `PAYPAL_ENV` drops the keys so live credentials are never sent.

### What's new

1. **Quote.** Price is `CLIPPAY_BASE + CLIPPAY_PER_MINUTE × billed minutes + CLIPPAY_PER_CLIP × clip count`, then clamped to `CLIPPAY_MIN`…`CLIPPAY_MAX`. Billed minutes are the source length rounded up, at least one. Clip count is the maximum the pipeline may cut for that length (the same bands as clip selection), or `CLIPPER_MAX_CLIPS` when that is set. Uploads are measured with ffprobe. A YouTube link has to send `duration_seconds` because the file is not on disk yet.
2. **PayPal Orders v2, opt-in.** A job with `pay=true` creates a `CAPTURE` order (`POST /v2/checkout/orders` on `api-m.sandbox.paypal.com`), stores the order id, and returns the `payer-action` (or legacy `approve`) URL. The buyer pays in the PayPal sandbox. The return URL captures the order. That capture does **not** unlock clean clips. Uploads without `pay=true` never call PayPal.
3. **Webhook gate.** `POST /api/clippay/webhook` accepts the event only after the `PAYPAL-TRANSMISSION-ID`, `PAYPAL-TRANSMISSION-TIME`, `PAYPAL-TRANSMISSION-SIG`, `PAYPAL-CERT-URL`, and `PAYPAL-AUTH-ALGO` headers verify. The signed string is `transmission_id|transmission_time|webhook_id|crc32(raw body)` with an unsigned decimal CRC-32, checked as SHA256withRSA against the PayPal certificate. `PAYMENT.CAPTURE.COMPLETED` or `CHECKOUT.ORDER.COMPLETED` must also match this job's order id and the quoted amount. Until that happens, clean MP4s and sidecars answer **402**. A watermarked preview (`CLIPPAY PREVIEW` burned in with ffmpeg `drawtext`) can be rendered first; those files download, the clean ones do not.
4. **Auto-refund.** If the clean render fails after that verified payment, ClipPay refunds the capture (`POST /v2/payments/captures/{id}/refund`). A failed preview before payment is not refunded, because it was not the paid file.
5. **Jobs grid.** The web UI's **Jobs & payments** card is [AG Grid Community 32.3.3](https://www.ag-grid.com/) (MIT), loaded from a pinned jsDelivr URL. It is the community build only: sort, filter, column resize, and multi-row checkboxes. No enterprise modules. Rows come from `GET /api/clippay/jobs` (job id, status, amount, PayPal order id, clipper payee, payout batch, and item status).
6. **Pay clippers.** Each job can store a clipper email. **Earnings** groups those rows (`GET /api/clippay/earnings`). **Pay clippers** sends one sandbox Payouts batch per selected job through the existing payouts client and writes the batch and item status back onto the row. The grid refreshes every few seconds. Payouts stay off unless `PAYPAL_ENV` is sandbox, both keys are set, and `PAYPAL_PAYOUT_ALLOWLIST` is non-empty. The amount is the job quote clamped to `PAYPAL_PAYOUT_MAX` (at least `0.01`). `PUBLIC_DEMO=1` clamps that cap to `1.00` and still drops the keys when `PAYPAL_ENV` is not sandbox. Allowlist addresses are not returned by `/api/config`. An in-flight or successful item is not paid again.

Invoicing (`/v2/invoicing/invoices`) is a different PayPal product and wants a buyer email this local tool does not have. ClipPay uses Orders because the payer is in the browser. See `notes/FEEDBACK_LOG.md` for API shapes that were not called live.

### Environment

| Variable | Default | Purpose |
|---|---|---|
| `PAYPAL_CLIENT_ID` | – | Sandbox app client id. Together with the secret, turns ClipPay on |
| `PAYPAL_CLIENT_SECRET` | – | Sandbox secret. `PAYPAL_SECRET` is accepted when this is unset. Never committed |
| `PAYPAL_ENV` | `sandbox` | Anything else (including `live`) leaves ClipPay off |
| `PAYPAL_WEBHOOK_ID` | – | Webhook id from the sandbox app. Required to verify and release |
| `PAYPAL_CURRENCY` | `USD` | Order currency |
| `CLIPPAY_ENABLED` | auto | `0` forces off. `1` still does nothing without sandbox keys |
| `CLIPPAY_BASE` | `1.00` | Flat fee |
| `CLIPPAY_PER_MINUTE` | `0.25` | Per billed minute of source |
| `CLIPPAY_PER_CLIP` | `0.50` | Per clip in the quote |
| `CLIPPAY_MIN` / `CLIPPAY_MAX` | `1.00` / `25.00` | Clamp |
| `CLIPPAY_PUBLIC_BASE_URL` | request host | Public origin PayPal redirects back to, no trailing path |
| `PAYPAL_PAYOUT_ALLOWLIST` | empty | Comma-separated sandbox emails that may receive Pay clippers. Empty means payouts stay off |
| `PAYPAL_PAYOUT_MAX` | `1.00` | Per-job sandbox cap. The public demo never pays more than `1.00` |

### Sandbox setup

1. Open [PayPal Developer](https://developer.paypal.com/dashboard/applications/sandbox) → Apps & Credentials → **Sandbox** → Create App. Copy the Client ID and Secret into `PAYPAL_CLIENT_ID` and `PAYPAL_CLIENT_SECRET`. Leave the environment on sandbox.
2. In the app, add a webhook whose URL is a public HTTPS address pointing at `/api/clippay/webhook` (a tunnel such as ngrok in front of `python -m web.server`). Subscribe to `CHECKOUT.ORDER.APPROVED`, `CHECKOUT.ORDER.COMPLETED`, `PAYMENT.CAPTURE.COMPLETED`, and `PAYMENT.CAPTURE.REFUNDED`. Copy the webhook id into `PAYPAL_WEBHOOK_ID`.
3. Set `CLIPPAY_PUBLIC_BASE_URL` to that same public origin (for example `https://your-name.ngrok.app`) so the approve button returns to this server.
4. Create a sandbox **personal** buyer at [Sandbox accounts](https://developer.paypal.com/dashboard/accounts) and pay with it. Sandbox money is not real.
5. Start the web UI and drop in a short video you own. **Make clips** is free. To try checkout, check **Pay with PayPal (sandbox)** first; the button then reads **Continue to PayPal**. The jobs grid shows the order id. Clean downloads appear after the verified webhook. If the render then fails, the capture is refunded.

```bash
PAYPAL_CLIENT_ID=... PAYPAL_CLIENT_SECRET=... PAYPAL_WEBHOOK_ID=... PAYPAL_ENV=sandbox \
  CLIPPAY_PUBLIC_BASE_URL=https://your-host.example \
  python -m web.server
```

Localhost alone cannot receive PayPal webhooks. Until a verified event arrives, the order can be captured and the preview can be watermarked, but the clean files stay locked. That is intentional.

### Live sandbox check

`scripts/paypal_sandbox_verify.py` runs the ClipPay PayPal client for real, sandbox only (`https://api-m.sandbox.paypal.com`): OAuth, then a Payouts batch to a sandbox personal-account email, then poll for up to about two minutes with backoff. It passes when every item is `SUCCESS` and the batch is `SUCCESS`, or still `PROCESSING` with every item already final. It prints ids and statuses only. It exits nonzero if credentials are missing, the call fails, or an item does not finish `SUCCESS`.

The sandbox app needs Payouts enabled. `PAYPAL_SANDBOX_RECEIVER` is that personal account's email. `PAYPAL_SANDBOX_AMOUNT` defaults to `0.01` USD. Nothing in the output is a secret.

From the repo root, with those variables already exported:

```bash
python -m pip install -r requirements.txt && python scripts/paypal_sandbox_verify.py
```

The matching pytest hits the same script. It is skipped unless `PAYPAL_CLIENT_ID`, `PAYPAL_CLIENT_SECRET`, and `PAYPAL_SANDBOX_RECEIVER` are all set, so a normal `pytest -q` does not call PayPal:

```bash
python -m pip install -r requirements.txt pytest && pytest -q tests/test_paypal_sandbox_live.py
```

## MCP server / Alexa+

A self-hosted [Model Context Protocol](https://modelcontextprotocol.io) server is part of the same process as the web UI. Voice assistants and desktop clients call it over **Streamable HTTP** at **`/mcp`**. The official Python MCP SDK (`mcp` 2.3) serves the endpoint. It speaks protocol **2025-11-25 or later** (the SDK also accepts the newer handshake). A simulated Alexa+ page at **`/alexa`** uses the same tools, with GLM as the brain when `GLM_API_KEY` and `GLM_BASE_URL` are set.

```
Alexa+ / Claude / Cursor / MCP Inspector
        |  Streamable HTTP  POST/GET/DELETE /mcp
        v
web/asgi.py  (uvicorn)
        |-- /mcp   MCPServer tools, resources, prompts
        |-- /alexa and /api/alexa   simulated Alexa+ (GLM or a tiny offline parser)
        +-- everything else   existing Flask UI and job API
                |
                v
        ClipService  (clipper/mcp_jobs.py)
                |
                v
        same in-memory job queue as the web UI
                |
                v
        clipper/pipeline.py   acquire, transcribe, pick, render
```

The public demo does **not** download YouTube or other links, on the web form or through these tools. Ask it to clip the built-in sample talk, or upload a file you own. A private server (`PUBLIC_DEMO` unset) can start a job from a YouTube link or a direct media URL (mp4, webm, mov, mkv, m4v, avi, mp3, m4a, wav) that you have the rights to clip. Direct downloads are size-capped, do not use browser cookies, and refuse private or loopback hosts.

### Tools

Each tool returns a short spoken line in the text content and the same facts as structured content. Job ids and URLs stay in the structured payload so a voice assistant does not have to spell them.

| Tool | What a voice assistant uses it for |
|---|---|
| `start_clip_job` | Start a job from a link you own, or `use_sample: true` for the built-in sample. Optional `max_clips` (1–8, default 3) and audience age, gender, or city (turns on Qloo when a key is set). |
| `get_job_status` | Progress of one job. An empty `job_id` means the latest job. |
| `list_top_clips` | The strongest clips: title, duration, and why that moment works. |
| `get_audience_fit` | Qloo audience notes (who it fits, the score, and why). |
| `get_clip_links` | Shareable clip URLs. The spoken line names the first clip; the links are structured. |

Resources: `clipper://guide` and `clipper://jobs/{job_id}`. Prompts: `clip_a_video` and `recap_job`.

### Run it locally

```bash
pip install -r requirements.txt
python -m web.server          # http://127.0.0.1:8765  ·  MCP at /mcp  ·  Alexa+ at /alexa
```

Open `/alexa`, type or speak “Clip the best moments from this podcast”, and paste a link you own. Or press **Clip the sample**. The page shows each MCP tool call and reads the spoken reply (Web Speech API, when the browser has it).

With GLM configured, that page uses `GLMProvider` from `clipper/llm.py`. No key is written into the page or the repo. If GLM is not configured, a small built-in parser calls the same tools so the demo still runs offline.

### Connect a client

**MCP Inspector**

```bash
npx @modelcontextprotocol/inspector
```

Choose transport **Streamable HTTP** and URL `http://127.0.0.1:8765/mcp`. You should see the five tools. Call `start_clip_job` with `use_sample` true, then `list_top_clips`.

**Cursor or Claude** (`~/.cursor/mcp.json`, or the equivalent Claude desktop config):

```json
{
  "mcpServers": {
    "clipper": {
      "url": "http://127.0.0.1:8765/mcp"
    }
  }
}
```

When `MCP_AUTH_TOKEN` is set and the server is not in open demo mode, send the bearer token:

```json
{
  "mcpServers": {
    "clipper": {
      "url": "https://clipper-production-1dab.up.railway.app/mcp",
      "headers": { "Authorization": "Bearer YOUR_TOKEN" }
    }
  }
}
```

The hosted demo is open on purpose (no token) unless you set `MCP_REQUIRE_AUTH=1`. Hosts other than localhost are rejected with HTTP 421 until they are allowlisted. Railway's `RAILWAY_PUBLIC_DOMAIN` is added automatically. For any other hostname set `MCP_ALLOWED_HOSTS` or `CLIPPER_PUBLIC_BASE_URL`.

### Environment

| Variable | Default | Purpose |
|---|---|---|
| `MCP_AUTH_TOKEN` | empty | Bearer token. Empty means no auth. Ignored in the public demo unless `MCP_REQUIRE_AUTH=1` |
| `MCP_REQUIRE_AUTH` | off | Require the bearer token even when `PUBLIC_DEMO=1` |
| `MCP_RATE_LIMIT_PER_MINUTE` | 20 demo / 60 otherwise | Cap on tool calls |
| `MCP_MAX_STARTS_PER_HOUR` | 6 demo / 30 otherwise | Cap on new clip jobs |
| `MCP_MAX_QUEUED` | 8 | Concurrent jobs outside the public demo (the demo uses `CLIPPER_DEMO_MAX_QUEUED_JOBS`) |
| `MCP_ALLOWED_HOSTS` | localhost | Extra `Host` values, comma-separated |
| `MCP_ALLOWED_ORIGINS` | localhost | Extra browser `Origin` values |
| `CLIPPER_PUBLIC_BASE_URL` | Railway domain if set | HTTPS origin prepended to share links |
| `CLIPPER_SAMPLE_VIDEO` | bundled sample when present | mp4 used by “clip the sample” |
| `CLIPPER_DIRECT_MAX_MB` | 200 | Max size of a direct media download |

No new paid service is required. GLM, Qloo, and the sample talk stay on the free tiers and keys you already use. The sample in the container is the project's own synthetic talk (`tests/fixtures/sample_talk.mp4`).

## Hackathon entries

Every entry below is submitted under the alias **cryptobandit**.

| Entry | What it adds |
|---|---|
| Provider layer | GLM (hosted default when configured), NVIDIA Nemotron on Nebius Token Factory, Qloo audience fit. See [Hackathon additions](#hackathon-additions). |
| PayPal AI | ClipPay sandbox checkout, opt-in and free by default, plus Pay clippers payouts (allowlist, `$1.00` cap on the public demo). |
| GitLab Transcend | Plan, CI triage, Clip-QA, Test-Writer, Release-notes, and the Clip Quality agent. See [docs/duo.md](docs/duo.md). |
| Amazon Alexa+ | Five MCP tools on `/mcp`, the simulated Alexa+ page at `/alexa`, and the `MCP_*` / `CLIPPER_*` settings in [MCP server / Alexa+](#mcp-server--alexa). |

## Responsible use

Only clip videos you own or have permission to reuse, and respect the terms
of service of the platforms you download from and post to. The hosted demo only processes
files you upload yourself; it never downloads from YouTube or other sites.

## License

[MIT](LICENSE)

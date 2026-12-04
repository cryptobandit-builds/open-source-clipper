# Current feature set

Open Source Clipper still does the local job: acquire a video, transcribe it, pick moments, render captioned clips, and write a sidecar JSON. The sections below are the additions on that pipeline. Local behaviour stays on Ollama and a free render unless you set the variables named here.

Live demo:

- <https://clipper-production-1dab.up.railway.app>
- Simulated Alexa+: <https://clipper-production-1dab.up.railway.app/alexa>
- MCP: <https://clipper-production-1dab.up.railway.app/mcp>

Hackathon entries are listed under the alias **cryptobandit** only. Longer tables and the sandbox click-path live in the [README](../README.md).

## Provider layer

`PROVIDER` wins over `CLIPPER_AI_PROVIDER`. Names: `ollama`, `glm`, `claude`, `gemini`, `nebius`, `openai`, `heuristic`, and `auto`.

| How you run it | Picker |
|---|---|
| Neither variable set, on your machine | Ollama (`llama3.1:8b`) |
| `PROVIDER=auto` | GLM when `GLM_API_KEY` and `GLM_BASE_URL` are both set, otherwise the offline heuristic |
| Public demo, provider still the Ollama default or a keyed provider with no key | GLM if those two GLM variables are set, then Nebius, Gemini, Claude, or an OpenAI-compatible endpoint, otherwise the heuristic |

A keyed provider with no key resolves to the heuristic, so tests and CI stay offline.

### GLM

OpenAI-compatible client (`GLMProvider` in `clipper/llm.py`). There is no built-in host: set `GLM_BASE_URL` (a host with no path is treated as `<host>/api/v1`). Default model `GLM-5.3-Flash-EXL3`. `GLM_MAX_TOKENS` defaults to `1024` (short prompts are clamped to 512; nothing is sent above 2048). The client sends `stream: false` on short prompts and streams long ones, sends no thinking or reasoning flag, keeps at most two requests in flight, and retries timeouts, HTTP 5xx, and slow replies. The simulated Alexa+ page uses this same client when both GLM variables are set.

### Nebius / Nemotron

Second OpenAI-compatible backend. `CLIPPER_PICKER=agentic` proposes moments, then a second call critiques and re-ranks them. On Nebius the proposer default is `nvidia/NVIDIA-Nemotron-3-Nano-30B-A3B` and the critic default is `nvidia/Nemotron-3-Ultra-550b-a55b`, with `nvidia/nemotron-3-super-120b-a12b` as the critic fallback. The same two-step flow can run on GLM (one model, two calls). Optional Tavily title enrichment runs only when `TAVILY_API_KEY` is set and `CLIPPER_TAVILY_ENRICH` is on.

| Variable | Default |
|---|---|
| `NEBIUS_API_KEY` | unset (heuristic if the provider is `nebius` and this is empty) |
| `NEBIUS_BASE_URL` | `https://api.tokenfactory.nebius.com/v1` |
| `NEBIUS_MODEL` | `nvidia/NVIDIA-Nemotron-3-Nano-30B-A3B` |
| `NEBIUS_CRITIC_MODEL` | `nvidia/Nemotron-3-Ultra-550b-a55b` |
| `NEBIUS_CRITIC_FALLBACK_MODELS` | `nvidia/nemotron-3-super-120b-a12b` |
| `NEBIUS_CRITIC_BASE_URL` | `https://api.tokenfactory.us-central1.nebius.com/v1` |
| `NEBIUS_MAX_TOKENS` | `4096` |
| `CLIPPER_PICKER` | `single` (`agentic` for propose-then-critique) |

### Qloo audience fit

`clipper/audience.py` reads people, films, brands, and places in each candidate, resolves them on Qloo, and blends a taste-affinity score into the ranking. Each kept clip can get a short "why this audience cares" note. The client calls `GET /search`, `GET /v2/tags`, and `GET /v2/insights`. It does not call `/recs` or `/recommendations`. Responses cache under `<work_dir>/qloo_cache` (gitignored).

Audience fit stays off without `QLOO_API_KEY`. The web **Audience fit (Qloo)** panel and the CLI flags `--audience-fit`, `--audience-age`, `--audience-gender`, `--audience-location`, and `--audience-ids` set the same fields.

| Variable | Default | Purpose |
|---|---|---|
| `QLOO_API_KEY` | unset | Sent as `X-Api-Key` |
| `QLOO_BASE_URL` | `https://hackathon.api.qloo.com` | Hackathon host |
| `CLIPPER_AUDIENCE_FIT` | off | Re-rank by audience affinity |
| `CLIPPER_AUDIENCE_AGE` | unset | Age bucket, such as `25_to_29` |
| `CLIPPER_AUDIENCE_GENDER` | unset | `male` or `female` |
| `CLIPPER_AUDIENCE_LOCATION` | unset | Free-text place (`filter.location.query`) |
| `CLIPPER_AUDIENCE_IDS` | unset | Comma-separated `urn:audience:...` ids |
| `CLIPPER_AUDIENCE_WEIGHT` | `0.6` | Share of the Qloo score in the final rank |
| `CLIPPER_QLOO_CACHE_DIR` | `<work_dir>/qloo_cache` | Private response cache |

## ClipPay

Every upload is free, including when sandbox PayPal keys are set. Clean clips render and download with no charge. Checkout is opt-in per job: the web UI checkbox **Pay with PayPal (sandbox)** starts unchecked, and the API accepts `pay=true` (`1`, `on`, and `yes` count too). Only that request creates a sandbox order and holds clean clips until the webhook. If that opted-in checkout fails, the upload still returns 202 and the job renders free with `payment_status` `unavailable`. With no PayPal keys, ClipPay stays off.

The demo refuses `PAYPAL_ENV=live` and the live API host. `PUBLIC_DEMO=1` keeps PayPal on the sandbox host and drops the keys when `PAYPAL_ENV` is not `sandbox`. No client secret is written into the page, the repo, or log lines.

Quote: `CLIPPAY_BASE + CLIPPAY_PER_MINUTE × billed minutes + CLIPPAY_PER_CLIP × clip count`, clamped to `CLIPPAY_MIN`…`CLIPPAY_MAX`. A job with `pay=true` creates a `CAPTURE` order on `api-m.sandbox.paypal.com`. The return URL captures the order. That capture does not unlock clean clips. `POST /api/clippay/webhook` releases them only after the PayPal transmission headers verify and `PAYMENT.CAPTURE.COMPLETED` or `CHECKOUT.ORDER.COMPLETED` matches this job's order id and quoted amount. Until then, clean MP4s and sidecars answer 402. A watermarked preview can download earlier. If the clean render fails after a verified payment, ClipPay refunds the capture.

| Variable | Default | Purpose |
|---|---|---|
| `PAYPAL_CLIENT_ID` / `PAYPAL_CLIENT_SECRET` | unset | Sandbox app. Together they turn ClipPay on. `PAYPAL_SECRET` is accepted when the client secret is unset |
| `PAYPAL_ENV` | `sandbox` | Any other value leaves ClipPay off |
| `PAYPAL_WEBHOOK_ID` | unset | Required to verify and release |
| `CLIPPAY_PUBLIC_BASE_URL` | request host | Public origin PayPal redirects back to |
| `CLIPPAY_ENABLED` | auto | `0` forces off. `1` still does nothing without sandbox keys |
| `CLIPPAY_BASE` / `CLIPPAY_PER_MINUTE` / `CLIPPAY_PER_CLIP` | `1.00` / `0.25` / `0.50` | Quote |
| `CLIPPAY_MIN` / `CLIPPAY_MAX` | `1.00` / `25.00` | Clamp |

## Pay clippers

The jobs grid (**Jobs & payments**, AG Grid Community) can store a clipper email. **Earnings** groups those rows. **Pay clippers** sends one sandbox Payouts batch per selected job and writes the batch and item status back onto the row.

Payouts stay off unless `PAYPAL_ENV` is `sandbox`, both keys are set, and `PAYPAL_PAYOUT_ALLOWLIST` is a non-empty list of sandbox emails. The amount is the job quote clamped to `PAYPAL_PAYOUT_MAX` (at least `0.01`). On the public demo that cap is never above **$1.00**. Allowlist addresses are not returned by `/api/config`. An in-flight or successful item is not paid again.

| Variable | Default | Purpose |
|---|---|---|
| `PAYPAL_PAYOUT_ALLOWLIST` | empty | Comma-separated sandbox emails. Empty means payouts stay off |
| `PAYPAL_PAYOUT_MAX` | `1.00` | Per-job sandbox cap. The public demo never pays more than `1.00` |

## GitLab Duo

Custom flows and the Clip Quality agent are documented in [duo.md](duo.md), filed as **cryptobandit**.

| Item | What a reviewer sees |
|---|---|
| Plan | Turns a clip-request issue into `docs/plans/issue-<IID>.md` and opens a merge request. It does not change product code. |
| CI triage | Classifies a failed pipeline and posts one note. It does not push a fix. |
| Clip-QA | Re-runs the golden check and posts `PASS`, `INTENTIONAL DRIFT`, or `REGRESSION`. |
| Test-Writer | Pushes missing pytest files onto the merge request branch. |
| Release-notes | Opens a CHANGELOG merge request since the last tag. |
| Clip Quality | Chat verdict: `SHIP`, `REVISE`, or `BLOCK`. |

`AGENTS.md` is the project rule file those flows receive when they input `context:inputs.user_rule`.

## Alexa+ MCP server

The web process serves a [Model Context Protocol](https://modelcontextprotocol.io) endpoint at **`/mcp`** (official Python MCP SDK, Streamable HTTP, protocol 2025-11-25 or later). A simulated Alexa+ page at **`/alexa`** calls the same tools. With GLM configured, that page uses `GLMProvider`. With no GLM key, a small built-in parser calls the same tools so the page still runs offline.

The public demo clips the built-in sample talk, or a file you upload on the Clipper page. A private server can start a job from a YouTube link or a direct media URL you have the rights to clip. Direct downloads are size-capped, do not use browser cookies, and refuse private or loopback hosts.

### Tools

Each tool returns a short spoken line plus the same facts as structured content.

| Tool | What it does |
|---|---|
| `start_clip_job` | Start from a link you own, or `use_sample: true` for the built-in sample. Optional `max_clips` (1–8, default 3) and audience age, gender, or city (turns on Qloo when a key is set). |
| `get_job_status` | Progress of one job. An empty `job_id` means the latest job. |
| `list_top_clips` | Title, duration, and why that moment works. |
| `get_audience_fit` | Qloo audience notes (who it fits, the score, and why). |
| `get_clip_links` | Shareable clip URLs in the structured result. The spoken line names the first clip. |

Resources: `clipper://guide` and `clipper://jobs/{job_id}`. Prompts: `clip_a_video` and `recap_job`.

### `MCP_*` and `CLIPPER_*` settings

| Variable | Default | Purpose |
|---|---|---|
| `MCP_AUTH_TOKEN` | empty | Bearer token. Empty means no auth. Ignored in the public demo unless `MCP_REQUIRE_AUTH=1` |
| `MCP_REQUIRE_AUTH` | off | Require the bearer token even when `PUBLIC_DEMO=1` |
| `MCP_RATE_LIMIT_PER_MINUTE` | 20 in the demo, 60 otherwise | Cap on tool calls |
| `MCP_MAX_STARTS_PER_HOUR` | 6 in the demo, 30 otherwise | Cap on new clip jobs |
| `MCP_MAX_QUEUED` | 8 | Concurrent jobs outside the public demo (the demo uses `CLIPPER_DEMO_MAX_QUEUED_JOBS`) |
| `MCP_ALLOWED_HOSTS` | localhost | Extra `Host` values, comma-separated. Railway's public domain is added automatically |
| `MCP_ALLOWED_ORIGINS` | localhost | Extra browser `Origin` values |
| `CLIPPER_PUBLIC_BASE_URL` | Railway domain when that is set | HTTPS origin prepended to share links |
| `CLIPPER_SAMPLE_VIDEO` | bundled sample when present | mp4 used by "clip the sample" (`/app/samples/sample_talk.mp4` in the image) |
| `CLIPPER_DIRECT_MAX_MB` | 200 | Max size of a direct media download on a private server |

Other `CLIPPER_*` settings (whisper model, clip length, output folders, audience fields) are in the README configuration table and in `.env.example`.

## Hackathon entries

Submitted as **cryptobandit**:

| Entry | Where to read it |
|---|---|
| Provider layer (GLM, Nebius/Nemotron, Qloo) | This page, and the README section "Hackathon additions" |
| PayPal AI (ClipPay and Pay clippers) | This page, and the README section "PayPal AI Hackathon" |
| GitLab Transcend (Duo flows and Clip Quality) | [duo.md](duo.md) |
| Amazon Alexa+ (MCP and the simulated page) | This page, and `HACKATHON-AMAZON.md` |

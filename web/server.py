"""Tiny local web UI for Open Source Clipper.

Run:  python -m web.server        (from the project root)
Then open http://127.0.0.1:8765 in your browser (it opens automatically).

Everything runs on your own computer: uploads, transcription and rendering
never leave the machine unless you pick a cloud AI provider (Claude/Gemini)
for clip selection.
"""
from __future__ import annotations

import argparse
import html
import os
import queue
import shutil
import signal
import sys
import threading
import time
import uuid
import webbrowser
from decimal import Decimal
from pathlib import Path

# Allow `python web/server.py` as well as `python -m web.server`.
ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from flask import Flask, abort, jsonify, request, send_from_directory  # noqa: E402
from werkzeug.utils import secure_filename  # noqa: E402

from clipper import __version__, alexa_agent, clippay, config, llm, paypal, pipeline  # noqa: E402
from clipper.errors import ClipperError  # noqa: E402
from clipper.mcp_jobs import ClipService  # noqa: E402
from clipper.paypal import PayPalError, PayPalVerifyError  # noqa: E402

STATIC_DIR = Path(__file__).resolve().parent / "static"
STAGE_WEIGHTS = [("download", 0.10), ("transcribe", 0.40), ("select", 0.20), ("render", 0.30)]
STAGE_LABELS = {
    "queued": "Waiting in line…",
    "download": "Getting the video",
    "transcribe": "Transcribing speech",
    "select": "Picking the best moments",
    "render": "Cutting clips",
    "done": "Done",
    "error": "Something went wrong",
    "awaiting_payment": "Waiting for PayPal",
    "preview_ready": "Watermarked preview ready",
    "cancelled": "Payment cancelled",
}

app = Flask(__name__, static_folder=str(STATIC_DIR), static_url_path="/static")


def _max_upload_bytes() -> int:
    local_mb = int(os.environ.get("CLIPPER_MAX_UPLOAD_MB", "4096"))
    mb = min(local_mb, config.settings.demo_max_upload_mb) if config.settings.public_demo else local_mb
    return mb * 1024 * 1024


app.config["MAX_CONTENT_LENGTH"] = _max_upload_bytes()

_jobs: dict[str, dict] = {}
_jobs_lock = threading.Lock()
_payout_lock = threading.Lock()
_queue: "queue.Queue[str]" = queue.Queue()
_worker_stop = threading.Event()
_worker_thread: threading.Thread | None = None
_worker_lock = threading.Lock()


def _overall(stage: str, fraction: float) -> float:
    done = 0.0
    for name, weight in STAGE_WEIGHTS:
        if name == stage:
            return round(done + weight * fraction, 4)
        done += weight
    return 1.0 if stage == "done" else 0.0


def _public_job(job: dict) -> dict:
    out = {k: job[k] for k in ("id", "status", "stage", "progress", "error", "created_at", "source_label")}
    out["stage_label"] = STAGE_LABELS.get(job["stage"], job["stage"])
    out["logs"] = job["logs"][-200:]
    paypal_on = config.settings.paypal_enabled
    out["payment_status"] = job.get("payment_status") or ("not_required" if not paypal_on else "unpaid")
    out["amount"] = job.get("amount")
    out["currency"] = job.get("currency")
    out["paypal_order_id"] = job.get("paypal_order_id")
    out["webhook_verified"] = bool(job.get("webhook_verified"))
    out["approval_url"] = job.get("approval_url") if out["payment_status"] == "awaiting_payment" else None
    out["quote"] = job.get("quote")
    out["payment_warning"] = job.get("payment_warning")
    out["payee"] = job.get("payee") or ""
    out["payout_amount"] = job.get("payout_amount")
    out["payout_batch_id"] = job.get("payout_batch_id")
    out["payout_batch_status"] = job.get("payout_batch_status")
    out["payout_item_id"] = job.get("payout_item_id")
    out["payout_item_status"] = job.get("payout_item_status")
    out["results"] = []
    for r in job["results"]:
        released = clippay.file_is_released(job, r, paypal_enabled=paypal_on)
        video = os.path.basename(r["video"]) if r.get("video") else ""
        sidecar = os.path.basename(r["sidecar"]) if r.get("sidecar") else ""
        item = {
            "title": r["title"],
            "description": r["description"],
            "hashtags": r["hashtags"],
            "start": r["start"],
            "end": r["end"],
            "watermarked": bool(r.get("watermarked")),
            "locked": not released,
            "video_url": f"/api/jobs/{job['id']}/files/{video}" if released and video else None,
            "sidecar_url": f"/api/jobs/{job['id']}/files/{sidecar}" if released and sidecar else None,
            **{k: r[k] for k in pipeline.SIDECAR_EXTRA_KEYS if r.get(k)},
        }
        out["results"].append(item)
    return out


def _run_job(job: dict) -> None:
    """Render one job. A watermarked run is a preview; a clean run can refund on failure."""
    base_settings = config.settings
    # Snapshotted so a webhook that flips the job mid-render cannot strip this pass.
    watermark_this_run = bool(job.get("render_watermark"))

    def on_log(msg: str, level: str, job=job) -> None:
        job["logs"].append({"t": time.strftime("%H:%M:%S"), "level": level, "msg": msg})

    def on_progress(stage: str, fraction: float, job=job) -> None:
        job["stage"] = stage
        job["progress"] = _overall(stage, fraction)

    pipeline.add_log_listener(on_log)
    pipeline.add_progress_listener(on_progress)
    job["status"] = "running"
    try:
        if watermark_this_run:
            on_log("Rendering a watermarked preview. Clean clips unlock after PayPal verifies payment.", "STEP")
        watermark = clippay.PREVIEW_WATERMARK if watermark_this_run else ""
        pipeline.configure(base_settings.update(**job["options"], clippay_watermark_text=watermark))
        results = pipeline.run_full_pipeline(job["source"], out_dir=job["out_dir"])
        for item in results:
            item["watermarked"] = watermark_this_run
        job["results"] = results
        if watermark_this_run:
            job.update(status="preview_ready", stage="preview_ready", progress=1.0, released=False)
        else:
            paid = job.get("payment_status") in clippay.FREE_PAYMENT_STATUSES or (
                not config.settings.paypal_enabled
            ) or (job.get("webhook_verified") and job.get("payment_status") == "paid")
            job.update(status="done", stage="done", progress=1.0, released=paid)
    except Exception as e:  # surface every failure to the UI
        job.update(status="error", stage="error", error=str(e), released=False)
        on_log(str(e), "ERR")
        if clippay.should_refund(job, watermarked_run=watermark_this_run):
            _refund_paid_job(job, reason=str(e))
    finally:
        pipeline.remove_log_listener(on_log)
        pipeline.remove_progress_listener(on_progress)
        pipeline.configure(base_settings)
        rerender = False
        # A paid preview that failed still owes the buyer a clean render. A failed
        # clean render refunds first, which clears webhook_verified, so this does
        # not queue another pass after a refund.
        if job.pop("rerender_clean", False) and job.get("webhook_verified"):
            job["render_watermark"] = False
            job.update(status="queued", stage="queued", progress=0.0, error=None)
            rerender = True
        _release_upload(job, keep=rerender)
        if rerender:
            _queue.put(job["id"])


def _release_upload(job: dict, *, keep: bool) -> None:
    """Delete the upload once no later render needs it.

    ClipPay keeps the file after a watermarked preview so the paid re-render
    can still read it. With ClipPay off, the upload is removed after the run,
    which is the original behaviour.
    """
    path = job.get("upload_path")
    if not path or keep:
        return
    finished = job.get("status") == "done" or job.get("payment_status") in {
        "refunded", "refund_failed", "cancelled",
    }
    if config.settings.paypal_enabled and not finished:
        return
    shutil.rmtree(os.path.dirname(path), ignore_errors=True)
    job["upload_path"] = None


def _worker() -> None:
    """Pull job ids until the ASGI lifespan stops this consumer."""
    while not _worker_stop.is_set():
        try:
            job_id = _queue.get(timeout=0.2)
        except queue.Empty:
            continue
        try:
            job = _jobs.get(job_id)
            if job is not None:
                _run_job(job)
        finally:
            _queue.task_done()


def start_worker() -> None:
    """Start the clip-job consumer for this module's queue. Idempotent.

    ``python -m web.server`` loads this file as ``__main__`` and then imports it
    again as ``web.server`` for the ASGI app. A thread started in ``main``
    waits on the ``__main__`` queue, while ``/api/jobs`` and the MCP tools
    enqueue on ``web.server``. The ASGI lifespan must start the consumer on
    that second module. ``CLIPPER_DEMO_MAX_QUEUED_JOBS`` is enforced when a
    job is accepted, not by running extra consumers.
    """
    global _worker_thread
    with _worker_lock:
        if _worker_thread is not None and _worker_thread.is_alive():
            return
        _worker_stop.clear()
        _worker_thread = threading.Thread(target=_worker, name="clipper-worker", daemon=True)
        _worker_thread.start()
    print("Clip job worker started.", flush=True)


def stop_worker() -> None:
    """Stop the consumer when the ASGI server shuts down."""
    global _worker_thread
    _worker_stop.set()
    thread = _worker_thread
    if thread is not None:
        thread.join(timeout=5)
    with _worker_lock:
        if thread is not None and thread.is_alive():
            return
        if _worker_thread is thread:
            _worker_thread = None


def _refund_paid_job(job: dict, *, reason: str) -> None:
    client = paypal.get_client()
    capture_id = job.get("paypal_capture_id")
    if client is None or not capture_id:
        job["payment_status"] = "refund_failed"
        job["refund_error"] = "ClipPay could not refund because the PayPal client or capture id is missing."
        return
    try:
        refund = client.refund_capture(
            capture_id,
            amount=str(job.get("amount")),
            currency=str(job.get("currency") or "USD"),
            note=f"ClipPay refund: the clip job failed after payment. {reason}"[:255],
        )
    except PayPalError as e:
        job["payment_status"] = "refund_failed"
        job["refund_error"] = str(e)[:300]
        return
    job["payment_status"] = "refunded"
    job["paypal_refund_id"] = refund.get("id")
    job["released"] = False
    job["webhook_verified"] = False


def _ensure_clean_render(job: dict) -> None:
    """Queue an unwatermarked render once payment is verified. Skip if one is already running."""
    clean_done = job.get("status") == "done" and not any(r.get("watermarked") for r in job.get("results") or [])
    if clean_done:
        job["released"] = True
        return
    if job.get("status") in {"queued", "running"} and not job.get("render_watermark"):
        return
    if job.get("status") in {"queued", "running"} and job.get("render_watermark"):
        job["rerender_clean"] = True
        return
    job["render_watermark"] = False
    job.update(status="queued", stage="queued", progress=0.0, error=None)
    _queue.put(job["id"])


def _capture_job(job: dict) -> dict:
    """Capture the PayPal order. Does not release clips; the webhook does that."""
    if job.get("paypal_capture_id"):
        return {"capture_id": job["paypal_capture_id"], "status": job.get("payment_status")}
    client = paypal.get_client()
    if client is None or not job.get("paypal_order_id"):
        raise PayPalError("ClipPay is not configured for this job.")
    captured = client.capture_order(job["paypal_order_id"])
    if captured.get("amount") and job.get("amount"):
        if Decimal(str(captured["amount"])) != Decimal(str(job["amount"])):
            raise PayPalError("PayPal captured a different amount than the ClipPay quote.")
    if captured.get("currency") and job.get("currency"):
        if str(captured["currency"]).upper() != str(job["currency"]).upper():
            raise PayPalError("PayPal captured a different currency than the ClipPay quote.")
    job["paypal_capture_id"] = captured["capture_id"]
    if job.get("payment_status") not in {"paid", "refunded"}:
        job["payment_status"] = "captured"
    return captured


def _parse_options(form) -> dict:
    def num(name, cast):
        raw = (form.get(name) or "").strip()
        return cast(raw) if raw else None

    if config.settings.public_demo:
        # Hosted demo: the server decides provider + model; ignore client overrides
        # unless they pick an allowed value.
        provider = (form.get("provider") or "").strip() or None
        if provider not in (None, "heuristic") and not _provider_available(provider):
            provider = None
        whisper = (form.get("whisper_model") or "").strip() or None
        if whisper is not None and whisper not in config.settings.demo_whisper_models:
            raise ValueError(f"The public demo only offers: {', '.join(config.settings.demo_whisper_models)}")

    else:
        provider = (form.get("provider") or "").strip() or None
        whisper = (form.get("whisper_model") or "").strip() or None
    picker = (form.get("picker") or "").strip() or None
    audience_on = _flag(form, "audience_fit")
    audience_ids = [a.strip() for a in (form.get("audience_ids") or "").split(",") if a.strip()]
    if any(not a.startswith("urn:audience:") for a in audience_ids):
        raise ValueError("Qloo audience IDs look like urn:audience:...")
    opts = {
        "ai_provider": provider,
        "picker": picker,
        "tavily_enrich": _flag(form, "tavily") if "tavily" in form else None,
        "audience_fit": audience_on if "audience_fit" in form else None,
        "audience_age": (form.get("audience_age") or "").strip() if audience_on else None,
        "audience_gender": (form.get("audience_gender") or "").strip().lower() if audience_on else None,
        "audience_location": (form.get("audience_location") or "").strip()[:80] if audience_on else None,
        "audience_ids": audience_ids if audience_on else None,
        "whisper_model": whisper,
        "min_clip_seconds": num("min_seconds", float),
        "max_clip_seconds": num("max_seconds", float),
        "max_clips": num("max_clips", int),
        "burn_captions": (form.get("captions", "on") not in ("off", "false", "0")),
    }
    config.settings.update(**opts).validate()  # raises ValueError on bad combos
    return opts


def _flag(form, name: str) -> bool:
    return (form.get(name) or "").strip().lower() in ("1", "on", "true", "yes")


def _provider_available(name: str) -> bool:
    s = config.settings
    if name == "ollama":
        return not s.public_demo
    return s.has_key_for(name)


def _cleanup_old_demo_jobs() -> None:
    """Public demo: forget finished jobs (and their files) older than the retention window."""
    cutoff = time.time() - config.settings.demo_retention_minutes * 60
    with _jobs_lock:
        stale = [j for j in _jobs.values() if j["status"] in ("done", "error") and j["created_at"] < cutoff]
        for job in stale:
            _jobs.pop(job["id"], None)
    for job in stale:
        shutil.rmtree(job["out_dir"], ignore_errors=True)


def _active_jobs() -> int:
    with _jobs_lock:
        return sum(1 for j in _jobs.values() if j["status"] in ("queued", "running"))


class FlaskClipBackend:
    """Job store the MCP tools and the simulated Alexa+ page share with the web UI."""

    def start_job(self, source: str, label: str, options: dict) -> dict:
        if config.settings.public_demo and not pipeline.is_local_video(source):
            raise ClipperError(
                "The public demo only accepts uploaded files you own; URL downloads are disabled."
            )
        try:
            config.settings.update(**options).validate()
        except (ValueError, KeyError) as exc:
            raise ClipperError(str(exc)) from exc
        if config.settings.public_demo:
            _cleanup_old_demo_jobs()
            if _active_jobs() >= config.settings.demo_max_queued_jobs:
                raise ClipperError("The demo is busy right now. Please try again in a few minutes.")
        job_id = uuid.uuid4().hex[:12]
        out_dir = os.path.join(config.settings.output_dir, f"web-{job_id}")
        job = {
            "id": job_id, "status": "queued", "stage": "queued", "progress": 0.0, "error": None,
            "created_at": time.time(), "source": source, "source_label": label,
            "upload_path": None, "out_dir": out_dir, "options": options,
            "logs": [], "results": [],
            **clippay.fresh_payment(False), **clippay.fresh_payout(""),
        }
        with _jobs_lock:
            _jobs[job_id] = job
        _queue.put(job_id)
        return _public_job(job)

    def get_job(self, job_id: str) -> dict | None:
        job = _jobs.get(job_id)
        return _public_job(job) if job else None

    def list_jobs(self) -> list[dict]:
        with _jobs_lock:
            jobs = sorted(_jobs.values(), key=lambda item: item["created_at"], reverse=True)
        return [_public_job(job) for job in jobs]

    def active_jobs(self) -> int:
        return _active_jobs()


_clip_service: ClipService | None = None


def get_clip_service() -> ClipService:
    global _clip_service
    if _clip_service is None:
        _clip_service = ClipService(FlaskClipBackend())
    return _clip_service


@app.get("/healthz")
def healthz():
    s = config.settings
    return jsonify({"ok": True, "version": __version__, "public_demo": s.public_demo,
                    "provider": s.ai_provider, "picker": s.picker, "ffmpeg": shutil.which("ffmpeg") is not None,
                    "qloo": bool(s.qloo_api_key), "tavily": bool(s.tavily_api_key),
                    "clippay": s.paypal_enabled, "payouts": s.payouts_enabled,
                    "mcp": "/mcp"})


@app.get("/")
def index():
    return send_from_directory(STATIC_DIR, "index.html")


@app.get("/alexa")
def alexa_page():
    return send_from_directory(STATIC_DIR, "alexa.html")


@app.post("/api/alexa")
def alexa_talk():
    """One simulated Alexa+ turn. The brain is GLM when configured, otherwise a built-in parser."""
    data = request.get_json(silent=True) or {}
    utterance = data.get("utterance") if data.get("utterance") is not None else data.get("text")
    url = data.get("url") or ""
    if not isinstance(utterance, str) or not isinstance(url, str):
        return jsonify({"error": "utterance and url must be text"}), 400
    return jsonify(alexa_agent.respond(utterance, url, get_clip_service()))


@app.get("/api/config")
def api_config():
    s = config.settings
    return jsonify({
        "version": __version__,
        "provider": s.ai_provider,
        "providers": {name: _provider_available(name) for name in llm.provider_names()},
        "picker": s.picker,
        "features": {"agentic": True, "tavily": bool(s.tavily_api_key), "qloo": bool(s.qloo_api_key)},
        "tavily": s.tavily_enrich,
        "audience": {"enabled": s.audience_fit, "age": s.audience_age, "gender": s.audience_gender,
                     "location": s.audience_location, "ids": list(s.audience_ids)},
        "audience_ages": list(config.AUDIENCE_AGES),
        "whisper_model": s.whisper_model,
        "whisper_models": list(s.demo_whisper_models) if s.public_demo
        else ["tiny", "base", "small", "medium", "large-v3"],
        "public_demo": s.public_demo,
        "allow_url": not s.public_demo,
        "max_video_seconds": s.demo_max_video_seconds if s.public_demo else None,
        "min_seconds": s.min_clip_seconds,
        "max_seconds": s.max_clip_seconds,
        "max_clips": s.max_clips,
        "captions": s.burn_captions,
        "max_upload_mb": app.config["MAX_CONTENT_LENGTH"] // (1024 * 1024),
        "clippay": {
            "enabled": s.paypal_enabled,
            "sandbox": (s.paypal_env or "").lower() == "sandbox",
            "currency": s.paypal_currency,
            "base": s.clippay_base,
            "per_minute": s.clippay_per_minute,
            "per_clip": s.clippay_per_clip,
            "min": s.clippay_minimum,
            "max": s.clippay_maximum,
            "webhook_configured": bool(s.paypal_webhook_id),
            "warning": s.paypal_warning(),
            "payouts": s.payouts_enabled,
            "payout_max": s.paypal_payout_max,
        },
    })


_PAY_ON = {"1", "true", "yes", "on"}


def _wants_checkout(form) -> bool:
    """True only when this upload explicitly opts into PayPal checkout."""
    return (form.get("pay") or "").strip().lower() in _PAY_ON


def _try_checkout(job_id: str, priced) -> tuple[dict | None, str | None]:
    """Create a sandbox order, or report why checkout cannot start.

    The reason is the redacted PayPal error. Callers render the clip free
    instead of failing the upload.
    """
    client = paypal.get_client()
    if client is None:
        return None, "PayPal client is not available"
    base = _external_base()
    try:
        order = client.create_order(
            amount=priced.amount,
            currency=priced.currency,
            job_id=job_id,
            description=f"ClipPay: {priced.clip_count} captioned clips",
            return_url=f"{base}/clippay/return?job_id={job_id}",
            cancel_url=f"{base}/clippay/cancel?job_id={job_id}",
        )
    except PayPalError as e:
        return None, str(e)
    return order, None


@app.post("/api/jobs")
def create_job():
    try:
        options = _parse_options(request.form)
        payee = clippay.normalize_payee(request.form.get("payee") or "")
    except (ValueError, KeyError) as e:
        return jsonify({"error": str(e)}), 400

    demo = config.settings.public_demo
    if demo:
        _cleanup_old_demo_jobs()
        if _active_jobs() >= config.settings.demo_max_queued_jobs:
            return jsonify({"error": "The demo is busy right now. Please try again in a few minutes."}), 429

    job_id = uuid.uuid4().hex[:12]
    out_dir = os.path.join(config.settings.output_dir, f"web-{job_id}")
    upload = request.files.get("video")
    url = (request.form.get("url") or "").strip()
    upload_path = None
    if demo and url:
        return jsonify({"error": "The public demo only accepts video files you upload (links are disabled)."}), 400

    if upload and upload.filename:
        name = secure_filename(upload.filename) or "video.mp4"
        if Path(name).suffix.lower() not in pipeline.VIDEO_EXTENSIONS:
            return jsonify({"error": f"Unsupported file type. Use one of: {', '.join(sorted(pipeline.VIDEO_EXTENSIONS))}"}), 400
        upload_dir = os.path.join(config.settings.work_dir, "uploads", job_id)
        os.makedirs(upload_dir, exist_ok=True)
        upload_path = os.path.join(upload_dir, name)
        upload.save(upload_path)
        if demo:
            try:
                pipeline.enforce_demo_duration(pipeline.probe_media_duration(upload_path))
            except pipeline.ClipperError as e:
                shutil.rmtree(upload_dir, ignore_errors=True)
                return jsonify({"error": str(e)}), 400
        source, label = upload_path, name
    elif url:
        if pipeline.extract_youtube_video_id(url) is None:
            return jsonify({"error": "That doesn't look like a YouTube video link."}), 400
        source, label = url, url
    else:
        return jsonify({"error": "Drop a video file or paste a YouTube link first."}), 400

    pay = clippay.fresh_payment(False)
    waiting = False
    # Checkout is opt-in. A normal upload, including the deploy smoke test, renders free.
    if _wants_checkout(request.form) and config.settings.paypal_enabled:
        try:
            duration = _priced_duration(upload_path, request.form)
            cap = options["max_clips"] if options.get("max_clips") is not None else config.settings.max_clips
            priced = clippay.quote_job(config.settings, duration, max_clips=cap)
        except (pipeline.ClipperError, ValueError) as e:
            if upload_path:
                shutil.rmtree(os.path.dirname(upload_path), ignore_errors=True)
            return jsonify({"error": str(e)}), 400
        order, checkout_error = _try_checkout(job_id, priced)
        if checkout_error:
            # Auth, network, and PayPal 5xx (and any other checkout error) must not
            # fail an upload that asked to pay. That job still renders free.
            app.logger.warning(
                "ClipPay checkout failed for job %s; rendering free: %s", job_id, checkout_error,
            )
            pay = clippay.unavailable_payment()
        else:
            pay = clippay.fresh_payment(True)
            pay.update(amount=priced.amount, currency=priced.currency, paypal_order_id=order["id"],
                       approval_url=order["approval_url"], quote=priced.as_dict())
            waiting = True

    job = {
        "id": job_id, "status": "awaiting_payment" if waiting else "queued",
        "stage": "awaiting_payment" if waiting else "queued", "progress": 0.0, "error": None,
        "created_at": time.time(), "source": source, "source_label": label,
        "upload_path": upload_path, "out_dir": out_dir, "options": options,
        "logs": [], "results": [], **pay, **clippay.fresh_payout(payee),
    }
    if pay.get("payment_warning"):
        job["logs"].append({
            "t": time.strftime("%H:%M:%S"), "level": "WARN", "msg": pay["payment_warning"],
        })
    with _jobs_lock:
        _jobs[job_id] = job
    if not waiting:
        _queue.put(job_id)
    return jsonify(_public_job(job)), 202


@app.get("/api/jobs")
def list_jobs():
    with _jobs_lock:
        jobs = sorted(_jobs.values(), key=lambda j: j["created_at"], reverse=True)
    return jsonify([_public_job(j) for j in jobs])


@app.get("/api/jobs/<job_id>")
def get_job(job_id: str):
    job = _jobs.get(job_id)
    if not job:
        abort(404)
    return jsonify(_public_job(job))


@app.get("/api/jobs/<job_id>/files/<path:name>")
def get_file(job_id: str, name: str):
    job = _jobs.get(job_id)
    if not job:
        abort(404)
    match = None
    for result in job["results"]:
        names = {os.path.basename(result[k]) for k in ("video", "sidecar") if result.get(k)}
        if name in names:
            match = result
            break
    if match is None or name != os.path.basename(name):
        abort(404)
    if not clippay.file_is_released(job, match, paypal_enabled=config.settings.paypal_enabled):
        return jsonify({
            "error": "These clips stay watermarked until PayPal confirms the payment with a verified webhook.",
        }), 402
    return send_from_directory(job["out_dir"], name, as_attachment=request.args.get("download") == "1")


def _priced_duration(upload_path: str | None, form) -> float:
    if upload_path:
        return pipeline.probe_media_duration(upload_path)
    raw = (form.get("duration_seconds") or "").strip()
    if not raw:
        raise ValueError(
            "ClipPay needs the video length before checkout. Upload a file, or send duration_seconds for a link."
        )
    try:
        seconds = float(raw)
    except ValueError as e:
        raise ValueError("duration_seconds must be a positive number") from e
    if seconds <= 0:
        raise ValueError("duration_seconds must be a positive number")
    return seconds


def _external_base() -> str:
    configured = config.settings.clippay_public_base_url
    if configured:
        return configured.rstrip("/")
    return request.url_root.rstrip("/")


def _clippay_page(title: str, message: str, *, job_id: str | None = None, status: int = 200):
    href = f"/?job={html.escape(job_id)}" if job_id else "/"
    body = f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><title>{html.escape(title)}</title>
<link rel="stylesheet" href="/static/style.css"></head>
<body><main class="wrap"><section class="card"><h1>{html.escape(title)}</h1>
<p>{html.escape(message)}</p><p><a href="{href}">Back to Clipper</a></p>
</section></main></body></html>"""
    return body, status


@app.post("/api/clippay/quote")
def clippay_quote():
    data = request.get_json(silent=True) or request.form
    try:
        seconds = float(data.get("duration_seconds"))
        max_clips = int(data.get("max_clips") or 0)
        priced = clippay.quote_job(config.settings, seconds, max_clips=max_clips)
    except (TypeError, ValueError) as e:
        return jsonify({"error": str(e) or "duration_seconds is required"}), 400
    body = priced.as_dict()
    body["charge"] = config.settings.paypal_enabled
    return jsonify(body)


@app.get("/api/clippay/jobs")
def clippay_jobs():
    """Flat rows for the AG Grid jobs and payments dashboard."""
    with _jobs_lock:
        jobs = sorted(_jobs.values(), key=lambda j: j["created_at"], reverse=True)
    rows = []
    for job in jobs:
        row = clippay.grid_row(_public_job(job))
        row["source"] = job.get("source_label")
        row["created_at"] = job.get("created_at")
        rows.append(row)
    return jsonify(rows)


def _payout_client():
    """Sandbox PayPal client for creator payouts. None when payouts are off."""
    s = config.settings
    if not s.payouts_enabled:
        return None
    return paypal.PayPalClient(
        client_id=s.paypal_client_id,
        secret=s.paypal_secret,
        webhook_id=s.paypal_webhook_id,
        env="sandbox",
        currency=s.paypal_currency,
        base_url=paypal.SANDBOX_API,
    )


def _watch_payout(job_id: str, batch_id: str) -> None:
    """Poll one sandbox batch and write the batch and item status onto the job."""
    client = _payout_client()
    if client is None or not batch_id:
        return
    try:
        result = client.poll_payout(batch_id)
    except PayPalError:
        with _jobs_lock:
            job = _jobs.get(job_id)
            if job and job.get("payout_batch_id") == batch_id and not job.get("payout_item_status"):
                job["payout_batch_status"] = job.get("payout_batch_status") or "ERROR"
        return
    items = result.get("items") or []
    item = items[0] if items else {}
    with _jobs_lock:
        job = _jobs.get(job_id)
        if not job or job.get("payout_batch_id") != batch_id:
            return
        if result.get("batch_status"):
            job["payout_batch_status"] = result.get("batch_status")
        if item.get("payout_item_id"):
            job["payout_item_id"] = item.get("payout_item_id")
        if item.get("transaction_status"):
            job["payout_item_status"] = item.get("transaction_status")


def _payout_allowlist(settings) -> set[str]:
    return {item.strip().lower() for item in settings.paypal_payout_allowlist if (item or "").strip()}


def _send_payouts(settings, job_ids: list[str]):
    """Validate every selected job, then create one sandbox payout per row."""
    allow = _payout_allowlist(settings)
    if not allow:
        return jsonify({"error": "PAYPAL_PAYOUT_ALLOWLIST is empty.", "rows": [], "errors": []}), 403
    errors = []
    chosen = []
    with _jobs_lock:
        for job_id in job_ids:
            job = _jobs.get(job_id)
            if job is None:
                errors.append({"id": job_id, "error": "unknown job"})
                continue
            payee = (job.get("payee") or "").strip().lower()
            if not payee:
                errors.append({"id": job_id, "error": "job has no clipper payee"})
                continue
            if payee not in allow:
                errors.append({"id": job_id, "error": "payee is not on the payout allowlist"})
                continue
            if clippay.payout_blocked(job):
                errors.append({"id": job_id, "error": "payout already in progress or paid"})
                continue
            chosen.append(job_id)
    if errors:
        blocked_only = all(item["error"] == "payout already in progress or paid" for item in errors)
        code = 409 if blocked_only else 400
        return jsonify({"rows": [], "errors": errors, "error": "No payouts were sent."}), code

    client = _payout_client()
    if client is None:
        return jsonify({"error": "Creator payouts are off.", "rows": [], "errors": []}), 403

    rows = []
    send_errors = []
    paypal_failed = False
    for job_id in chosen:
        with _jobs_lock:
            job = _jobs.get(job_id)
            if job is None or clippay.payout_blocked(job):
                send_errors.append({"id": job_id, "error": "payout already in progress or paid"})
                continue
            payee = (job.get("payee") or "").strip().lower()
            quoted = job.get("amount")
        try:
            amount = clippay.payout_amount(settings, quoted)
        except ValueError as e:
            send_errors.append({"id": job_id, "error": str(e)})
            continue
        batch_key = f"clippay-{job_id}-{uuid.uuid4().hex[:8]}"
        try:
            view = client.create_payout(
                receiver=payee,
                amount=amount,
                currency=settings.paypal_currency,
                sender_batch_id=batch_key,
                note=f"ClipPay job {job_id}",
            )
        except PayPalError as e:
            paypal_failed = True
            send_errors.append({"id": job_id, "error": str(e)})
            continue
        items = view.get("items") or []
        item = items[0] if items else {}
        with _jobs_lock:
            current = _jobs.get(job_id)
            if current is None:
                continue
            current["payout_amount"] = amount
            current["payout_batch_id"] = view.get("payout_batch_id")
            current["payout_batch_status"] = view.get("batch_status")
            current["payout_item_id"] = item.get("payout_item_id")
            current["payout_item_status"] = item.get("transaction_status")
            rows.append(clippay.grid_row(_public_job(current)))
        batch_id = view.get("payout_batch_id")
        if batch_id and not app.config.get("TESTING"):
            threading.Thread(target=_watch_payout, args=(job_id, batch_id), daemon=True).start()

    if not rows and send_errors:
        if paypal_failed:
            code, message = 502, "PayPal did not accept the payout."
        elif all(item["error"] == "payout already in progress or paid" for item in send_errors):
            code, message = 409, "No payouts were sent."
        else:
            code, message = 400, "No payouts were sent."
        return jsonify({"rows": [], "errors": send_errors, "error": message}), code
    return jsonify({"rows": rows, "errors": send_errors})


@app.post("/api/clippay/payouts")
def clippay_payouts():
    """Send sandbox PayPal Payouts for selected jobs. Allowlisted receivers, capped amount."""
    settings = config.settings
    if not settings.payouts_enabled:
        return jsonify({
            "error": "Creator payouts are off. Sandbox keys and PAYPAL_PAYOUT_ALLOWLIST are required.",
            "rows": [], "errors": [],
        }), 403
    data = request.get_json(silent=True) or {}
    raw_ids = data.get("job_ids")
    if not isinstance(raw_ids, list) or not raw_ids:
        return jsonify({"error": "job_ids is required", "rows": [], "errors": []}), 400
    if len(raw_ids) > 10:
        return jsonify({"error": "Select at most 10 jobs.", "rows": [], "errors": []}), 400
    job_ids: list[str] = []
    for item in raw_ids:
        if not isinstance(item, str) or not item.strip():
            return jsonify({"error": "job_ids must be job id strings", "rows": [], "errors": []}), 400
        job_id = item.strip()
        if job_id not in job_ids:
            job_ids.append(job_id)
    if not _payout_lock.acquire(blocking=False):
        return jsonify({"error": "Another payout is already running.", "rows": [], "errors": []}), 409
    try:
        return _send_payouts(settings, job_ids)
    finally:
        _payout_lock.release()


@app.get("/api/clippay/earnings")
def clippay_earnings():
    """One AG Grid row per clipper: quoted earnings and successful sandbox payouts."""
    with _jobs_lock:
        jobs = list(_jobs.values())
    return jsonify(clippay.earnings_rows(jobs))


@app.post("/api/jobs/<job_id>/preview")
def preview_job(job_id: str):
    """Render a watermarked preview before payment. Clean files stay locked."""
    job = _jobs.get(job_id)
    if not job:
        abort(404)
    if not config.settings.paypal_enabled:
        return jsonify({"error": "ClipPay is off, so clips are already rendered without a watermark."}), 400
    if job.get("webhook_verified") and job.get("payment_status") == "paid":
        _ensure_clean_render(job)
        return jsonify(_public_job(job))
    if job.get("status") in {"queued", "running"}:
        return jsonify({"error": "This job is already rendering."}), 409
    job["render_watermark"] = True
    job.update(status="queued", stage="queued", progress=0.0, error=None)
    _queue.put(job_id)
    return jsonify(_public_job(job)), 202


@app.get("/clippay/return")
def clippay_return():
    job_id = (request.args.get("job_id") or "").strip()
    job = _jobs.get(job_id)
    if not job:
        return _clippay_page("Job not found", "That ClipPay job is no longer on this server.", status=404)
    token = (request.args.get("token") or "").strip()
    if token and job.get("paypal_order_id") and token != job["paypal_order_id"]:
        return _clippay_page("Order mismatch", "The PayPal return did not match this job.", job_id=job_id, status=400)
    try:
        _capture_job(job)
    except PayPalError as e:
        return _clippay_page("Capture failed", str(e), job_id=job_id, status=502)
    if job.get("webhook_verified"):
        message = "Payment confirmed. Your clips are being released without a watermark."
    else:
        message = ("PayPal captured the payment. Clean clips stay locked until a verified "
                   "PayPal webhook arrives. A watermarked preview is available from the Clipper page.")
    return _clippay_page("Payment received", message, job_id=job_id)


@app.get("/clippay/cancel")
def clippay_cancel():
    job_id = (request.args.get("job_id") or "").strip()
    job = _jobs.get(job_id)
    if job and job.get("payment_status") == "awaiting_payment":
        job["payment_status"] = "cancelled"
        job.update(status="cancelled", stage="cancelled", error="PayPal checkout was cancelled.")
    return _clippay_page("Payment cancelled", "No charge was made. You can start the job again from the Clipper page.",
                         job_id=job_id or None)


@app.post("/api/clippay/webhook")
def clippay_webhook():
    if not config.settings.paypal_enabled:
        return jsonify({"error": "ClipPay is off"}), 404
    client = paypal.get_client()
    if client is None:
        return jsonify({"error": "ClipPay is off"}), 404
    raw = request.get_data() or b""
    try:
        event = client.verify_webhook(request.headers, raw)
    except PayPalVerifyError as e:
        return jsonify({"error": str(e)}), 400
    facts = clippay.event_facts(event)
    with _jobs_lock:
        job = clippay.find_job(list(_jobs.values()), facts)
    if job is None:
        return jsonify({"ok": True, "action": "ignored", "reason": "unknown_job"})
    if facts["event_type"] in clippay.CAPTURE_EVENTS:
        try:
            _capture_job(job)
        except PayPalError as e:
            return jsonify({"ok": False, "action": "capture_failed", "error": str(e)}), 500
        return jsonify({"ok": True, "action": "captured"})
    result = clippay.apply_verified_event(job, event)
    if result["action"] in {"paid", "already_paid"}:
        _ensure_clean_render(job)
    return jsonify(result)


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Open Source Clipper web UI")
    # Hosting platforms (Railway, etc.) inject PORT and need a public bind address.
    hosted = bool(os.environ.get("PORT"))
    parser.add_argument("--host", default=os.environ.get("CLIPPER_WEB_HOST", "0.0.0.0" if hosted else "127.0.0.1"))
    parser.add_argument("--port", type=int,
                        default=int(os.environ.get("PORT") or os.environ.get("CLIPPER_WEB_PORT", "8765")))
    parser.add_argument("--no-browser", action="store_true", help="don't open a browser tab")
    args = parser.parse_args(argv)

    # As PID 1 in a container, Python ignores SIGTERM unless a handler is installed;
    # exit promptly so Railway/Docker redeploys don't wait for SIGKILL.
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    url = f"http://{'127.0.0.1' if args.host in ('0.0.0.0', '::') else args.host}:{args.port}"
    print(f"\n  Open Source Clipper is running at {url}", flush=True)
    print(f"  MCP server (Streamable HTTP): {url}/mcp", flush=True)
    print(f"  Simulated Alexa+: {url}/alexa", flush=True)
    if config.settings.paypal_enabled:
        hook = "webhook id set" if config.settings.paypal_webhook_id else "PAYPAL_WEBHOOK_ID missing; clips will not unlock"
        print(f"  ClipPay: PayPal sandbox checkout is on ({hook}).", flush=True)
    elif config.settings.paypal_warning():
        print(f"  ClipPay: {config.settings.paypal_warning()}", flush=True)
    print("  Press Ctrl+C to stop.\n", flush=True)
    if not args.no_browser:
        threading.Timer(1.0, lambda: webbrowser.open(url)).start()
    import uvicorn

    from web.asgi import create_asgi
    uvicorn.run(create_asgi(), host=args.host, port=args.port, log_level="info")


if __name__ == "__main__":
    main()

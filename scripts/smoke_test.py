#!/usr/bin/env python3
"""Post-deploy smoke test for a running Clipper web server (stdlib only).

Checks /healthz and /api/config (public-demo guards on: no URL input, no Ollama),
confirms URL jobs are refused, then optionally uploads the synthetic sample video
and waits for clips on the default free path. That upload does not send pay=true.

``--paypal`` is a separate opt-in check: one upload with pay=true, and it passes
when PayPal returns a sandbox order id. It does not approve the order or wait
for clips.

Usage:
    python scripts/smoke_test.py https://<service>.up.railway.app [--full] [--timeout 600]
    python scripts/smoke_test.py https://<service>.up.railway.app --paypal
Exit code 0 = healthy.
"""
from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SAMPLE = ROOT / "tests" / "fixtures" / "sample_talk.mp4"


def free_clip_error(job: dict) -> str | None:
    """None when this default upload did not start PayPal checkout."""
    status = job.get("payment_status") or "not_required"
    if status != "not_required":
        return (
            f"payment_status={status!r}; the default upload must be free "
            "(PayPal checkout is opt-in with pay=true)"
        )
    if job.get("approval_url") or job.get("paypal_order_id"):
        return "a PayPal order was created; the default upload must not start checkout"
    return None


def paypal_order_error(job: dict) -> str | None:
    """None when PayPal created a sandbox order. Approval is not required."""
    if job.get("payment_status") != "awaiting_payment":
        return (
            f"payment_status={job.get('payment_status')!r}; expected awaiting_payment "
            "after pay=true"
        )
    if not job.get("paypal_order_id"):
        return "paypal_order_id missing; sandbox order was not created"
    if not str(job.get("approval_url") or "").startswith("https://"):
        return "approval_url missing; sandbox order was not created"
    return None


def _req(url: str, data: bytes | None = None, headers: dict | None = None, timeout: float = 30):
    req = urllib.request.Request(url, data=data, headers=headers or {}, method="POST" if data else "GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


def _get_json(url: str, retries: int = 1, delay: float = 10):
    last = None
    for attempt in range(retries):
        try:
            status, body = _req(url)
            if status == 200:
                return json.loads(body)
            last = f"HTTP {status}"
        except (urllib.error.URLError, TimeoutError) as e:
            last = str(e)
        if attempt < retries - 1:
            time.sleep(delay)
    raise SystemExit(f"FAIL {url}: {last}")


def _multipart(fields: dict, file_field: str, path: Path) -> tuple[bytes, str]:
    boundary = uuid.uuid4().hex
    parts = []
    for k, v in fields.items():
        parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode())
    parts.append((f'--{boundary}\r\nContent-Disposition: form-data; name="{file_field}"; '
                  f'filename="{path.name}"\r\nContent-Type: video/mp4\r\n\r\n').encode() + path.read_bytes() + b"\r\n")
    parts.append(f"--{boundary}--\r\n".encode())
    return b"".join(parts), f"multipart/form-data; boundary={boundary}"


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("base_url")
    ap.add_argument("--full", action="store_true", help="also upload the sample video and wait for clips")
    ap.add_argument("--paypal", action="store_true",
                    help="opt-in: create one sandbox order (pay=true) and stop before approval")
    ap.add_argument("--timeout", type=float, default=600)
    ap.add_argument("--expect-demo", action=argparse.BooleanOptionalAction, default=True)
    args = ap.parse_args()
    base = args.base_url.rstrip("/")

    health = _get_json(f"{base}/healthz", retries=12)
    print("healthz:", health)
    assert health.get("ok") and health.get("ffmpeg"), "server unhealthy or ffmpeg missing"

    cfg = _get_json(f"{base}/api/config")
    print("config: provider=%s public_demo=%s allow_url=%s" % (cfg["provider"], cfg["public_demo"], cfg["allow_url"]))
    if args.expect_demo:
        assert cfg["public_demo"] is True, "PUBLIC_DEMO is not on"
        assert cfg["allow_url"] is False and cfg["providers"]["ollama"] is False, "demo guards are off"
        status, body = _req(f"{base}/api/jobs", data=b"url=https%3A%2F%2Fyoutu.be%2Fabcdefghijk",
                            headers={"Content-Type": "application/x-www-form-urlencoded"})
        assert status == 400, f"URL job should be refused, got {status}: {body[:200]!r}"
        print("url input refused: OK")

    if args.full:
        body, ctype = _multipart({"min_seconds": "10", "max_seconds": "20", "whisper_model": "tiny"}, "video", SAMPLE)
        status, resp = _req(f"{base}/api/jobs", data=body, headers={"Content-Type": ctype}, timeout=120)
        assert status == 202, f"upload failed: HTTP {status} {resp[:300]!r}"
        job = json.loads(resp)
        print(f"upload: payment={job.get('payment_status')} status={job.get('status')}")
        free_error = free_clip_error(job)
        if free_error:
            raise SystemExit(f"FAIL free path: {free_error}")
        deadline = time.time() + args.timeout
        while job["status"] not in ("done", "error"):
            if time.time() > deadline:
                raise SystemExit(f"FAIL job {job['id']} timed out at stage {job['stage']}")
            time.sleep(5)
            job = _get_json(f"{base}/api/jobs/{job['id']}")
            print(f"  {job['stage']:<10} {job['progress']:.0%} payment={job.get('payment_status')}")
        assert job["status"] == "done", f"job failed: {job.get('error')}"
        free_error = free_clip_error(job)
        if free_error:
            raise SystemExit(f"FAIL free path: {free_error}")
        assert job["results"], "job produced no clips"
        assert job["results"][0].get("video_url"), "free clip has no download url"
        status, clip = _req(base + job["results"][0]["video_url"], timeout=60)
        assert status == 200 and len(clip) > 10_000, "clip download failed"
        print(f"end-to-end: {len(job['results'])} clip(s), first is {len(clip) // 1024} KB: OK")

    if args.paypal:
        body, ctype = _multipart({"pay": "true", "whisper_model": "tiny"}, "video", SAMPLE)
        status, resp = _req(f"{base}/api/jobs", data=body, headers={"Content-Type": ctype}, timeout=120)
        assert status == 202, f"paid upload failed: HTTP {status} {resp[:300]!r}"
        paid = json.loads(resp)
        order_error = paypal_order_error(paid)
        if order_error:
            raise SystemExit(f"FAIL paypal order: {order_error}")
        print(f"sandbox order created: {paid['paypal_order_id']} (not approved)")

    print("SMOKE TEST PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())

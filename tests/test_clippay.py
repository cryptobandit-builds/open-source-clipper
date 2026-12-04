"""ClipPay web flow: quote, sandbox order, webhook gate, watermark, refund, AG Grid rows.

PayPal is mocked. The signature check uses the committed fixture (no network).
"""
import io
import json
from pathlib import Path

import pytest

pytest.importorskip("flask")

from clipper import clippay, config, paypal, pipeline  # noqa: E402
from clipper.paypal import PayPalError  # noqa: E402
from web import server  # noqa: E402

FIX = Path(__file__).resolve().parent / "fixtures" / "paypal"


@pytest.fixture
def client():
    server.app.config["TESTING"] = True
    server._jobs.clear()
    paypal.reset_client()
    yield server.app.test_client()
    server._jobs.clear()
    paypal.reset_client()


def _enable():
    pipeline.configure(config.settings.update(
        paypal_client_id="client-id",
        paypal_secret="super-secret-value",
        paypal_webhook_id="WH-CLIPPAY-TEST",
        paypal_env="sandbox",
        clippay_flag="on",
    ))


class StubPayPal:
    def __init__(self):
        self.created = []
        self.captures = []
        self.refunds = []
        self.webhook_id = "WH-CLIPPAY-TEST"

    def create_order(self, **kwargs):
        self.created.append(kwargs)
        return {
            "id": "ORDER-1",
            "status": "PAYER_ACTION_REQUIRED",
            "approval_url": "https://www.sandbox.paypal.com/checkoutnow?token=ORDER-1",
        }

    def capture_order(self, order_id):
        self.captures.append(order_id)
        return {"order_id": order_id, "capture_id": "CAP-1", "status": "COMPLETED",
                "amount": "3.50", "currency": "USD"}

    def refund_capture(self, capture_id, **kwargs):
        self.refunds.append({"capture_id": capture_id, **kwargs})
        return {"id": "REF-1", "status": "COMPLETED"}

    def verify_webhook(self, headers, raw_body):
        return paypal.PayPalClient(
            client_id="client-id", secret="x", webhook_id=self.webhook_id,
            fetch_cert=lambda url: (FIX / "cert.pem").read_bytes(),
        ).verify_webhook(headers, raw_body)


def test_clippay_off_by_default(client):
    data = client.get("/api/config").get_json()
    assert data["clippay"]["enabled"] is False
    assert client.get("/healthz").get_json()["clippay"] is False
    page = client.get("/").data
    assert b"ag-grid-community@32.3.3" in page
    assert b"jobs-grid" in page
    assert b"ag-grid-enterprise" not in page
    quote = client.post("/api/clippay/quote", json={"duration_seconds": 90}).get_json()
    assert quote["amount"] == "3.50" and quote["charge"] is False


def test_flags(monkeypatch):
    off = config.Settings()
    assert off.paypal_enabled is False
    on = config.Settings(paypal_client_id="id", paypal_secret="sec", paypal_env="sandbox")
    assert on.paypal_enabled is True
    forced = config.Settings(paypal_client_id="id", paypal_secret="sec", clippay_flag="off")
    assert forced.paypal_enabled is False
    live = config.Settings(paypal_client_id="id", paypal_secret="sec", paypal_env="live")
    assert live.paypal_enabled is False
    assert "sandbox" in (live.paypal_warning() or "")
    missing = config.Settings(clippay_flag="on")
    assert missing.paypal_enabled is False
    assert paypal.get_client(missing) is None


def test_upload_is_free_until_pay_is_set(client, monkeypatch):
    """ClipPay can be on and the default upload still renders without calling PayPal."""
    _enable()
    stub = StubPayPal()
    monkeypatch.setattr(paypal, "get_client", lambda *a, **k: stub)
    monkeypatch.setattr(pipeline, "probe_media_duration", lambda path: 90.0)
    queued = []
    monkeypatch.setattr(server._queue, "put", queued.append)
    for pay in (None, "false", "0"):
        data = {"video": (io.BytesIO(b"x"), "talk.mp4")}
        if pay is not None:
            data["pay"] = pay
        response = client.post("/api/jobs", data=data, content_type="multipart/form-data")
        assert response.status_code == 202
        job = response.get_json()
        assert job["status"] == "queued"
        assert job["payment_status"] == "not_required"
        assert job["paypal_order_id"] is None
        assert job["approval_url"] is None
        assert job["amount"] is None
        assert queued[-1] == job["id"]
    assert len(queued) == 3
    assert stub.created == []
    page = client.get("/").data
    assert b'id="pay"' in page
    assert b"Pay with PayPal (sandbox)" in page


def test_upload_is_not_queued_until_paid(client, monkeypatch):
    _enable()
    stub = StubPayPal()
    monkeypatch.setattr(paypal, "get_client", lambda *a, **k: stub)
    monkeypatch.setattr(pipeline, "probe_media_duration", lambda path: 90.0)
    queued = []
    monkeypatch.setattr(server._queue, "put", queued.append)
    response = client.post("/api/jobs", data={"video": (io.BytesIO(b"x"), "talk.mp4"), "pay": "true"},
                           content_type="multipart/form-data")
    assert response.status_code == 202
    job = response.get_json()
    assert job["status"] == "awaiting_payment"
    assert job["amount"] == "3.50"
    assert job["paypal_order_id"] == "ORDER-1"
    assert job["approval_url"].startswith("https://www.sandbox.paypal.com/")
    assert queued == []
    assert stub.created[0]["amount"] == "3.50"
    assert "super-secret-value" not in json.dumps(stub.created)
    rows = client.get("/api/clippay/jobs").get_json()
    assert rows[0]["paypal_order_id"] == "ORDER-1"
    assert rows[0]["amount"] == "3.50"
    assert rows[0]["status"] == "awaiting_payment"
    assert "approval_url" not in rows[0]


def test_youtube_quote_needs_duration(client, monkeypatch):
    _enable()
    monkeypatch.setattr(paypal, "get_client", lambda *a, **k: StubPayPal())
    response = client.post("/api/jobs", data={"url": "https://youtu.be/abcdefghijk", "pay": "on"})
    assert response.status_code == 400
    assert "duration" in response.get_json()["error"]


def test_webhook_releases_and_clean_download_waits(client, monkeypatch, tmp_path):
    _enable()
    raw = (FIX / "body.json").read_bytes()
    meta = json.loads((FIX / "meta.json").read_text())
    sig = (FIX / "signature.b64").read_text().strip()
    stub = StubPayPal()
    monkeypatch.setattr(paypal, "get_client", lambda *a, **k: stub)
    queued = []
    monkeypatch.setattr(server._queue, "put", queued.append)
    out = tmp_path / "out"
    out.mkdir()
    (out / "clip.mp4").write_bytes(b"preview-bytes")
    (out / "clip.json").write_bytes(b"{}")
    job = {
        "id": "job-fixed", "status": "awaiting_payment", "stage": "awaiting_payment", "progress": 0.0,
        "error": None, "created_at": 1.0, "source_label": "talk.mp4", "source": "talk.mp4",
        "upload_path": None, "out_dir": str(out), "options": {}, "logs": [],
        "results": [{
            "title": "Preview", "description": "d", "hashtags": ["#a"], "start": 0, "end": 30,
            "video": str(out / "clip.mp4"), "sidecar": str(out / "clip.json"), "watermarked": True,
        }],
        "payment_status": "awaiting_payment", "amount": "3.50", "currency": "USD",
        "paypal_order_id": "ORDER-1", "approval_url": "https://www.sandbox.paypal.com/checkoutnow?token=ORDER-1",
        "paypal_capture_id": None, "webhook_verified": False, "released": False, "render_watermark": True,
        "quote": None,
    }
    server._jobs[job["id"]] = job
    # Watermarked preview is downloadable before payment.
    assert client.get("/api/jobs/job-fixed/files/clip.mp4").status_code == 200
    # A clean file planted beside it is not.
    (out / "clean.mp4").write_bytes(b"clean")
    job["results"].append({
        "title": "Clean", "description": "d", "hashtags": ["#a"], "start": 0, "end": 30,
        "video": str(out / "clean.mp4"), "sidecar": str(out / "clip.json"), "watermarked": False,
    })
    locked = client.get("/api/jobs/job-fixed/files/clean.mp4")
    assert locked.status_code == 402
    headers = {
        "PAYPAL-TRANSMISSION-ID": meta["transmission_id"],
        "PAYPAL-TRANSMISSION-TIME": meta["transmission_time"],
        "PAYPAL-TRANSMISSION-SIG": sig,
        "PAYPAL-CERT-URL": meta["cert_url"],
        "PAYPAL-AUTH-ALGO": "SHA256withRSA",
    }
    bad = client.post("/api/clippay/webhook", data=raw, headers={**headers, "PAYPAL-TRANSMISSION-SIG": "aaaa"})
    assert bad.status_code == 400
    assert job["webhook_verified"] is False
    ok = client.post("/api/clippay/webhook", data=raw, headers=headers)
    assert ok.status_code == 200
    body = ok.get_json()
    assert body["action"] == "paid"
    assert job["webhook_verified"] is True
    assert job["paypal_capture_id"] == "CAP-1"
    assert job["payment_status"] == "paid"
    assert queued == ["job-fixed"]
    assert client.get("/api/jobs/job-fixed/files/clean.mp4").status_code == 200
    # Same signed event does not queue a second render once the clean file is the latest... 
    # status is still awaiting_payment until the worker runs, so a repeat may queue again
    # only when a clean render is not already queued. The first call queued it.
    job["status"] = "queued"
    job["render_watermark"] = False
    again = client.post("/api/clippay/webhook", data=raw, headers=headers)
    assert again.get_json()["action"] == "already_paid"
    assert queued == ["job-fixed"]


def test_unsigned_webhook_rejected_when_clippay_off(client):
    assert client.post("/api/clippay/webhook", data=b"{}").status_code == 404


def test_amount_mismatch_does_not_release(client, monkeypatch):
    _enable()
    monkeypatch.setattr(paypal, "get_client", lambda *a, **k: StubPayPal())
    raw = (FIX / "body.json").read_bytes()
    meta = json.loads((FIX / "meta.json").read_text())
    server._jobs["job-fixed"] = {
        "id": "job-fixed", "status": "awaiting_payment", "stage": "awaiting_payment", "progress": 0,
        "error": None, "created_at": 1, "source_label": "t", "logs": [], "results": [],
        "payment_status": "awaiting_payment", "amount": "9.99", "currency": "USD",
        "paypal_order_id": "ORDER-1", "webhook_verified": False, "paypal_capture_id": None,
        "render_watermark": False,
    }
    headers = {
        "PAYPAL-TRANSMISSION-ID": meta["transmission_id"],
        "PAYPAL-TRANSMISSION-TIME": meta["transmission_time"],
        "PAYPAL-TRANSMISSION-SIG": (FIX / "signature.b64").read_text().strip(),
        "PAYPAL-CERT-URL": meta["cert_url"],
        "PAYPAL-AUTH-ALGO": "SHA256withRSA",
    }
    response = client.post("/api/clippay/webhook", data=raw, headers=headers)
    assert response.status_code == 200
    assert response.get_json()["reason"] == "amount"
    assert server._jobs["job-fixed"]["webhook_verified"] is False


def test_failed_clean_render_refunds_and_preview_failure_does_not(client, monkeypatch):
    _enable()
    stub = StubPayPal()
    monkeypatch.setattr(paypal, "get_client", lambda *a, **k: stub)

    def boom(*_a, **_k):
        raise RuntimeError("ffmpeg failed")

    monkeypatch.setattr(pipeline, "run_full_pipeline", boom)
    paid = {
        "id": "paid", "status": "queued", "stage": "queued", "progress": 0, "error": None,
        "created_at": 1, "source": "talk.mp4", "source_label": "talk.mp4", "upload_path": None,
        "out_dir": "/tmp/unused", "options": {}, "logs": [], "results": [],
        "payment_status": "paid", "amount": "3.50", "currency": "USD", "paypal_order_id": "ORDER-1",
        "paypal_capture_id": "CAP-1", "webhook_verified": True, "released": False, "render_watermark": False,
    }
    server._run_job(paid)
    assert paid["status"] == "error"
    assert paid["payment_status"] == "refunded"
    assert stub.refunds and stub.refunds[0]["capture_id"] == "CAP-1"
    assert stub.refunds[0]["amount"] == "3.50"

    preview = dict(paid, id="preview", payment_status="awaiting_payment", paypal_capture_id=None,
                   webhook_verified=False, render_watermark=True)
    stub.refunds.clear()
    server._run_job(preview)
    assert preview["status"] == "error"
    assert stub.refunds == []
    assert preview["payment_status"] == "awaiting_payment"


def test_preview_keeps_the_upload_for_a_later_clean_render(client, monkeypatch, tmp_path):
    _enable()
    monkeypatch.setattr(paypal, "get_client", lambda *a, **k: StubPayPal())

    def fake_pipeline(*_a, **_k):
        return [{"title": "t", "description": "d", "hashtags": ["#a"], "start": 0, "end": 30,
                 "video": str(tmp_path / "clip.mp4"), "sidecar": str(tmp_path / "clip.json")}]

    monkeypatch.setattr(pipeline, "run_full_pipeline", fake_pipeline)
    upload = tmp_path / "uploads" / "talk.mp4"
    upload.parent.mkdir()
    upload.write_bytes(b"video")
    job = {
        "id": "prev", "status": "queued", "stage": "queued", "progress": 0, "error": None,
        "created_at": 1, "source": str(upload), "source_label": "talk.mp4", "upload_path": str(upload),
        "out_dir": str(tmp_path), "options": {}, "logs": [], "results": [],
        "payment_status": "awaiting_payment", "amount": "3.50", "currency": "USD",
        "paypal_order_id": "ORDER-1", "paypal_capture_id": None, "webhook_verified": False,
        "released": False, "render_watermark": True,
    }
    server._run_job(job)
    assert job["status"] == "preview_ready"
    assert job["results"][0]["watermarked"] is True
    assert upload.is_file()


def test_return_captures_but_does_not_mark_webhook_verified(client, monkeypatch):
    _enable()
    stub = StubPayPal()
    monkeypatch.setattr(paypal, "get_client", lambda *a, **k: stub)
    server._jobs["job-1"] = {
        "id": "job-1", "status": "awaiting_payment", "stage": "awaiting_payment", "progress": 0,
        "error": None, "created_at": 1, "source_label": "t", "logs": [], "results": [],
        "payment_status": "awaiting_payment", "amount": "3.50", "currency": "USD",
        "paypal_order_id": "ORDER-1", "webhook_verified": False, "paypal_capture_id": None,
        "render_watermark": False,
    }
    page = client.get("/clippay/return?job_id=job-1&token=ORDER-1")
    assert page.status_code == 200
    assert b"webhook" in page.data
    assert stub.captures == ["ORDER-1"]
    assert server._jobs["job-1"]["payment_status"] == "captured"
    assert server._jobs["job-1"]["webhook_verified"] is False
    assert server._jobs["job-1"]["status"] == "awaiting_payment"


@pytest.mark.parametrize("message", [
    "PayPal POST /v1/oauth2/token failed (401)",
    "PayPal POST /v2/checkout/orders failed (502)",
    "PayPal POST /v1/oauth2/token failed (network)",
])
def test_checkout_failure_renders_free(client, monkeypatch, caplog, message, tmp_path):
    """Auth, network, and PayPal 5xx must not 502 the upload. The clip renders free."""
    import logging

    _enable()

    class Boom(StubPayPal):
        def create_order(self, **kwargs):
            raise PayPalError(message)

    monkeypatch.setattr(paypal, "get_client", lambda *a, **k: Boom())
    monkeypatch.setattr(pipeline, "probe_media_duration", lambda path: 90.0)
    queued = []
    monkeypatch.setattr(server._queue, "put", queued.append)
    with caplog.at_level(logging.WARNING, logger="web.server"):
        response = client.post("/api/jobs", data={"video": (io.BytesIO(b"x"), "talk.mp4"), "pay": "true"},
                               content_type="multipart/form-data")
    assert response.status_code == 202
    body = response.get_json()
    assert body["status"] == "queued"
    assert body["payment_status"] == "unavailable"
    assert body["approval_url"] is None
    assert body["paypal_order_id"] is None
    assert "processing free" in body["payment_warning"]
    assert any(line["level"] == "WARN" and "processing free" in line["msg"] for line in body["logs"])
    assert queued == [body["id"]]
    assert message in caplog.text
    text = response.get_data(as_text=True)
    assert "super-secret" not in text
    page = client.get("/").data
    assert b'id="payment-note"' in page
    stored = server._jobs[body["id"]]
    out = tmp_path / "rendered"
    out.mkdir()
    (out / "clip.mp4").write_bytes(b"free-clip-bytes")
    stored["out_dir"] = str(out)
    stored["status"] = "done"
    stored["results"] = [{
        "title": "Free", "description": "d", "hashtags": ["#a"], "start": 0, "end": 12,
        "video": str(out / "clip.mp4"), "sidecar": None, "watermarked": False,
    }]
    follow = client.get(f"/api/jobs/{body['id']}").get_json()
    assert follow["results"][0]["locked"] is False
    assert follow["results"][0]["video_url"]
    assert client.get(f"/api/jobs/{body['id']}/files/clip.mp4").status_code == 200
    assert clippay.file_is_released(
        {"payment_status": "unavailable", "webhook_verified": False},
        {"watermarked": False}, paypal_enabled=True,
    ) is True


def test_watermark_filter_is_opt_in_and_safe():
    plain = pipeline.build_video_filter(1920, 1080, captions_basename="cap.ass", watermark="")
    assert plain == (
        "scale=1920:1080:force_original_aspect_ratio=decrease,pad=1920:1080:(ow-iw)/2:(oh-ih)/2,"
        "drawbox=x=0:y=ih*0.78:w=iw:h=ih*0.22:color=black@0.45:t=fill,subtitles=cap.ass"
    )
    marked = pipeline.build_video_filter(1920, 1080, watermark="CLIPPAY PREVIEW")
    assert "drawtext=text='CLIPPAY PREVIEW'" in marked
    injected = pipeline.build_video_filter(1920, 1080, watermark="CLIPPAY';drawbox=1")
    assert "drawbox=1" not in injected
    assert "drawtext=text='CLIPPAY drawbox 1'" in injected or "drawtext=text='CLIPPAYdrawbox1'" in injected


def test_event_facts_and_refund_rules():
    event = json.loads((FIX / "body.json").read_text())
    facts = clippay.event_facts(event)
    assert facts["order_id"] == "ORDER-1"
    assert facts["capture_id"] == "CAP-1"
    assert facts["custom_id"] == "job-fixed"
    job = {"id": "job-fixed", "paypal_order_id": "ORDER-1", "amount": "3.50", "currency": "USD",
           "payment_status": "awaiting_payment", "webhook_verified": False}
    assert clippay.apply_verified_event(job, event)["action"] == "paid"
    assert clippay.should_refund(job, watermarked_run=False) is True
    assert clippay.should_refund(job, watermarked_run=True) is False
    assert clippay.file_is_released(job, {"watermarked": False}, paypal_enabled=True) is True
    assert clippay.file_is_released(
        {"webhook_verified": False, "payment_status": "awaiting_payment"},
        {"watermarked": False}, paypal_enabled=True,
    ) is False
    assert clippay.file_is_released(
        {"webhook_verified": False}, {"watermarked": False}, paypal_enabled=False,
    ) is True

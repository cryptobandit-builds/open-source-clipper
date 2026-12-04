"""Pay clippers: sandbox payouts from the jobs grid, capped and allowlisted.

PayPal is stubbed. Nothing here opens a socket.
"""
import io
import json

import pytest

pytest.importorskip("flask")

from clipper import clippay, config, pipeline  # noqa: E402
from clipper.paypal import PayPalError  # noqa: E402
from web import server  # noqa: E402

SECRET = "super-secret-value"
PAYEE = "clipper@sandbox.example"


@pytest.fixture
def client():
    server.app.config["TESTING"] = True
    server._jobs.clear()
    if server._payout_lock.locked():
        server._payout_lock.release()
    yield server.app.test_client()
    server._jobs.clear()
    if server._payout_lock.locked():
        server._payout_lock.release()


def _enable(allow=None, cap="1.00", env="sandbox"):
    pipeline.configure(config.settings.update(
        paypal_client_id="client-id",
        paypal_secret=SECRET,
        paypal_env=env,
        paypal_currency="USD",
        paypal_payout_allowlist=list(allow if allow is not None else [PAYEE]),
        paypal_payout_max=cap,
        clippay_flag="off",
    ))


class StubPayouts:
    def __init__(self, *, fail=False):
        self.calls = []
        self.polled = []
        self.fail = fail

    def create_payout(self, **kwargs):
        self.calls.append(kwargs)
        if self.fail:
            raise PayPalError("PayPal POST /v1/payments/payouts failed (400) name=INVALID")
        return {
            "payout_batch_id": "BATCH1",
            "batch_status": "PENDING",
            "items": [{"payout_item_id": "ITEM1", "transaction_status": "PENDING"}],
        }

    def poll_payout(self, batch_id, **kwargs):
        self.polled.append(batch_id)
        return {
            "payout_batch_id": batch_id,
            "batch_status": "SUCCESS",
            "items": [{"payout_item_id": "ITEM1", "transaction_status": "SUCCESS"}],
        }


def _seed(job_id="job1", payee=PAYEE, amount="3.50", **extra):
    job = {
        "id": job_id, "status": "done", "stage": "done", "progress": 1.0, "error": None,
        "created_at": 10.0, "source_label": "talk.mp4", "source": "talk.mp4",
        "upload_path": None, "out_dir": "/tmp/out", "options": {}, "logs": [], "results": [],
        "payment_status": "not_required", "amount": amount, "currency": "USD",
        "paypal_order_id": None, "approval_url": None, "paypal_capture_id": None,
        "webhook_verified": False, "released": True, "render_watermark": False, "quote": None,
        **clippay.fresh_payout(payee),
    }
    job.update(extra)
    server._jobs[job_id] = job
    return job


def test_payout_amount_is_capped():
    settings = config.Settings(paypal_payout_max="1.00")
    assert clippay.payout_amount(settings, "3.50") == "1.00"
    assert clippay.payout_amount(settings, "0.40") == "0.40"
    assert clippay.payout_amount(settings, None) == "0.01"


def test_normalize_payee():
    assert clippay.normalize_payee("  A@B.com ") == "a@b.com"
    assert clippay.normalize_payee("  ") == ""
    with pytest.raises(ValueError):
        clippay.normalize_payee("not-an-email")


def test_payouts_require_sandbox_allowlist_and_cap():
    bare = config.Settings(paypal_client_id="id", paypal_secret="sec", paypal_env="sandbox")
    assert bare.payouts_enabled is False
    live = config.Settings(
        paypal_client_id="id", paypal_secret="sec", paypal_env="live",
        paypal_payout_allowlist=["a@b.co"],
    )
    assert live.payouts_enabled is False
    ready = config.Settings(
        paypal_client_id="id", paypal_secret="sec", paypal_env="sandbox",
        paypal_payout_allowlist=["a@b.co"], paypal_payout_max="1.00",
    )
    assert ready.payouts_enabled is True


def test_public_demo_clamps_payout_cap_and_drops_live_keys():
    clamped = config.Settings(
        public_demo=True, paypal_env="sandbox", paypal_client_id="id", paypal_secret="sec",
        paypal_payout_max="25.00", paypal_payout_allowlist=["A@B.com"],
    ).apply_public_demo()
    assert clamped.paypal_payout_max == "1.00"
    assert clamped.paypal_payout_allowlist == ["a@b.com"]
    assert clamped.payouts_enabled is True
    dropped = config.Settings(
        public_demo=True, paypal_env="live", paypal_client_id="id", paypal_secret="live-secret",
        paypal_payout_max="25.00", paypal_payout_allowlist=["a@b.com"],
    ).apply_public_demo()
    assert dropped.paypal_secret == ""
    assert dropped.paypal_client_id == ""
    assert dropped.payouts_enabled is False
    assert dropped.paypal_payout_max == "1.00"


def test_from_env_reads_allowlist(monkeypatch):
    monkeypatch.setenv("PUBLIC_DEMO", "0")
    monkeypatch.setenv("PAYPAL_CLIENT_ID", "cid")
    monkeypatch.setenv("PAYPAL_CLIENT_SECRET", "csec")
    monkeypatch.setenv("PAYPAL_ENV", "sandbox")
    monkeypatch.setenv("PAYPAL_PAYOUT_ALLOWLIST", "A@B.com, c@d.com")
    monkeypatch.setenv("PAYPAL_PAYOUT_MAX", "0.40")
    settings = config.Settings.from_env()
    assert settings.paypal_payout_allowlist == ["a@b.com", "c@d.com"]
    assert settings.paypal_payout_max == "0.40"
    assert settings.payouts_enabled is True


def test_page_has_pay_clippers_controls(client):
    page = client.get("/").data
    assert b'id="pay-clippers"' in page
    assert b'id="view-earnings"' in page
    assert b'id="payee"' in page
    data = client.get("/api/config").get_json()
    assert data["clippay"]["payouts"] is False
    assert "allowlist" not in json.dumps(data)
    assert SECRET not in json.dumps(data)


def test_invalid_payee_is_rejected_before_the_job_starts(client):
    response = client.post(
        "/api/jobs",
        data={"video": (io.BytesIO(b"x"), "talk.mp4"), "payee": "nope"},
        content_type="multipart/form-data",
    )
    assert response.status_code == 400
    assert server._jobs == {}


def test_job_stores_payee(client, monkeypatch):
    monkeypatch.setattr(server._queue, "put", lambda _job_id: None)
    response = client.post(
        "/api/jobs",
        data={"video": (io.BytesIO(b"x"), "talk.mp4"), "payee": "Clipper@Sandbox.example"},
        content_type="multipart/form-data",
    )
    assert response.status_code == 202
    assert response.get_json()["payee"] == PAYEE


def test_payouts_off_does_not_call_paypal(client, monkeypatch):
    called = []
    monkeypatch.setattr(server, "_payout_client", lambda: called.append("x") or None)
    _seed()
    response = client.post("/api/clippay/payouts", json={"job_ids": ["job1"]})
    assert response.status_code == 403
    assert called == []
    assert SECRET not in response.get_data(as_text=True)


def test_allowlist_rejects_before_paypal(client, monkeypatch):
    _enable(allow=["other@sandbox.example"])
    stub = StubPayouts()
    monkeypatch.setattr(server, "_payout_client", lambda: stub)
    _seed()
    response = client.post("/api/clippay/payouts", json={"job_ids": ["job1"]})
    assert response.status_code == 400
    assert stub.calls == []
    assert "allowlist" in response.get_json()["errors"][0]["error"]


def test_selected_rows_are_paid_and_status_lands_in_the_grid(client, monkeypatch):
    _enable()
    stub = StubPayouts()
    monkeypatch.setattr(server, "_payout_client", lambda: stub)
    _seed()
    _seed("job1-copy", payee=PAYEE, created_at=1.0)
    response = client.post("/api/clippay/payouts", json={"job_ids": ["job1", "job1"]})
    assert response.status_code == 200
    body = response.get_json()
    assert body["errors"] == []
    assert body["rows"][0]["payout_batch_id"] == "BATCH1"
    assert body["rows"][0]["payout_batch_status"] == "PENDING"
    assert body["rows"][0]["payout_amount"] == "1.00"
    assert "approval_url" not in body["rows"][0]
    text = response.get_data(as_text=True)
    assert SECRET not in text
    assert "client-id" not in text
    assert len(stub.calls) == 1
    call = stub.calls[0]
    assert call["receiver"] == PAYEE
    assert call["amount"] == "1.00"
    assert call["currency"] == "USD"
    assert call["sender_batch_id"].startswith("clippay-job1-")
    assert call["note"] == "ClipPay job job1"
    rows = client.get("/api/clippay/jobs").get_json()
    paid = next(row for row in rows if row["id"] == "job1")
    assert paid["payee"] == PAYEE
    assert paid["payout_batch_status"] == "PENDING"
    assert paid["payout_item_id"] == "ITEM1"
    server._watch_payout("job1", "BATCH1")
    assert stub.polled == ["BATCH1"]
    rows = client.get("/api/clippay/jobs").get_json()
    paid = next(row for row in rows if row["id"] == "job1")
    assert paid["payout_batch_status"] == "SUCCESS"
    assert paid["payout_item_status"] == "SUCCESS"
    earnings = client.get("/api/clippay/earnings").get_json()
    assert earnings == [{
        "payee": PAYEE,
        "jobs": 2,
        "earned": "7.00",
        "paid_out": "1.00",
        "currency": "USD",
        "payout_batch_status": "SUCCESS",
        "payout_item_status": "SUCCESS",
    }]


def test_in_flight_payout_is_not_sent_again(client, monkeypatch):
    _enable()
    stub = StubPayouts()
    monkeypatch.setattr(server, "_payout_client", lambda: stub)
    _seed(payout_batch_status="PENDING")
    response = client.post("/api/clippay/payouts", json={"job_ids": ["job1"]})
    assert response.status_code == 409
    assert stub.calls == []


def test_paypal_error_is_502_and_redacted(client, monkeypatch):
    _enable()
    stub = StubPayouts(fail=True)
    monkeypatch.setattr(server, "_payout_client", lambda: stub)
    _seed()
    response = client.post("/api/clippay/payouts", json={"job_ids": ["job1"]})
    assert response.status_code == 502
    text = response.get_data(as_text=True)
    assert SECRET not in text
    assert "INVALID" in text
    assert server._jobs["job1"]["payout_batch_id"] is None


def test_unknown_job_and_too_many_rows(client, monkeypatch):
    _enable()
    stub = StubPayouts()
    monkeypatch.setattr(server, "_payout_client", lambda: stub)
    missing = client.post("/api/clippay/payouts", json={"job_ids": ["missing"]})
    assert missing.status_code == 400
    assert stub.calls == []
    too_many = client.post("/api/clippay/payouts", json={"job_ids": [f"j{i}" for i in range(11)]})
    assert too_many.status_code == 400
    assert stub.calls == []

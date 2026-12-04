"""PayPal sandbox client with a fake HTTP transport and a locally signed webhook.

No network and no PayPal keys. The signature fixture was signed by OpenSSL;
the private key is not in the repo.
"""
import base64
import json
from pathlib import Path

import pytest

from clipper.errors import HTTPRequestError
from clipper.paypal import (
    PayPalClient,
    PayPalConfigError,
    PayPalError,
    PayPalVerifyError,
    signature_message,
    validate_cert_url,
)

FIX = Path(__file__).resolve().parent / "fixtures" / "paypal"
SECRET = "super-secret-value"


def _load():
    raw = (FIX / "body.json").read_bytes()
    meta = json.loads((FIX / "meta.json").read_text())
    cert = (FIX / "cert.pem").read_bytes()
    sig = (FIX / "signature.b64").read_text().strip()
    return raw, meta, cert, sig


class Transport:
    def __init__(self, routes):
        self.routes = routes
        self.calls = []

    def __call__(self, method, url, *, headers=None, body=None, form=None, timeout=45.0):
        self.calls.append({"method": method, "url": url, "headers": headers or {}, "body": body, "form": form})
        for pred, response in self.routes:
            if pred(method, url, body, form):
                if isinstance(response, Exception):
                    raise response
                return response
        raise AssertionError(f"unexpected {method} {url}")


def _token_ok(method, url, body, form):
    return url.endswith("/v1/oauth2/token") and form and form.get("grant_type") == "client_credentials"


def _client(routes, **kw):
    return PayPalClient(client_id="client-id", secret=SECRET, webhook_id="WH-CLIPPAY-TEST",
                        http=Transport(routes), **kw)


def test_live_env_and_live_host_are_refused():
    with pytest.raises(PayPalConfigError):
        PayPalClient(client_id="a", secret="b", env="live")
    with pytest.raises(PayPalConfigError):
        PayPalClient(client_id="a", secret="b", base_url="https://api-m.paypal.com")
    with pytest.raises(PayPalConfigError):
        PayPalClient(client_id="", secret="b")


def test_create_order_uses_orders_v2_and_payer_action():
    def created(method, url, body, form):
        return method == "POST" and url.endswith("/v2/checkout/orders")

    order = {
        "id": "ORDER-1",
        "status": "PAYER_ACTION_REQUIRED",
        "links": [
            {"rel": "self", "href": "https://api-m.sandbox.paypal.com/v2/checkout/orders/ORDER-1"},
            {"rel": "payer-action", "href": "https://www.sandbox.paypal.com/checkoutnow?token=ORDER-1"},
        ],
    }
    transport = Transport([
        (_token_ok, {"access_token": "tok", "expires_in": 300}),
        (created, order),
    ])
    client = PayPalClient(client_id="client-id", secret=SECRET, http=transport)
    result = client.create_order(
        amount="3.50", currency="USD", job_id="job-fixed", description="ClipPay: 4 captioned clips",
        return_url="https://example.test/clippay/return?job_id=job-fixed",
        cancel_url="https://example.test/clippay/cancel?job_id=job-fixed",
    )
    assert result["id"] == "ORDER-1"
    assert result["approval_url"].startswith("https://www.sandbox.paypal.com/checkoutnow")
    create = transport.calls[1]
    assert create["body"]["intent"] == "CAPTURE"
    unit = create["body"]["purchase_units"][0]
    assert unit["amount"] == {"currency_code": "USD", "value": "3.50"}
    assert unit["custom_id"] == "job-fixed"
    exp = create["body"]["payment_source"]["paypal"]["experience_context"]
    assert exp["user_action"] == "PAY_NOW"
    assert exp["shipping_preference"] == "NO_SHIPPING"
    assert exp["return_url"].endswith("job-fixed")
    blob = json.dumps(create["body"])
    assert SECRET not in blob
    assert transport.calls[0]["headers"]["Authorization"].startswith("Basic ")
    assert create["headers"]["Authorization"] == "Bearer tok"


def test_approve_rel_is_accepted_when_payer_action_is_absent():
    def created(method, url, body, form):
        return method == "POST" and url.endswith("/v2/checkout/orders")

    order = {"id": "ORDER-9", "status": "CREATED",
             "links": [{"rel": "approve", "href": "https://www.sandbox.paypal.com/checkoutnow?token=ORDER-9"}]}
    client = _client([
        (_token_ok, {"access_token": "tok", "expires_in": 300}),
        (created, order),
    ])
    assert "ORDER-9" in client.create_order(
        amount="1.00", currency="USD", job_id="j", description="d",
        return_url="https://example.test/r", cancel_url="https://example.test/c",
    )["approval_url"]


def test_capture_is_idempotent_when_paypal_says_already_captured():
    def capture(method, url, body, form):
        return method == "POST" and url.endswith("/capture")

    def get_order(method, url, body, form):
        return method == "GET" and "/v2/checkout/orders/ORDER-1" in url

    already = HTTPRequestError(
        "HTTP 422", status=422,
        body='{"name":"UNPROCESSABLE_ENTITY","details":[{"issue":"ORDER_ALREADY_CAPTURED"}]}',
    )
    seen = {"id": "ORDER-1", "purchase_units": [{"payments": {"captures": [{
        "id": "CAP-1", "status": "COMPLETED", "amount": {"currency_code": "USD", "value": "3.50"},
    }]}}]}
    client = _client([
        (_token_ok, {"access_token": "tok", "expires_in": 300}),
        (capture, already),
        (get_order, seen),
    ])
    got = client.capture_order("ORDER-1")
    assert got["capture_id"] == "CAP-1"
    assert got["amount"] == "3.50"


def test_refund_capture():
    def refund(method, url, body, form):
        return method == "POST" and "/v2/payments/captures/CAP-1/refund" in url

    client = _client([
        (_token_ok, {"access_token": "tok", "expires_in": 60}),
        (refund, {"id": "REF-1", "status": "COMPLETED"}),
    ])
    got = client.refund_capture("CAP-1", amount="3.50", currency="USD", note="job failed")
    assert got == {"id": "REF-1", "status": "COMPLETED"}
    body = client._http.calls[1]["body"]
    assert body["amount"]["value"] == "3.50"
    assert SECRET not in json.dumps(body)


def test_token_failure_does_not_echo_the_secret():
    client = _client([
        (_token_ok, HTTPRequestError("HTTP 401", status=401, body="invalid_client")),
    ])
    with pytest.raises(PayPalError) as exc:
        client.create_order(amount="1.00", currency="USD", job_id="j", description="d",
                            return_url="https://example.test/r", cancel_url="https://example.test/c")
    assert SECRET not in str(exc.value)


def test_cert_url_allowlist_does_not_fetch():
    fetched = []

    def fetch(url):
        fetched.append(url)
        return b""

    raw, meta, _cert, sig = _load()
    client = PayPalClient(client_id="c", secret="s", webhook_id=meta["webhook_id"], fetch_cert=fetch)
    headers = {
        "PAYPAL-TRANSMISSION-ID": meta["transmission_id"],
        "PAYPAL-TRANSMISSION-TIME": meta["transmission_time"],
        "PAYPAL-TRANSMISSION-SIG": sig,
        "PAYPAL-CERT-URL": "https://evil.example/v1/notifications/certs/CERT-1",
        "PAYPAL-AUTH-ALGO": "SHA256withRSA",
    }
    with pytest.raises(PayPalVerifyError):
        client.verify_webhook(headers, raw)
    assert fetched == []
    with pytest.raises(PayPalVerifyError):
        validate_cert_url("http://api.sandbox.paypal.com/v1/notifications/certs/CERT-1")
    with pytest.raises(PayPalVerifyError):
        validate_cert_url("https://api.sandbox.paypal.com.evil.com/v1/notifications/certs/CERT-1")
    with pytest.raises(PayPalVerifyError):
        validate_cert_url("https://user:pass@api.sandbox.paypal.com/v1/notifications/certs/CERT-1")


def test_signed_webhook_verifies_and_a_tampered_body_does_not():
    raw, meta, cert, sig = _load()
    message = signature_message(meta["transmission_id"], meta["transmission_time"], meta["webhook_id"], raw)
    assert message.endswith("|2166307700")
    client = PayPalClient(client_id="c", secret="s", webhook_id=meta["webhook_id"],
                          fetch_cert=lambda url: cert)
    headers = {
        "paypal-transmission-id": meta["transmission_id"],
        "paypal-transmission-time": meta["transmission_time"],
        "paypal-transmission-sig": sig,
        "paypal-cert-url": meta["cert_url"],
        "paypal-auth-algo": "SHA256withRSA",
    }
    event = client.verify_webhook(headers, raw)
    assert event["event_type"] == "PAYMENT.CAPTURE.COMPLETED"
    assert event["resource"]["id"] == "CAP-1"
    tampered = raw.replace(b"CAP-1", b"CAP-2")
    with pytest.raises(PayPalVerifyError, match="did not verify"):
        client.verify_webhook(headers, tampered)


def test_missing_header_and_missing_webhook_id():
    raw, meta, cert, sig = _load()
    client = PayPalClient(client_id="c", secret="s", webhook_id="", fetch_cert=lambda url: cert)
    headers = {
        "PAYPAL-TRANSMISSION-ID": meta["transmission_id"],
        "PAYPAL-TRANSMISSION-TIME": meta["transmission_time"],
        "PAYPAL-TRANSMISSION-SIG": sig,
        "PAYPAL-CERT-URL": meta["cert_url"],
        "PAYPAL-AUTH-ALGO": "SHA256withRSA",
    }
    with pytest.raises(PayPalVerifyError, match="WEBHOOK_ID"):
        client.verify_webhook(headers, raw)
    headers.pop("PAYPAL-TRANSMISSION-SIG")
    client.webhook_id = meta["webhook_id"]
    with pytest.raises(PayPalVerifyError, match="missing"):
        client.verify_webhook(headers, raw)


def test_signature_is_standard_base64():
    _raw, _meta, _cert, sig = _load()
    assert base64.b64decode(sig, validate=True)


def test_payout_posts_to_sandbox_and_polls_without_returning_the_receiver():
    gets = {"n": 0}

    def http(method, url, *, headers=None, body=None, form=None, timeout=45.0):
        if url.endswith("/v1/oauth2/token"):
            assert form["grant_type"] == "client_credentials"
            assert headers["Authorization"].startswith("Basic ")
            return {"access_token": "tok-secret", "expires_in": 300}
        if method == "POST" and url.endswith("/v1/payments/payouts"):
            assert url.startswith("https://api-m.sandbox.paypal.com/")
            assert body == {
                "sender_batch_header": {
                    "sender_batch_id": "clippay-abc",
                    "email_subject": "ClipPay sandbox payout",
                },
                "items": [{
                    "recipient_type": "EMAIL",
                    "amount": {"value": "0.01", "currency": "USD"},
                    "receiver": "sb-receiver@personal.example.com",
                    "note": "ClipPay sandbox payout",
                }],
            }
            assert "currency_code" not in json.dumps(body)
            assert "recipient_wallet" not in json.dumps(body)
            assert "sender_item_id" not in json.dumps(body)
            assert "email_message" not in json.dumps(body)
            assert "tok-secret" not in str(body)
            return {"batch_header": {"payout_batch_id": "PB1", "batch_status": "PENDING"}}
        if method == "GET" and url.endswith("/v1/payments/payouts/PB1"):
            gets["n"] += 1
            item_status = "PENDING" if gets["n"] == 1 else "SUCCESS"
            batch_status = "PENDING" if gets["n"] == 1 else "SUCCESS"
            return {
                "batch_header": {"payout_batch_id": "PB1", "batch_status": batch_status},
                "items": [{
                    "payout_item_id": "ITEM-9",
                    "transaction_status": item_status,
                    "payout_item": {"receiver": "sb-receiver@personal.example.com"},
                }],
            }
        raise AssertionError(f"unexpected {method} {url}")

    client = PayPalClient(client_id="client-id", secret=SECRET, http=http)
    client.authenticate()
    created = client.create_payout(
        receiver="sb-receiver@personal.example.com", amount="0.01", currency="USD",
        sender_batch_id="clippay-abc",
    )
    assert created["payout_batch_id"] == "PB1" and created["batch_status"] == "PENDING"
    assert created["items"] == []
    clock = {"t": 0.0}
    final = client.poll_payout(
        "PB1", timeout=30, interval=2, sleep=lambda s: clock.__setitem__("t", clock["t"] + s),
        now=lambda: clock["t"],
    )
    assert final == {
        "payout_batch_id": "PB1",
        "batch_status": "SUCCESS",
        "items": [{"payout_item_id": "ITEM-9", "transaction_status": "SUCCESS"}],
    }
    assert gets["n"] == 2
    blob = str(created) + str(final)
    assert "sb-receiver" not in blob and "tok-secret" not in blob


def test_create_payout_formats_amount_and_uses_currency_not_currency_code():
    posted = {}

    def http(method, url, *, headers=None, body=None, form=None, timeout=45.0):
        if url.endswith("/v1/oauth2/token"):
            return {"access_token": "tok", "expires_in": 300}
        if method == "POST" and url.endswith("/v1/payments/payouts"):
            posted["body"] = body
            return {"batch_header": {"payout_batch_id": "PB2", "batch_status": "PENDING"}}
        raise AssertionError(f"unexpected {method} {url}")

    client = PayPalClient(client_id="client-id", secret=SECRET, http=http)
    client.create_payout(
        receiver="sb-receiver@personal.example.com", amount="1", currency="usd",
        sender_batch_id="batch-unique", note="ClipPay test",
    )
    assert posted["body"] == {
        "sender_batch_header": {
            "sender_batch_id": "batch-unique",
            "email_subject": "ClipPay sandbox payout",
        },
        "items": [{
            "recipient_type": "EMAIL",
            "amount": {"value": "1.00", "currency": "USD"},
            "receiver": "sb-receiver@personal.example.com",
            "note": "ClipPay test",
        }],
    }


def test_payout_400_includes_paypal_fields_and_hides_the_secret():
    payload = {
        "name": "VALIDATION_ERROR",
        "message": f"Invalid request for {SECRET}",
        "debug_id": "dbg-1",
        "details": [{"field": "/items/0/amount/currency_code", "issue": "INVALID_PARAMETER"}],
        "links": [{"href": f"https://example.test/{SECRET}"}],
        "information_link": "https://developer.paypal.com/docs/api/payments.payouts-batch/v1/#errors",
    }

    def http(method, url, *, headers=None, body=None, form=None, timeout=45.0):
        if url.endswith("/v1/oauth2/token"):
            return {"access_token": "tok-secret", "expires_in": 300}
        raise HTTPRequestError("HTTP 400", status=400, body=json.dumps(payload))

    client = PayPalClient(client_id="client-id", secret=SECRET, http=http)
    with pytest.raises(PayPalError) as exc:
        client.create_payout(
            receiver="sb-receiver@personal.example.com", amount="1.5", currency="USD",
            sender_batch_id="batch-unique",
        )
    message = str(exc.value)
    assert "PayPal POST /v1/payments/payouts failed (400)" in message
    assert "name=VALIDATION_ERROR" in message
    assert "debug_id=dbg-1" in message
    assert "INVALID_PARAMETER" in message
    assert "details=" in message
    assert SECRET not in message
    assert "[redacted]" in message
    assert "information_link" not in message
    assert "tok-secret" not in message


def test_processing_batch_passes_when_every_item_is_success():
    from clipper.paypal import payout_succeeded

    def http(method, url, *, headers=None, body=None, form=None, timeout=45.0):
        if url.endswith("/v1/oauth2/token"):
            return {"access_token": "tok", "expires_in": 300}
        return {
            "batch_header": {"payout_batch_id": "C5CYBCG7X4HT4", "batch_status": "PROCESSING"},
            "items": [{
                "payout_item_id": "YMXXQ2CNET636",
                "transaction_status": "SUCCESS",
                "payout_item": {"receiver": "sb-receiver@personal.example.com"},
            }],
        }

    client = PayPalClient(client_id="client-id", secret=SECRET, http=http)
    result = client.poll_payout("C5CYBCG7X4HT4", timeout=120, interval=2, sleep=lambda _s: None, now=lambda: 0)
    assert result["batch_status"] == "PROCESSING"
    assert result["items"] == [{"payout_item_id": "YMXXQ2CNET636", "transaction_status": "SUCCESS"}]
    assert payout_succeeded(result)
    assert "sb-receiver" not in str(result)


def test_poll_backs_off_until_processing_items_succeed():
    from clipper.paypal import payout_succeeded

    gets = {"n": 0}
    sleeps = []

    def http(method, url, *, headers=None, body=None, form=None, timeout=45.0):
        if url.endswith("/v1/oauth2/token"):
            return {"access_token": "tok", "expires_in": 300}
        gets["n"] += 1
        item_status = "SUCCESS" if gets["n"] >= 4 else "PENDING"
        batch_status = "PROCESSING" if gets["n"] >= 3 else "PENDING"
        return {
            "batch_header": {"payout_batch_id": "PB1", "batch_status": batch_status},
            "items": [{"payout_item_id": "ITEM-9", "transaction_status": item_status}],
        }

    clock = {"t": 0.0}

    def sleep(seconds):
        sleeps.append(seconds)
        clock["t"] += seconds

    client = PayPalClient(client_id="client-id", secret=SECRET, http=http)
    result = client.poll_payout("PB1", timeout=120, interval=2, sleep=sleep, now=lambda: clock["t"])
    assert sleeps == [2, 4, 8]
    assert payout_succeeded(result)
    assert result["batch_status"] == "PROCESSING"


def test_payout_poll_times_out_while_pending():
    def http(method, url, *, headers=None, body=None, form=None, timeout=45.0):
        if url.endswith("/v1/oauth2/token"):
            return {"access_token": "tok", "expires_in": 300}
        return {"batch_header": {"payout_batch_id": "PB1", "batch_status": "PENDING"}, "items": []}

    client = PayPalClient(client_id="client-id", secret=SECRET, http=http)
    clock = {"t": 0.0}
    with pytest.raises(PayPalError, match="still PENDING"):
        client.poll_payout(
            "PB1", timeout=4, interval=2, sleep=lambda s: clock.__setitem__("t", clock["t"] + s),
            now=lambda: clock["t"],
        )

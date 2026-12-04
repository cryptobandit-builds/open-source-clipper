"""PayPal sandbox client for ClipPay.

Orders v2 creates a checkout and returns the buyer approval URL. Captures and
refunds use the Payments v2 capture id. Webhooks are accepted only after the
``PAYPAL-*`` signature checks out.

Signature check (PayPal's documented local algorithm, not a live call):

    message = transmission_id|transmission_time|webhook_id|crc32(raw_body)

``crc32`` is the unsigned decimal CRC-32 of the exact request bytes. The
signature is SHA256withRSA (PKCS#1 v1.5) over that ASCII message, verified
with the certificate at ``PAYPAL-CERT-URL``. The certificate host has to be
PayPal's. This module never calls the live PayPal API unless a client is
constructed, and it refuses any environment other than sandbox.

Nothing here reads secrets from disk. Pass them in, or use :func:`get_client`,
which reads ``PAYPAL_CLIENT_ID`` / ``PAYPAL_SECRET`` from settings.
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib
from decimal import Decimal, InvalidOperation
from typing import Callable

from . import config, http
from .errors import ClipperError, HTTPRequestError

SANDBOX_API = "https://api-m.sandbox.paypal.com"
# Batch is done. Item rows can still be UNCLAIMED/FAILED under a SUCCESS batch.
PAYOUT_FINAL_BATCH = frozenset({"SUCCESS", "DENIED", "CANCELED"})
PAYOUT_FINAL_ITEM = frozenset({
    "SUCCESS", "FAILED", "UNCLAIMED", "RETURNED", "BLOCKED", "REFUNDED", "REVERSED",
})
CERT_HOSTS = frozenset({
    "api.sandbox.paypal.com",
    "api-m.sandbox.paypal.com",
    "api.paypal.com",
    "api-m.paypal.com",
})
# SHA-256 DigestInfo prefix used by PKCS#1 v1.5 (RFC 8017).
_SHA256_DIGESTINFO = bytes.fromhex("3031300d060960864801650304020105000420")
_RSA_OID = bytes.fromhex("06092a864886f70d010101")
_CERT_MAX_BYTES = 65536

HttpFn = Callable[..., dict]
FetchCertFn = Callable[[str], bytes]


class PayPalError(ClipperError):
    """PayPal rejected a call, or the response was not one we can use."""


class PayPalConfigError(PayPalError):
    """Credentials or PAYPAL_ENV cannot be used. ClipPay stays off."""


class PayPalVerifyError(PayPalError):
    """A webhook did not pass PAYPAL-* signature verification."""


def signature_message(transmission_id: str, transmission_time: str, webhook_id: str,
                      raw_body: bytes) -> str:
    """The exact string PayPal signs. ``raw_body`` must be the original bytes."""
    crc = zlib.crc32(raw_body) & 0xFFFFFFFF
    return f"{transmission_id}|{transmission_time}|{webhook_id}|{crc}"


def validate_cert_url(url: str) -> None:
    """Reject anything that is not an https PayPal webhook certificate URL."""
    parsed = urllib.parse.urlparse(url or "")
    host = (parsed.hostname or "").lower()
    if parsed.scheme != "https" or host not in CERT_HOSTS:
        raise PayPalVerifyError("PAYPAL-CERT-URL is not a PayPal certificate host")
    if parsed.username or parsed.password or parsed.port not in (None, 443):
        raise PayPalVerifyError("PAYPAL-CERT-URL is not a plain PayPal cert URL")
    if not parsed.path.startswith("/v1/notifications/certs/"):
        raise PayPalVerifyError("PAYPAL-CERT-URL path is not a PayPal cert")


def _pem_der(pem: bytes) -> bytes:
    text = pem.decode("ascii", "replace")
    lines = []
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("-----"):
            continue
        lines.append(line)
    try:
        return base64.b64decode("".join(lines), validate=True)
    except (ValueError, binascii.Error) as e:
        raise PayPalVerifyError("PayPal certificate is not valid PEM") from e


def _der_len(data: bytes, offset: int) -> tuple[int, int]:
    if offset >= len(data):
        raise PayPalVerifyError("PayPal certificate is truncated")
    first = data[offset]
    offset += 1
    if first < 0x80:
        return first, offset
    count = first & 0x7F
    if count == 0 or count > 3 or offset + count > len(data):
        raise PayPalVerifyError("PayPal certificate length is invalid")
    length = int.from_bytes(data[offset:offset + count], "big")
    return length, offset + count


def _der_read(data: bytes, offset: int) -> tuple[int, bytes, int]:
    if offset >= len(data):
        raise PayPalVerifyError("PayPal certificate is truncated")
    tag = data[offset]
    length, start = _der_len(data, offset + 1)
    end = start + length
    if end > len(data):
        raise PayPalVerifyError("PayPal certificate is truncated")
    return tag, data[start:end], end


def rsa_public_key_from_cert(pem: bytes) -> tuple[int, int]:
    """Return ``(n, e)`` from an X.509 certificate that holds an RSA key."""
    if b"PRIVATE KEY" in pem:
        raise PayPalVerifyError("certificate payload contained a private key")
    if b"BEGIN CERTIFICATE" not in pem:
        raise PayPalVerifyError("PayPal cert URL did not return a certificate")
    der = _pem_der(pem)
    idx = der.find(_RSA_OID)
    if idx < 0:
        raise PayPalVerifyError("PayPal certificate has no RSA public key")
    # The RSA bit string follows the algorithm identifier. Scan forward a short way.
    window = der[idx:idx + 48]
    bit_at = window.find(b"\x03")
    if bit_at < 0:
        raise PayPalVerifyError("PayPal certificate public key is missing")
    _, bit_body, _ = _der_read(der, idx + bit_at)
    if not bit_body or bit_body[0] != 0:
        raise PayPalVerifyError("PayPal certificate public key is not a whole-byte bit string")
    tag, key_body, _ = _der_read(bit_body, 1)
    if tag != 0x30:
        raise PayPalVerifyError("PayPal certificate public key is not an RSA sequence")
    _, n_body, after_n = _der_read(key_body, 0)
    _, e_body, _ = _der_read(key_body, after_n)
    n = int.from_bytes(n_body, "big")
    e = int.from_bytes(e_body, "big")
    if (n.bit_length() + 7) // 8 < 256 or e <= 1:
        raise PayPalVerifyError("PayPal certificate RSA key is not acceptable")
    return n, e


def verify_pkcs1_sha256(message: bytes, signature: bytes, n: int, e: int) -> bool:
    """True when ``signature`` is SHA256withRSA over ``message``."""
    k = (n.bit_length() + 7) // 8
    if k < 256 or len(signature) != k:
        return False
    sig_int = int.from_bytes(signature, "big")
    if not 0 < sig_int < n:
        return False
    em = pow(sig_int, e, n).to_bytes(k, "big")
    digest = hashlib.sha256(message).digest()
    prefix = b"\x00\x01"
    pad_len = k - len(prefix) - 1 - len(_SHA256_DIGESTINFO) - len(digest)
    if pad_len < 8:
        return False
    expected = prefix + (b"\xff" * pad_len) + b"\x00" + _SHA256_DIGESTINFO + digest
    return hmac.compare_digest(em, expected)


def _default_fetch_cert(url: str) -> bytes:
    validate_cert_url(url)

    class _NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            raise PayPalVerifyError("PayPal cert URL redirected")

    opener = urllib.request.build_opener(_NoRedirect)
    req = urllib.request.Request(url, headers={"User-Agent": "open-source-clipper/2"})
    try:
        with opener.open(req, timeout=20) as resp:
            data = resp.read(_CERT_MAX_BYTES + 1)
    except PayPalVerifyError:
        raise
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        raise PayPalVerifyError("could not download the PayPal webhook certificate") from e
    if len(data) > _CERT_MAX_BYTES:
        raise PayPalVerifyError("PayPal cert response is too large")
    return data


def _header(headers, name: str) -> str:
    if not headers:
        return ""
    wanted = name.upper()
    try:
        pairs = dict(headers).items()
    except Exception:
        pairs = []
    for key, value in pairs:
        if str(key).upper() == wanted and value is not None and str(value).strip():
            return str(value).strip()
    getter = getattr(headers, "get", None)
    if getter:
        for key in (name, name.lower(), name.upper()):
            value = getter(key)
            if value is not None and str(value).strip():
                return str(value).strip()
    return ""


def _approval_url(order: dict) -> str:
    by_rel = {}
    for link in order.get("links") or []:
        if isinstance(link, dict) and link.get("rel") and link.get("href"):
            by_rel[link["rel"]] = link["href"]
    # payment_source responses use payer-action; older orders use approve.
    url = by_rel.get("payer-action") or by_rel.get("approve")
    if not url or not url.startswith("https://"):
        raise PayPalError("PayPal order response had no https payer-action or approve link")
    host = urllib.parse.urlparse(url).hostname or ""
    if not (host == "paypal.com" or host.endswith(".paypal.com")):
        raise PayPalError("PayPal approval link is not on a PayPal host")
    return url


def _captures(order: dict) -> list[dict]:
    found = []
    for unit in order.get("purchase_units") or []:
        payments = unit.get("payments") or {}
        for cap in payments.get("captures") or []:
            if isinstance(cap, dict):
                found.append(cap)
    return found


def _parse_capture(order: dict) -> dict:
    completed = [c for c in _captures(order) if c.get("status") in {"COMPLETED", "PENDING"}]
    if not completed:
        raise PayPalError(f"PayPal order {order.get('id') or '?'} had no capture")
    cap = completed[0]
    amount = cap.get("amount") or {}
    if not cap.get("id"):
        raise PayPalError("PayPal capture had no id")
    return {
        "order_id": order.get("id"),
        "capture_id": cap["id"],
        "status": cap.get("status"),
        "amount": amount.get("value"),
        "currency": amount.get("currency_code"),
    }


def _already_captured(exc: HTTPRequestError) -> bool:
    body = exc.body or ""
    return exc.status == 422 and ("ORDER_ALREADY_CAPTURED" in body or "ORDER_ALREADY_COMPLETED" in body)


class PayPalClient:
    """Sandbox Orders v2 client. ``http`` and ``fetch_cert`` are injectable."""

    def __init__(self, *, client_id: str, secret: str, webhook_id: str = "", env: str = "sandbox",
                 base_url: str | None = None, currency: str = "USD", http: HttpFn | None = None,
                 fetch_cert: FetchCertFn | None = None):
        if (env or "").lower() != "sandbox":
            raise PayPalConfigError("PAYPAL_ENV must be sandbox. ClipPay will not call the live PayPal API.")
        if not client_id or not secret:
            raise PayPalConfigError("PAYPAL_CLIENT_ID and PAYPAL_SECRET are both required")
        self.client_id = client_id
        self.secret = secret
        self.webhook_id = webhook_id or ""
        self.currency = currency or "USD"
        self.base_url = (base_url or SANDBOX_API).rstrip("/")
        if "api-m.paypal.com" in self.base_url and "sandbox" not in self.base_url:
            raise PayPalConfigError("ClipPay refuses the live PayPal API host")
        self._http = http or _default_http
        self._fetch_cert = fetch_cert or _default_fetch_cert
        self._access_token: str | None = None
        self._token_expiry = 0.0
        self._certs: dict[str, bytes] = {}

    def _token(self) -> str:
        now = time.time()
        if self._access_token and now < self._token_expiry:
            return self._access_token
        basic = base64.b64encode(f"{self.client_id}:{self.secret}".encode()).decode("ascii")
        try:
            data = self._http(
                "POST", f"{self.base_url}/v1/oauth2/token",
                headers={"Authorization": f"Basic {basic}"},
                form={"grant_type": "client_credentials"},
            )
        except HTTPRequestError as e:
            raise self._http_error("POST", "/v1/oauth2/token", e) from e
        token = data.get("access_token") if isinstance(data, dict) else None
        if not token:
            raise PayPalError("PayPal token response had no access_token")
        expires = int(data.get("expires_in") or 300)
        self._access_token = str(token)
        self._token_expiry = now + max(30, expires - 60)
        return self._access_token

    def authenticate(self) -> None:
        """Client-credentials OAuth. Raises :class:`PayPalError`. Does not return the token."""
        self._token()

    def _request(self, method: str, path: str, *, body: dict | None = None, request_id: str | None = None) -> dict:
        headers = {"Authorization": f"Bearer {self._token()}"}
        if request_id:
            headers["PayPal-Request-Id"] = request_id[:108]
        if method.upper() == "POST":
            headers["Prefer"] = "return=representation"
        try:
            data = self._http(method, f"{self.base_url}{path}", headers=headers, body=body)
        except HTTPRequestError as e:
            raise self._http_error(method, path, e) from e
        if not isinstance(data, dict):
            raise PayPalError(f"PayPal {method} {path} returned no JSON object")
        return data

    def _http_error(self, method: str, path: str, exc: HTTPRequestError) -> PayPalError:
        """PayPalError that names the call and PayPal's name/message/details/debug_id."""
        return PayPalError(_paypal_failure_message(
            method, path, exc,
            secrets=(self.client_id, self.secret, self._access_token or ""),
        ))

    def create_order(self, *, amount: str, currency: str, job_id: str, description: str,
                     return_url: str, cancel_url: str, request_id: str | None = None) -> dict:
        """Create a CAPTURE order and return ``{id, status, approval_url}``."""
        if not _positive_amount(amount):
            raise PayPalError("order amount must be a positive decimal string")
        body = {
            "intent": "CAPTURE",
            "purchase_units": [{
                "reference_id": job_id,
                "custom_id": job_id,
                "invoice_id": job_id,
                "description": description[:127],
                "amount": {"currency_code": currency, "value": str(amount)},
            }],
            "payment_source": {
                "paypal": {
                    "experience_context": {
                        "payment_method_preference": "IMMEDIATE_PAYMENT_REQUIRED",
                        "brand_name": "ClipPay",
                        "locale": "en-US",
                        "landing_page": "LOGIN",
                        "shipping_preference": "NO_SHIPPING",
                        "user_action": "PAY_NOW",
                        "return_url": return_url,
                        "cancel_url": cancel_url,
                    }
                }
            },
        }
        order = self._request("POST", "/v2/checkout/orders", body=body,
                              request_id=request_id or f"clippay-order-{job_id}")
        if not order.get("id"):
            raise PayPalError("PayPal create-order response had no id")
        return {"id": order["id"], "status": order.get("status"), "approval_url": _approval_url(order)}

    def get_order(self, order_id: str) -> dict:
        return self._request("GET", f"/v2/checkout/orders/{order_id}")

    def capture_order(self, order_id: str) -> dict:
        """Capture an approved order. A repeated capture of the same order is success."""
        path = f"/v2/checkout/orders/{order_id}/capture"
        headers_body: dict = {}
        try:
            data = self._http(
                "POST", f"{self.base_url}{path}",
                headers={
                    "Authorization": f"Bearer {self._token()}",
                    "PayPal-Request-Id": f"clippay-capture-{order_id}"[:108],
                    "Prefer": "return=representation",
                },
                body=headers_body,
            )
        except HTTPRequestError as e:
            if not _already_captured(e):
                raise self._http_error("POST", path, e) from e
            data = None
        if not isinstance(data, dict) or not _captures(data):
            try:
                data = self.get_order(order_id)
            except PayPalError:
                raise PayPalError("PayPal said the order was already captured but it could not be read back") from None
        return _parse_capture(data)

    def refund_capture(self, capture_id: str, *, amount: str, currency: str, note: str) -> dict:
        body = {
            "amount": {"currency_code": currency, "value": str(amount)},
            "note_to_payer": (note or "ClipPay refund")[:255],
        }
        data = self._request(
            "POST", f"/v2/payments/captures/{capture_id}/refund",
            body=body, request_id=f"clippay-refund-{capture_id}",
        )
        status = data.get("status")
        if status not in {"COMPLETED", "PENDING"}:
            raise PayPalError(f"PayPal refund status was {status or 'missing'}")
        return {"id": data.get("id"), "status": status}

    def create_payout(self, *, receiver: str, amount: str, currency: str, sender_batch_id: str,
                      note: str = "ClipPay sandbox payout") -> dict:
        """Create a Payouts batch to one sandbox email. Returns id and batch status only."""
        receiver = (receiver or "").strip()
        if "@" not in receiver or any(ch.isspace() for ch in receiver):
            raise PayPalError("payout receiver must be an email address")
        batch_id = (sender_batch_id or "").strip()
        if not batch_id:
            raise PayPalError("sender_batch_id is required")
        code = (currency or self.currency or "").strip().upper()
        if not code.isalpha() or len(code) != 3:
            raise PayPalError("payout currency must be a 3-letter code")
        # Payouts uses amount.currency. Orders uses currency_code. Extra header
        # fields and recipient_wallet are omitted; sandbox rejects that mix.
        body = {
            "sender_batch_header": {
                "sender_batch_id": batch_id[:256],
                "email_subject": "ClipPay sandbox payout",
            },
            "items": [{
                "recipient_type": "EMAIL",
                "amount": {"value": _two_decimals(amount), "currency": code},
                "receiver": receiver,
                "note": (note or "ClipPay sandbox payout")[:255],
            }],
        }
        data = self._request("POST", "/v1/payments/payouts", body=body,
                              request_id=f"clippay-payout-{batch_id}"[:108])
        view = _payout_view(data)
        if not view["payout_batch_id"]:
            raise PayPalError("PayPal payout response had no payout_batch_id")
        return view

    def get_payout(self, payout_batch_id: str) -> dict:
        """Read a payout batch. The returned dict has ids and statuses, not the receiver."""
        data = self._request("GET", f"/v1/payments/payouts/{payout_batch_id}")
        view = _payout_view(data)
        view["payout_batch_id"] = view["payout_batch_id"] or payout_batch_id
        return view

    def poll_payout(self, payout_batch_id: str, *, timeout: float = 120.0, interval: float = 2.0,
                    sleep: Callable[[float], None] | None = None,
                    now: Callable[[], float] | None = None) -> dict:
        """GET the batch until it is settled or about ``timeout`` seconds have passed.

        The wait backs off from ``interval`` (doubling, capped at 16s) so a sandbox
        batch can move PENDING → PROCESSING → item SUCCESS inside about two minutes.
        """
        sleep = sleep or time.sleep
        now = now or time.time
        deadline = now() + timeout
        delay = max(0.5, interval)
        last = {"payout_batch_id": payout_batch_id, "batch_status": None, "items": []}
        while True:
            last = self.get_payout(payout_batch_id)
            if _payout_settled(last):
                return last
            remaining = deadline - now()
            if remaining <= 0:
                status = last.get("batch_status") or "unknown"
                raise PayPalError(f"PayPal payout {payout_batch_id} still {status} after {int(timeout)}s")
            sleep(min(delay, remaining))
            delay = min(delay * 2, 16.0)

    def verify_webhook(self, headers, raw_body: bytes) -> dict:
        """Verify ``PAYPAL-*`` headers against ``raw_body`` and return the event.

        Fails closed: missing headers, a non-PayPal cert URL, a bad signature,
        or a missing ``PAYPAL_WEBHOOK_ID`` all raise :class:`PayPalVerifyError`.
        """
        if isinstance(raw_body, str):
            raw_body = raw_body.encode("utf-8")
        if not isinstance(raw_body, (bytes, bytearray)) or not raw_body:
            raise PayPalVerifyError("webhook body is empty")
        raw_body = bytes(raw_body)
        transmission_id = _header(headers, "PAYPAL-TRANSMISSION-ID")
        transmission_time = _header(headers, "PAYPAL-TRANSMISSION-TIME")
        transmission_sig = _header(headers, "PAYPAL-TRANSMISSION-SIG")
        cert_url = _header(headers, "PAYPAL-CERT-URL")
        auth_algo = _header(headers, "PAYPAL-AUTH-ALGO")
        if not all((transmission_id, transmission_time, transmission_sig, cert_url, auth_algo)):
            raise PayPalVerifyError("missing PAYPAL-* signature headers")
        if auth_algo.upper() != "SHA256WITHRSA":
            raise PayPalVerifyError("PAYPAL-AUTH-ALGO is not SHA256withRSA")
        if not self.webhook_id:
            raise PayPalVerifyError("PAYPAL_WEBHOOK_ID is not set")
        validate_cert_url(cert_url)
        try:
            signature = base64.b64decode(transmission_sig, validate=True)
        except ValueError as e:
            raise PayPalVerifyError("PAYPAL-TRANSMISSION-SIG is not base64") from e
        if not 256 <= len(signature) <= 512:
            raise PayPalVerifyError("PAYPAL-TRANSMISSION-SIG has an unexpected length")
        try:
            event = json.loads(raw_body)
        except json.JSONDecodeError as e:
            raise PayPalVerifyError("webhook body is not JSON") from e
        if not isinstance(event, dict):
            raise PayPalVerifyError("webhook body is not a JSON object")
        message = signature_message(transmission_id, transmission_time, self.webhook_id, raw_body)
        pem = self._certs.get(cert_url)
        if pem is None:
            pem = self._fetch_cert(cert_url)
            if not isinstance(pem, (bytes, bytearray)):
                raise PayPalVerifyError("PayPal certificate fetch returned no bytes")
            self._certs[cert_url] = bytes(pem)
        n, e = rsa_public_key_from_cert(self._certs[cert_url])
        if not verify_pkcs1_sha256(message.encode("ascii"), signature, n, e):
            raise PayPalVerifyError("PAYPAL-TRANSMISSION-SIG did not verify")
        return event


def _payout_view(data: dict) -> dict:
    """Ids and statuses only. The receiver email is dropped on purpose."""
    header = data.get("batch_header") if isinstance(data.get("batch_header"), dict) else {}
    items = []
    for item in data.get("items") or []:
        if not isinstance(item, dict):
            continue
        items.append({
            "payout_item_id": item.get("payout_item_id"),
            "transaction_status": item.get("transaction_status"),
        })
    return {
        "payout_batch_id": header.get("payout_batch_id") or data.get("payout_batch_id"),
        "batch_status": header.get("batch_status") or data.get("batch_status"),
        "items": items,
    }


def _payout_settled(result: dict) -> bool:
    """A denied or canceled batch is final. SUCCESS waits until item rows are present."""
    status = (result.get("batch_status") or "").upper()
    items = result.get("items") or []
    if status in {"DENIED", "CANCELED"}:
        return True
    if status == "SUCCESS":
        return bool(items)
    return bool(items) and all(
        (item.get("transaction_status") or "").upper() in PAYOUT_FINAL_ITEM for item in items
    )


def payout_succeeded(result: dict) -> bool:
    """True when every item is SUCCESS and the batch is SUCCESS or still PROCESSING.

    Sandbox often leaves ``batch_status`` at PROCESSING after every item is already
    SUCCESS. That is a pass. A batch that is still waiting on a non-final item is not.
    """
    status = (result.get("batch_status") or "").upper()
    items = result.get("items") or []
    if not items or not all((item.get("transaction_status") or "").upper() == "SUCCESS" for item in items):
        return False
    if status == "SUCCESS":
        return True
    if status != "PROCESSING":
        return False
    return all((item.get("transaction_status") or "").upper() in PAYOUT_FINAL_ITEM for item in items)


def _two_decimals(amount: str) -> str:
    """Positive money as a two-decimal string (``1`` and ``1.5`` become ``1.00`` and ``1.50``)."""
    try:
        value = Decimal(str(amount).strip())
    except InvalidOperation as e:
        raise PayPalError("payout amount must be a positive decimal string") from e
    if not value.is_finite() or value <= 0:
        raise PayPalError("payout amount must be a positive decimal string")
    quantized = value.quantize(Decimal("0.01"))
    if quantized <= 0:
        raise PayPalError("payout amount must be at least 0.01")
    return format(quantized, "f")


def _paypal_failure_message(method: str, path: str, exc: HTTPRequestError, *, secrets: tuple[str, ...] = ()) -> str:
    """Status plus PayPal's name, message, details, and debug_id. No other body fields."""
    text = f"PayPal {method} {path} failed ({exc.status or 'network'})"
    fields = _paypal_error_fields(exc.body or "")
    if fields:
        text = f"{text} {fields}"
    for secret in secrets:
        if secret:
            text = text.replace(secret, "[redacted]")
    return text


def _paypal_error_fields(body: str) -> str:
    try:
        data = json.loads(body)
    except json.JSONDecodeError:
        return ""
    if not isinstance(data, dict):
        return ""
    parts = []
    for key in ("name", "message", "debug_id"):
        value = data.get(key)
        if isinstance(value, str) and value.strip():
            parts.append(f"{key}={value.strip()}")
    details = data.get("details")
    if details:
        encoded = json.dumps(details, separators=(",", ":"), default=str)
        if len(encoded) > 800:
            encoded = encoded[:800] + "…"
        parts.append(f"details={encoded}")
    return " ".join(parts)


def _positive_amount(amount: str) -> bool:
    try:
        return Decimal(str(amount)) > 0
    except (InvalidOperation, ValueError):
        return False


def _default_http(method: str, url: str, *, headers: dict | None = None, body: dict | None = None,
                  form: dict | None = None, timeout: float = 45.0) -> dict:
    return http.request_json(method, url, headers=headers, body=body, form=form, timeout=timeout, retries=2)


_client: PayPalClient | None = None
_client_key: tuple | None = None


def reset_client() -> None:
    """Drop the cached client (tests, and after settings change)."""
    global _client, _client_key
    _client = None
    _client_key = None


def get_client(settings: config.Settings | None = None, *, http: HttpFn | None = None,
               fetch_cert: FetchCertFn | None = None) -> PayPalClient | None:
    """The sandbox client, or ``None`` when ClipPay is off (no keys, or not sandbox)."""
    global _client, _client_key
    s = settings or config.settings
    if not s.paypal_enabled:
        return None
    key = (s.paypal_client_id, s.paypal_secret, s.paypal_webhook_id, s.paypal_env, s.paypal_currency)
    if http is not None or fetch_cert is not None or _client is None or _client_key != key:
        _client = PayPalClient(
            client_id=s.paypal_client_id,
            secret=s.paypal_secret,
            webhook_id=s.paypal_webhook_id,
            env=s.paypal_env,
            currency=s.paypal_currency,
            http=http,
            fetch_cert=fetch_cert,
        )
        _client_key = key
    return _client


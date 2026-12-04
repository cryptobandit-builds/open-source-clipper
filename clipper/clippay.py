"""ClipPay job rules: when a verified PayPal event unlocks clips, and when a failure refunds.

The web server owns the job dicts. This module only decides. It does not talk to
PayPal; the server calls :class:`clipper.paypal.PayPalClient` for that.
"""
from __future__ import annotations

from decimal import Decimal, InvalidOperation

from .pricing import Quote, quote_for_settings

PREVIEW_WATERMARK = "CLIPPAY PREVIEW"
FREE_FALLBACK_WARNING = "PayPal checkout is unavailable. This clip is processing free."
FREE_PAYMENT_STATUSES = frozenset({"not_required", "unavailable"})
RELEASE_EVENTS = frozenset({"PAYMENT.CAPTURE.COMPLETED", "CHECKOUT.ORDER.COMPLETED"})
CAPTURE_EVENTS = frozenset({"CHECKOUT.ORDER.APPROVED"})
REFUND_EVENTS = frozenset({"PAYMENT.CAPTURE.REFUNDED", "PAYMENT.CAPTURE.REVERSED"})


def quote_job(settings, duration_seconds: float, *, max_clips: int | None = None) -> Quote:
    return quote_for_settings(settings, duration_seconds, max_clips=max_clips)


def fresh_payout(payee: str = "") -> dict:
    """Creator-payout fields stored on every web job. Empty until Pay clippers runs."""
    return {
        "payee": payee,
        "payout_amount": None,
        "payout_batch_id": None,
        "payout_batch_status": None,
        "payout_item_id": None,
        "payout_item_status": None,
    }


def unavailable_payment() -> dict:
    """ClipPay was requested, but checkout could not start. The clip still renders free."""
    payment = fresh_payment(False)
    payment["payment_status"] = "unavailable"
    payment["payment_warning"] = FREE_FALLBACK_WARNING
    return payment


def fresh_payment(enabled: bool) -> dict:
    """Payment fields stored on every web job. Disabled ClipPay releases clips immediately."""
    if not enabled:
        return {
            "payment_status": "not_required",
            "amount": None,
            "currency": None,
            "paypal_order_id": None,
            "approval_url": None,
            "paypal_capture_id": None,
            "webhook_verified": False,
            "released": True,
            "render_watermark": False,
            "quote": None,
        }
    return {
        "payment_status": "awaiting_payment",
        "amount": None,
        "currency": None,
        "paypal_order_id": None,
        "approval_url": None,
        "paypal_capture_id": None,
        "webhook_verified": False,
        "released": False,
        "render_watermark": False,
        "quote": None,
    }


def _money_equal(left, right) -> bool:
    try:
        return Decimal(str(left)) == Decimal(str(right))
    except (InvalidOperation, TypeError, ValueError):
        return False


def _amount_of(node: dict | None) -> tuple[str | None, str | None]:
    amount = (node or {}).get("amount") or {}
    if not isinstance(amount, dict):
        return None, None
    return amount.get("value"), amount.get("currency_code")


def event_facts(event: dict) -> dict:
    """Pull the ids ClipPay needs out of a verified webhook event.

    ``PAYMENT.CAPTURE.COMPLETED`` puts the order id on
    ``resource.supplementary_data.related_ids.order_id`` (the resource id is the
    capture). ``CHECKOUT.ORDER.*`` uses ``resource.id`` as the order id.
    """
    event = event or {}
    resource = event.get("resource") or {}
    if not isinstance(resource, dict):
        resource = {}
    event_type = str(event.get("event_type") or "")
    order_id = None
    capture_id = None
    custom_id = resource.get("custom_id") or resource.get("invoice_id")
    amount, currency = _amount_of(resource)
    related = ((resource.get("supplementary_data") or {}).get("related_ids") or {})
    if isinstance(related, dict) and related.get("order_id"):
        order_id = related.get("order_id")

    if event_type in {"CHECKOUT.ORDER.COMPLETED", "CHECKOUT.ORDER.APPROVED"} or resource.get("purchase_units"):
        order_id = resource.get("id") or order_id
        units = resource.get("purchase_units") or []
        unit = units[0] if units and isinstance(units[0], dict) else {}
        custom_id = custom_id or unit.get("custom_id") or unit.get("invoice_id")
        captures = ((unit.get("payments") or {}).get("captures") or [])
        if captures and isinstance(captures[0], dict):
            capture_id = captures[0].get("id")
            cap_amount, cap_currency = _amount_of(captures[0])
            amount = cap_amount or amount
            currency = cap_currency or currency
    elif event_type.startswith("PAYMENT.CAPTURE."):
        capture_id = resource.get("id")

    return {
        "event_type": event_type,
        "order_id": order_id,
        "capture_id": capture_id,
        "custom_id": custom_id,
        "amount": amount,
        "currency": (currency or "").upper() or None,
    }


def find_job(jobs, facts: dict) -> dict | None:
    order_id = facts.get("order_id")
    custom_id = facts.get("custom_id")
    if order_id:
        for job in jobs:
            if job.get("paypal_order_id") == order_id:
                return job
    if custom_id:
        for job in jobs:
            if job.get("id") == custom_id:
                return job
    return None


def apply_verified_event(job: dict, event: dict) -> dict:
    """Update ``job`` from a signature-verified event. Does not render or refund."""
    facts = event_facts(event)
    event_type = facts["event_type"]
    if event_type in REFUND_EVENTS:
        if facts["capture_id"] and facts["capture_id"] == job.get("paypal_capture_id"):
            job["payment_status"] = "refunded"
            job["released"] = False
            job["webhook_verified"] = False
            return {"ok": True, "action": "refunded", "reason": None}
        return {"ok": True, "action": "ignored", "reason": "refund_not_for_this_capture"}
    if event_type in CAPTURE_EVENTS:
        if facts["order_id"] and job.get("paypal_order_id") and facts["order_id"] != job.get("paypal_order_id"):
            return {"ok": True, "action": "rejected", "reason": "order_mismatch"}
        return {"ok": True, "action": "capture", "reason": None}
    if event_type not in RELEASE_EVENTS:
        return {"ok": True, "action": "ignored", "reason": "event_type"}
    if job.get("payment_status") == "refunded":
        return {"ok": True, "action": "ignored", "reason": "already_refunded"}
    if facts["order_id"] and job.get("paypal_order_id") and facts["order_id"] != job["paypal_order_id"]:
        return {"ok": True, "action": "rejected", "reason": "order_mismatch"}
    if not facts["order_id"] and facts.get("custom_id") != job.get("id"):
        return {"ok": True, "action": "rejected", "reason": "unlinked"}
    if facts.get("custom_id") and facts["custom_id"] != job.get("id"):
        return {"ok": True, "action": "rejected", "reason": "custom_id"}
    if not _money_equal(facts.get("amount"), job.get("amount")) or facts.get("currency") != (job.get("currency") or "").upper():
        job["payment_status"] = "amount_mismatch"
        return {"ok": True, "action": "rejected", "reason": "amount"}
    if not facts.get("capture_id"):
        return {"ok": True, "action": "rejected", "reason": "no_capture"}
    already = bool(job.get("webhook_verified") and job.get("paypal_capture_id") == facts["capture_id"])
    job["webhook_verified"] = True
    job["paypal_capture_id"] = facts["capture_id"]
    job["payment_status"] = "paid"
    if facts.get("order_id"):
        job["paypal_order_id"] = job.get("paypal_order_id") or facts["order_id"]
    return {"ok": True, "action": "already_paid" if already else "paid", "reason": None}


def should_refund(job: dict, *, watermarked_run: bool) -> bool:
    """Refund a paid clean render that failed. A watermarked preview is not the paid file."""
    if watermarked_run or job.get("payment_status") == "refunded":
        return False
    return bool(job.get("webhook_verified") and job.get("paypal_capture_id"))


def file_is_released(job: dict, result: dict, *, paypal_enabled: bool) -> bool:
    """Watermarked previews can be downloaded. Clean files wait for a verified webhook.

    A job whose payment is ``not_required`` or ``unavailable`` is the free path:
    PayPal being down must not lock the clip.
    """
    if result.get("watermarked"):
        return True
    if job.get("payment_status") in FREE_PAYMENT_STATUSES:
        return True
    if not paypal_enabled:
        return True
    return bool(job.get("webhook_verified")) and job.get("payment_status") == "paid"


def grid_row(job: dict) -> dict:
    """One AG Grid row. Flat fields only; no secrets and no approval URL."""
    return {
        "id": job.get("id"),
        "source": job.get("source_label"),
        "status": job.get("status"),
        "payment_status": job.get("payment_status"),
        "amount": job.get("amount"),
        "currency": job.get("currency"),
        "paypal_order_id": job.get("paypal_order_id"),
        "created_at": job.get("created_at"),
        "payee": job.get("payee") or "",
        "payout_amount": job.get("payout_amount"),
        "payout_batch_id": job.get("payout_batch_id"),
        "payout_batch_status": job.get("payout_batch_status"),
        "payout_item_id": job.get("payout_item_id"),
        "payout_item_status": job.get("payout_item_status"),
    }


def normalize_payee(raw: str) -> str:
    """Lowercased email, or ``""`` when blank. Raises ``ValueError`` when it is not an email."""
    email = (raw or "").strip().lower()
    if not email:
        return ""
    if "@" not in email or any(ch.isspace() for ch in email) or email.startswith("@") or email.endswith("@"):
        raise ValueError("payee must be an email address")
    return email


def payout_amount(settings, job_amount) -> str:
    """The sandbox payout for one job: at least 0.01, never above ``paypal_payout_max``."""
    cap = Decimal(str(settings.paypal_payout_max))
    if cap < Decimal("0.01"):
        raise ValueError("payout cap is below 0.01")
    if job_amount in (None, ""):
        amount = Decimal("0.01")
    else:
        try:
            amount = Decimal(str(job_amount))
        except InvalidOperation as e:
            raise ValueError("job amount is not money") from e
    if amount < Decimal("0.01"):
        amount = Decimal("0.01")
    paid = min(amount, cap)
    return format(paid.quantize(Decimal("0.01")), "f")


def payout_blocked(job: dict) -> bool:
    """True when this row already has a payout in flight or a successful item."""
    item = (job.get("payout_item_status") or "").upper()
    batch = (job.get("payout_batch_status") or "").upper()
    if item == "SUCCESS":
        return True
    return batch in {"PENDING", "PROCESSING", "SUCCESS"}


def earnings_rows(jobs: list[dict]) -> list[dict]:
    """One row per clipper payee: job count, quoted earnings, and successful payouts."""
    grouped: dict[str, dict] = {}
    for job in jobs:
        payee = (job.get("payee") or "").strip().lower()
        if not payee:
            continue
        row = grouped.get(payee)
        if row is None:
            row = {
                "payee": payee,
                "jobs": 0,
                "earned": Decimal("0.00"),
                "paid_out": Decimal("0.00"),
                "currency": (job.get("currency") or "USD").upper(),
                "payout_batch_status": None,
                "payout_item_status": None,
                "updated_at": -1.0,
            }
            grouped[payee] = row
        row["jobs"] += 1
        if job.get("amount") not in (None, ""):
            try:
                row["earned"] += Decimal(str(job["amount"]))
            except InvalidOperation:
                pass
        if (job.get("payout_item_status") or "").upper() == "SUCCESS" and job.get("payout_amount"):
            try:
                row["paid_out"] += Decimal(str(job["payout_amount"]))
            except InvalidOperation:
                pass
        created = float(job.get("created_at") or 0)
        if created >= row["updated_at"]:
            row["updated_at"] = created
            row["payout_batch_status"] = job.get("payout_batch_status")
            row["payout_item_status"] = job.get("payout_item_status")
    out = []
    for row in grouped.values():
        out.append({
            "payee": row["payee"],
            "jobs": row["jobs"],
            "earned": format(row["earned"].quantize(Decimal("0.01")), "f"),
            "paid_out": format(row["paid_out"].quantize(Decimal("0.01")), "f"),
            "currency": row["currency"],
            "payout_batch_status": row["payout_batch_status"],
            "payout_item_status": row["payout_item_status"],
        })
    return sorted(out, key=lambda item: item["payee"])

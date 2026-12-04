#!/usr/bin/env python3
"""Live ClipPay check against the PayPal sandbox.

Reads ``PAYPAL_CLIENT_ID`` and ``PAYPAL_CLIENT_SECRET`` from the environment.
Sandbox only (``https://api-m.sandbox.paypal.com``). The run is the real client:
OAuth, create a Payouts batch to ``PAYPAL_SANDBOX_RECEIVER``, then poll for up
to about two minutes with backoff. A pass is every item ``SUCCESS`` and a batch
of ``SUCCESS``, or ``PROCESSING`` once every item is final. Prints ids and
statuses only. Exits nonzero on failure.

From the repo root:

    python -m pip install -r requirements.txt && python scripts/paypal_sandbox_verify.py
"""
from __future__ import annotations

import os
import sys
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from clipper.paypal import SANDBOX_API, PayPalClient, PayPalError, payout_succeeded  # noqa: E402


def _redact(text: str, secrets: list[str]) -> str:
    for secret in secrets:
        if secret:
            text = text.replace(secret, "[redacted]")
    return text


def main() -> int:
    client_id = os.environ.get("PAYPAL_CLIENT_ID", "").strip()
    secret = os.environ.get("PAYPAL_CLIENT_SECRET", "").strip()
    receiver = os.environ.get("PAYPAL_SANDBOX_RECEIVER", "").strip()
    secrets = [client_id, secret, receiver]
    if not client_id or not secret:
        print("missing PAYPAL_CLIENT_ID or PAYPAL_CLIENT_SECRET", file=sys.stderr)
        return 2
    if "@" not in receiver or any(ch.isspace() for ch in receiver):
        print("missing PAYPAL_SANDBOX_RECEIVER (sandbox personal account email)", file=sys.stderr)
        return 2
    paypal_env = (os.environ.get("PAYPAL_ENV") or "sandbox").strip().lower()
    if paypal_env != "sandbox":
        print("PAYPAL_ENV must be sandbox", file=sys.stderr)
        return 2
    amount = (os.environ.get("PAYPAL_SANDBOX_AMOUNT") or "0.01").strip() or "0.01"
    currency = (os.environ.get("PAYPAL_CURRENCY") or "USD").strip().upper() or "USD"
    try:
        timeout = float(os.environ.get("PAYPAL_SANDBOX_TIMEOUT") or "120")
    except ValueError:
        print("PAYPAL_SANDBOX_TIMEOUT must be a number of seconds", file=sys.stderr)
        return 2
    if timeout <= 0:
        print("PAYPAL_SANDBOX_TIMEOUT must be positive", file=sys.stderr)
        return 2
    try:
        client = PayPalClient(
            client_id=client_id,
            secret=secret,
            env="sandbox",
            base_url=SANDBOX_API,
            currency=currency,
        )
        client.authenticate()
        print("oauth=ok")
        created = client.create_payout(
            receiver=receiver,
            amount=amount,
            currency=currency,
            sender_batch_id=f"clippay-{uuid.uuid4().hex[:24]}",
            note="ClipPay sandbox verification",
        )
        print(f"payout_batch_id={created['payout_batch_id']} batch_status={created.get('batch_status')}")
        final = client.poll_payout(created["payout_batch_id"], timeout=timeout)
    except PayPalError as exc:
        print(f"error={_redact(str(exc), secrets)}", file=sys.stderr)
        return 1
    print(f"payout_batch_id={final['payout_batch_id']} batch_status={final.get('batch_status')}")
    for item in final.get("items") or []:
        print(
            f"payout_item_id={item.get('payout_item_id')} "
            f"transaction_status={item.get('transaction_status')}"
        )
    if not payout_succeeded(final):
        print("payout items did not all finish SUCCESS", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

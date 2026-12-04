"""The deploy smoke test stays on the free clipping path and does not call PayPal."""
import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _script():
    spec = importlib.util.spec_from_file_location("smoke_test", ROOT / "scripts" / "smoke_test.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_free_path_accepts_only_the_default_upload():
    smoke = _script()
    assert smoke.free_clip_error({"payment_status": "not_required", "status": "queued"}) is None
    assert smoke.free_clip_error({"status": "queued"}) is None
    blocked = smoke.free_clip_error({"payment_status": "unavailable", "status": "done"})
    assert blocked and "unavailable" in blocked


def test_free_path_rejects_paypal_checkout():
    smoke = _script()
    waiting = smoke.free_clip_error({
        "payment_status": "awaiting_payment",
        "approval_url": "https://www.sandbox.paypal.com/checkoutnow?token=ORDER-1",
        "paypal_order_id": "ORDER-1",
    })
    assert waiting and "awaiting_payment" in waiting


def test_paypal_smoke_confirms_an_order_without_approval():
    smoke = _script()
    assert smoke.paypal_order_error({
        "payment_status": "awaiting_payment",
        "paypal_order_id": "ORDER-1",
        "approval_url": "https://www.sandbox.paypal.com/checkoutnow?token=ORDER-1",
        "webhook_verified": False,
    }) is None
    missing = smoke.paypal_order_error({"payment_status": "not_required"})
    assert missing and "not_required" in missing
    no_order = smoke.paypal_order_error({"payment_status": "awaiting_payment"})
    assert no_order and "paypal_order_id" in no_order


def test_smoke_script_does_not_require_paypal_env():
    text = (ROOT / "scripts" / "smoke_test.py").read_text()
    assert "PAYPAL_CLIENT" not in text
    assert "free_clip_error" in text
    assert "--paypal" in text
    assert 'fd.append("pay"' not in text
    assert '"pay": "true"' in text

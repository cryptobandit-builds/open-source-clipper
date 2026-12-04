"""Offline checks for scripts/paypal_sandbox_verify.py. No network."""
import importlib.util
from pathlib import Path

from clipper.paypal import PayPalError

ROOT = Path(__file__).resolve().parent.parent


def _script():
    spec = importlib.util.spec_from_file_location(
        "paypal_sandbox_verify", ROOT / "scripts" / "paypal_sandbox_verify.py",
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class _FakeClient:
    def __init__(self, **kwargs):
        assert kwargs["env"] == "sandbox"
        assert kwargs["base_url"] == "https://api-m.sandbox.paypal.com"
        assert kwargs["client_id"] == "client-id-value"
        assert kwargs["secret"] == "super-secret-value"
        self.kwargs = kwargs
        self.receiver = None

    def authenticate(self):
        return None

    def create_payout(self, **kwargs):
        self.receiver = kwargs["receiver"]
        return {"payout_batch_id": "BATCH-1", "batch_status": "PENDING", "items": []}

    def poll_payout(self, payout_batch_id, **kwargs):
        assert payout_batch_id == "BATCH-1"
        return {
            "payout_batch_id": payout_batch_id,
            "batch_status": "SUCCESS",
            "items": [{"payout_item_id": "ITEM-1", "transaction_status": "SUCCESS"}],
        }


def _env(monkeypatch):
    monkeypatch.setenv("PAYPAL_CLIENT_ID", "client-id-value")
    monkeypatch.setenv("PAYPAL_CLIENT_SECRET", "super-secret-value")
    monkeypatch.setenv("PAYPAL_SANDBOX_RECEIVER", "sb-receiver@personal.example.com")
    monkeypatch.delenv("PAYPAL_ENV", raising=False)
    monkeypatch.delenv("PAYPAL_SANDBOX_TIMEOUT", raising=False)


def test_missing_credentials_exit_nonzero(monkeypatch, capsys):
    monkeypatch.delenv("PAYPAL_CLIENT_ID", raising=False)
    monkeypatch.delenv("PAYPAL_CLIENT_SECRET", raising=False)
    code = _script().main()
    err = capsys.readouterr().err
    assert code == 2
    assert "PAYPAL_CLIENT_ID" in err
    assert "super-secret" not in err


def test_live_env_is_refused(monkeypatch, capsys):
    _env(monkeypatch)
    monkeypatch.setenv("PAYPAL_ENV", "live")
    code = _script().main()
    assert code == 2
    assert "sandbox" in capsys.readouterr().err


def test_script_prints_ids_and_statuses_only(monkeypatch, capsys):
    _env(monkeypatch)
    mod = _script()
    monkeypatch.setattr(mod, "PayPalClient", _FakeClient)
    assert mod.main() == 0
    captured = capsys.readouterr()
    text = captured.out + captured.err
    assert "oauth=ok" in captured.out
    assert "payout_batch_id=BATCH-1" in captured.out
    assert "batch_status=SUCCESS" in captured.out
    assert "payout_item_id=ITEM-1" in captured.out
    assert "transaction_status=SUCCESS" in captured.out
    assert "super-secret-value" not in text
    assert "client-id-value" not in text
    assert "sb-receiver@personal.example.com" not in text


def test_paypal_error_is_redacted(monkeypatch, capsys):
    _env(monkeypatch)

    class Boom(_FakeClient):
        def authenticate(self):
            raise PayPalError("token failed for super-secret-value")

    mod = _script()
    monkeypatch.setattr(mod, "PayPalClient", Boom)
    assert mod.main() == 1
    err = capsys.readouterr().err
    assert "super-secret-value" not in err
    assert "[redacted]" in err


def test_processing_batch_with_successful_items_exits_zero(monkeypatch, capsys):
    _env(monkeypatch)

    class Processing(_FakeClient):
        def poll_payout(self, payout_batch_id, **kwargs):
            assert kwargs["timeout"] == 120
            return {
                "payout_batch_id": "C5CYBCG7X4HT4",
                "batch_status": "PROCESSING",
                "items": [{"payout_item_id": "YMXXQ2CNET636", "transaction_status": "SUCCESS"}],
            }

    mod = _script()
    monkeypatch.setattr(mod, "PayPalClient", Processing)
    assert mod.main() == 0
    out = capsys.readouterr().out
    assert "payout_batch_id=C5CYBCG7X4HT4" in out
    assert "batch_status=PROCESSING" in out
    assert "payout_item_id=YMXXQ2CNET636" in out
    assert "transaction_status=SUCCESS" in out
    assert "super-secret-value" not in out


def test_unsuccessful_final_status_exits_nonzero(monkeypatch, capsys):
    _env(monkeypatch)

    class Denied(_FakeClient):
        def poll_payout(self, payout_batch_id, **kwargs):
            return {"payout_batch_id": payout_batch_id, "batch_status": "DENIED", "items": []}

    mod = _script()
    monkeypatch.setattr(mod, "PayPalClient", Denied)
    assert mod.main() == 1
    out = capsys.readouterr().out
    assert "batch_status=DENIED" in out
    assert "super-secret-value" not in out

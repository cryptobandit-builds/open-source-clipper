"""Live PayPal sandbox check. Skipped unless the sandbox app and a receiver are configured.

No network unless ``PAYPAL_CLIENT_ID``, ``PAYPAL_CLIENT_SECRET``, and
``PAYPAL_SANDBOX_RECEIVER`` are all set.
"""
import importlib.util
import os
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
_HAS_PAYPAL = bool(
    os.environ.get("PAYPAL_CLIENT_ID")
    and os.environ.get("PAYPAL_CLIENT_SECRET")
    and os.environ.get("PAYPAL_SANDBOX_RECEIVER")
)


def _script():
    spec = importlib.util.spec_from_file_location(
        "paypal_sandbox_verify", ROOT / "scripts" / "paypal_sandbox_verify.py",
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.mark.skipif(
    not _HAS_PAYPAL,
    reason="PAYPAL_CLIENT_ID, PAYPAL_CLIENT_SECRET, and PAYPAL_SANDBOX_RECEIVER are not all set",
)
def test_paypal_sandbox_verify_live(capsys):
    """OAuth, create a sandbox payout, and poll to a final status."""
    code = _script().main()
    captured = capsys.readouterr()
    text = captured.out + captured.err
    assert os.environ["PAYPAL_CLIENT_ID"] not in text
    assert os.environ["PAYPAL_CLIENT_SECRET"] not in text
    assert os.environ["PAYPAL_SANDBOX_RECEIVER"] not in text
    assert "oauth=ok" in captured.out
    assert code == 0, captured.err

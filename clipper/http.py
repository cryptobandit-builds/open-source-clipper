"""Tiny JSON-over-HTTP helper (stdlib only) used by every outbound integration.

Keeping a single choke point makes the integrations easy to mock in tests:
patch ``clipper.http.request_json`` (or pass ``http=`` to a client) and no
network call is ever made.
"""
from __future__ import annotations

import json
import time
import urllib.error
import urllib.parse
import urllib.request

from .errors import HTTPRequestError

RETRY_STATUSES = {429, 500, 502, 503, 504}
_sleep = time.sleep  # patched in tests


def build_url(url: str, params: dict | None = None) -> str:
    if not params:
        return url
    clean = {k: v for k, v in params.items() if v is not None and v != "" and v != []}
    if not clean:
        return url
    query = urllib.parse.urlencode(
        {k: (",".join(map(str, v)) if isinstance(v, (list, tuple)) else v) for k, v in clean.items()}
    )
    return f"{url}{'&' if '?' in url else '?'}{query}"


def request_json(method: str, url: str, *, headers: dict | None = None, params: dict | None = None,
                 body: dict | None = None, form: dict | None = None, timeout: float = 60.0,
                 retries: int = 2) -> dict:
    """Send a JSON (or form) request and return the decoded JSON response.

    ``form`` is for OAuth-style ``application/x-www-form-urlencoded`` bodies
    (PayPal's token endpoint). Pass ``body`` or ``form``, not both.

    Retries 429/5xx and network errors with a short exponential backoff.
    Raises :class:`HTTPRequestError` (never leaks the request headers, which
    may carry API keys).
    """
    if form is not None and body is not None:
        raise ValueError("pass only one of body or form")
    full_url = build_url(url, params)
    data = None
    content_type = None
    if form is not None:
        data = urllib.parse.urlencode(form).encode("utf-8")
        content_type = "application/x-www-form-urlencoded"
    elif body is not None:
        data = json.dumps(body).encode("utf-8")
        content_type = "application/json"
    hdrs = {"Accept": "application/json", "User-Agent": "open-source-clipper/2"}
    if content_type:
        hdrs["Content-Type"] = content_type
    hdrs.update(headers or {})
    attempt = 0
    while True:
        req = urllib.request.Request(full_url, data=data, headers=hdrs, method=method.upper())
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8")
            return json.loads(raw) if raw.strip() else {}
        except urllib.error.HTTPError as e:
            text = ""
            try:
                text = e.read().decode("utf-8", "replace")[:2000]
            except Exception:
                pass
            if e.code in RETRY_STATUSES and attempt < retries:
                attempt += 1
                _sleep(min(8.0, 2 ** (attempt - 1)))
                continue
            raise HTTPRequestError(f"HTTP {e.code} from {_host(full_url)}: {text[:300]}",
                                   status=e.code, body=text, url=_redact(full_url)) from e
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            if attempt < retries:
                attempt += 1
                _sleep(min(8.0, 2 ** (attempt - 1)))
                continue
            raise HTTPRequestError(f"Network error calling {_host(full_url)}: {e}", url=_redact(full_url)) from e
        except json.JSONDecodeError as e:
            raise HTTPRequestError(f"Non-JSON response from {_host(full_url)}", url=_redact(full_url)) from e


def _host(url: str) -> str:
    return urllib.parse.urlparse(url).netloc or url


def _redact(url: str) -> str:
    parsed = urllib.parse.urlparse(url)
    return f"{parsed.scheme}://{parsed.netloc}{parsed.path}"

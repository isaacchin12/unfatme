"""
Telegram WebApp initData validation.

Production: validates the HMAC-SHA256 signature per the Telegram spec.
  - secret_key = HMAC-SHA256(key="WebAppData", data=bot_token)
  - expected_hash = HMAC-SHA256(key=secret_key, data=data_check_string)
  - data_check_string = sorted key=value pairs joined by newlines, with hash removed.
  - Values are URL-decoded before building the data-check-string (parse_qsl).

The loopback-only development launcher can configure a disposable test user.
"""

from __future__ import annotations

import hashlib
import hmac as _hmac
import json
import logging
import os
import time
from urllib.parse import parse_qsl

from fastapi import Header, HTTPException, Request, status

# Read at import time. .env must be loaded before this module is imported.
# .strip() guards against a trailing newline in the Railway env var, which would
# corrupt the HMAC secret while still working for the Bot API connection.
_BOT_TOKEN: str = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()

_log = logging.getLogger("calorie.auth")


def require_bot_token() -> None:
    if not _BOT_TOKEN.strip():
        raise RuntimeError("TELEGRAM_BOT_TOKEN is required")


def _validate_raw(raw: str) -> dict | None:
    """Parse and validate initData. Returns the user dict or None on failure.

    Telegram URL-encodes each field value (encodeURIComponent) and signs the
    data-check-string built from the *decoded* values. parse_qsl decodes both
    keys and values, matching exactly what Telegram signed.
    """
    if not _BOT_TOKEN.strip():
        return None

    try:
        pairs: dict[str, str] = dict(parse_qsl(raw, strict_parsing=True))
    except Exception:
        return None

    received_hash = pairs.pop("hash", None)
    if not received_hash:
        _log.warning("initData missing hash field")
        return None

    # Reject stale auth (24-hour window).
    try:
        age = time.time() - int(pairs.get("auth_date", "0"))
    except ValueError:
        return None
    if age > 86400:
        _log.warning("initData stale: age=%ds", int(age))
        return None

    data_check = "\n".join(f"{k}={v}" for k, v in sorted(pairs.items()))
    secret = _hmac.new(b"WebAppData", _BOT_TOKEN.encode(), hashlib.sha256).digest()
    expected = _hmac.new(secret, data_check.encode(), hashlib.sha256).hexdigest()

    if not _hmac.compare_digest(expected.encode(), received_hash.encode()):
        _log.warning("initData HMAC mismatch")
        return None

    try:
        # pairs["user"] is already URL-decoded by parse_qsl -- parse it directly.
        return json.loads(pairs.get("user", "{}"))
    except Exception:
        return None


async def get_user_id(
    request: Request,
    x_init_data: str | None = Header(default=None),
) -> int:
    """Return the authenticated Telegram user ID."""
    dev_user = getattr(request.app.state, "local_dev_user", None)
    if (dev_user is not None and request.client is not None
            and request.client.host == "127.0.0.1" and x_init_data is not None):
        return dev_user

    if not _BOT_TOKEN.strip():
        raise HTTPException(status_code=503, detail="auth_unavailable")

    if not x_init_data:
        _log.warning("X-Init-Data header missing or empty")
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="missing_init_data",
        )

    user = _validate_raw(x_init_data)
    if not isinstance(user, dict) or type(user.get("id")) is not int:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="invalid_init_data",
        )

    return user["id"]

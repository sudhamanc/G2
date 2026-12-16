"""The HMAC canonical string for callback signing (design §5, §15 — task
4.1; threat-model T-3/T-4).

``X-Galaxy-Signature`` = HMAC-SHA256 over ``"<X-Galaxy-Timestamp>.<raw
body>"`` with the **registry entry's** callback secret in the hub-managed
namespace ``galaxy/dev/integration-hub/registry/<systemId>/callback-hmac``.

``X-Galaxy-Timestamp`` is **Unix epoch seconds** (a decimal-integer string)
— the hub's callback receiver parses it as ``int()`` and applies its 5-minute
replay window with a constant-time compare; an ISO 8601 value fails
``int()`` and is rejected 401 (the m-1074 lesson — the delivered NRM
``sign_callback`` convention).

The secret is read at delivery time from Secrets Manager and is **never
logged, cached or returned** (T-8); the dispatcher role reads only this
secret — never the api-key, never any receiver secret (the split-secret
topology, TM-IS-01 precedent).
"""

from __future__ import annotations

import hashlib
import hmac
import time

__all__ = ["canonical_string", "sign_callback"]


def canonical_string(timestamp: str, raw_body: str) -> str:
    """The signed canonical string ``"<timestamp>.<raw body>"``."""
    return f"{timestamp}.{raw_body}"


def sign_callback(
    *, body: str, secret: str, timestamp: str | None = None
) -> tuple[str, str]:
    """The ``(timestamp, signature)`` pair for one raw body.

    The timestamp defaults to the current **Unix epoch seconds** (decimal
    string — the hub receiver's ``int()`` parse contract).
    """
    ts = timestamp if timestamp is not None else str(int(time.time()))
    signature = hmac.new(
        secret.encode("utf-8"),
        canonical_string(ts, body).encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    return ts, signature

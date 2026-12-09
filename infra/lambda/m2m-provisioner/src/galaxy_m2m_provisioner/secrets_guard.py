"""Secret hygiene for the M2M-provisioning custom resource (TM-06).

The custom resource reads a ``ClientSecret`` from the Cognito API and writes it
straight to Secrets Manager. This module mirrors ``galaxy_common.secrets``
(the custom resource is standalone and cannot import py-common) so the log path
runs **redaction** and the CloudFormation response path runs
**assert_no_secrets** — a secret-shaped value is never logged, never returned to
CloudFormation, never echoed in an error (threat model TM-06 / T-17).

Pattern-based detection is deliberately broad and fail-closed: a false positive
blocks the write (the safe direction) rather than leaking. It is not exhaustive
(accepted limitation, recorded in the threat model).
"""

from __future__ import annotations

import logging
import re
from collections.abc import Iterator
from typing import Any

__all__ = [
    "REDACTED",
    "SECRET_VALUE_PATTERNS",
    "SENSITIVE_KEY_RE",
    "RedactionFilter",
    "SecretLeakError",
    "assert_no_secrets",
    "redact_text",
]

#: Replacement written in place of a masked secret value.
REDACTED = "***REDACTED***"

#: Keys whose values are sensitive (token/secret/key/password fields).
SENSITIVE_KEY_RE = re.compile(
    r"(authorization|proxy-authorization|cookie|set-cookie|x-api-key|api[-_]?key|"
    r"token|access[-_]?token|refresh[-_]?token|secret|client[-_]?secret|password|"
    r"private[-_]?key|credential)",
    re.IGNORECASE,
)

# Masks `key=value` / `"key": "value"` shapes inside a message string where the
# key is sensitive. Group 1 is the key+separator (kept), group 2 the value (masked).
_SENSITIVE_MSG_RE = re.compile(
    r"((?:authorization|proxy-authorization|cookie|set-cookie|x-api-key|api[-_]?key|"
    r"token|access[-_]?token|refresh[-_]?token|secret|client[-_]?secret|password|"
    r'private[-_]?key|credential)["\']?\s*[:=]\s*["\']?)'
    r"([^\s\"',;}]+)",
    re.IGNORECASE,
)

#: Secret value shapes the payload guard rejects (fail-closed).
SECRET_VALUE_PATTERNS: tuple[re.Pattern[str], ...] = (
    # AWS access key id (e.g. AKIA…).
    re.compile(r"(?<![A-Z0-9])(?:AKIA|ASIA)[0-9A-Z]{16}"),
    # AWS secret access key — a 40-char base64-alphabet token as a standalone
    # word. Deliberately broad: the guard is fail-closed, so a false positive
    # blocks the write (safe direction) rather than leaking.
    re.compile(r"(?<![A-Za-z0-9/+=])[A-Za-z0-9/+=]{40}(?![A-Za-z0-9/+=])"),
    # Bearer tokens.
    re.compile(r"Bearer\s+[A-Za-z0-9\-._~+/]{16,}={0,2}"),
    # password/secret/token/api_key = value shapes.
    re.compile(
        r'"?(?:password|secret|token|api[_-]?key)"?\s*[:=]\s*"?[^\s",}]{6,}',
        re.IGNORECASE,
    ),
)


class SecretLeakError(Exception):
    """Raised when a payload that looks like it carries a secret is rejected.

    The message never includes the offending value — only that a secret-shaped
    value was detected (fail-closed, no echo).
    """

    def __init__(self, context: str) -> None:
        self.context = context
        super().__init__(
            f"secret-shaped value detected in {context}; refusing to return or "
            "publish the payload (fail-closed)"
        )


class RedactionFilter(logging.Filter):
    """Masks sensitive values on every log record. Never raises.

    Masks (a) record attributes whose key matches :data:`SENSITIVE_KEY_RE` and
    (b) sensitive ``key=value`` / ``"key": "value"`` shapes inside
    ``record.msg``. Attached to the custom resource's logger at import time.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            self._mask_attributes(record)
            self._mask_message(record)
        except Exception:  # noqa: S110, BLE001 - a logging filter must never
            pass  # break logging; masking is best-effort.
        return True

    @staticmethod
    def _mask_attributes(record: logging.LogRecord) -> None:
        for key, value in list(record.__dict__.items()):
            if isinstance(value, str) and SENSITIVE_KEY_RE.search(key):
                record.__dict__[key] = REDACTED

    @staticmethod
    def _mask_message(record: logging.LogRecord) -> None:
        if isinstance(record.msg, str):
            record.msg = _SENSITIVE_MSG_RE.sub(r"\1" + REDACTED, record.msg)


def _iter_strings(value: Any) -> Iterator[str]:
    """Yield every string nested in ``value`` (dicts, lists, tuples)."""
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for key, item in value.items():
            if isinstance(key, str):
                yield key
            yield from _iter_strings(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            yield from _iter_strings(item)


def redact_text(text: str) -> str:
    """Mask secret-shaped content in a free-text string (for error logging).

    Fail-closed: if the text matches any :data:`SECRET_VALUE_PATTERNS` shape the
    whole string is replaced, otherwise sensitive ``key=value`` shapes are
    masked. Used to log an exception's type+message without ever writing a
    secret to CloudWatch (the RedactionFilter only masks ``record.msg``, not
    ``record.args`` or tracebacks, so error text is redacted here first).
    """
    if not isinstance(text, str):
        return text
    for pattern in SECRET_VALUE_PATTERNS:
        if pattern.search(text):
            return "[redacted: secret-shaped content]"
    return _SENSITIVE_MSG_RE.sub(r"\1" + REDACTED, text)


def assert_no_secrets(payload: dict[str, Any], *, context: str = "payload") -> None:
    """Raise :class:`SecretLeakError` if any string in ``payload`` looks secret.

    Called by the custom resource **before** the CloudFormation response is
    sent — a response that looks like it carries a secret is never returned
    (fail-closed; threat model TM-06 / T-17).
    """
    for text in _iter_strings(payload):
        for pattern in SECRET_VALUE_PATTERNS:
            if pattern.search(text):
                raise SecretLeakError(context)

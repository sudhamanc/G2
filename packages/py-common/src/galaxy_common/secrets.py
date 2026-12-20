"""Secret hygiene: redaction filter and fail-closed payload guard.

Layering (design: secrets, HLD decision 6):

- the handler factory never logs raw events/headers (only method/path);
- :class:`RedactionFilter` masks known sensitive keys on every log record;
- the error model has no field that carries exception text;
- :func:`assert_no_secrets` **rejects** (raises) payloads matching secret
  patterns rather than publishing them.

The library never reads or stores secret values — only Secrets Manager ARNs
are referenced (AGENTS.md §8.5).

**Accepted limitation (HLD Risks, TM-03):** pattern-based redaction is not
exhaustive. The pattern set is deliberately broad and fail-closed — a false
positive blocks the write (the safe direction) rather than leaking. The
stronger guarantee (secrets never enter code paths that log) is enforced by
the §8.5 rules and the security review.
"""

from __future__ import annotations

import logging
import re
from typing import Any

__all__ = [
    "REDACTED",
    "SECRET_VALUE_PATTERNS",
    "SENSITIVE_KEY_RE",
    "RedactionFilter",
    "SecretLeakError",
    "assert_no_secrets",
]

#: Replacement written in place of a masked secret value.
REDACTED = "***REDACTED***"

#: Keys whose values are sensitive (headers, token/secret/key/password fields).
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

# TM-03: AWS secret access key — a 40-char base64-alphabet token as a standalone
# word. Deliberately broad: the guard is fail-closed, so a false positive blocks
# the write (safe direction) rather than leaking. The accepted-limitation note
# above stays: pattern detection is not exhaustive.
#
# Narrowing (test-1): a URL *path* is also a run of base64-alphabet characters
# and a 40-char path segment is indistinguishable from a real secret by regex
# alone, so ``assert_no_secrets`` skips THIS pattern for URL strings (any string
# containing ``://``). Every other pattern — access-key id, bearer token,
# key=value secret — still fires on URLs, so a secret smuggled into a URL query
# or an ``AKIA…`` id is still caught. This stops response ``href`` URLs from
# tripping the guard and failing closed into a 500.
_BARE_SECRET_TOKEN_RE = re.compile(
    r"(?<![A-Za-z0-9/+=])[A-Za-z0-9/+=]{40}(?![A-Za-z0-9/+=])"
)

# password/secret/token/api_key = value shapes (named so ``assert_no_secrets``
# can exempt ARN strings from THIS pattern only — see the ARN note below).
_SECRET_KV_RE = re.compile(
    r'"?(?:password|secret|token|api[_-]?key)"?\s*[:=]\s*"?[^\s",}]{6,}',
    re.IGNORECASE,
)

#: Secret value shapes the payload guard rejects (fail-closed).
SECRET_VALUE_PATTERNS: tuple[re.Pattern[str], ...] = (
    # AWS access key id (e.g. AKIA…).
    re.compile(r"(?<![A-Z0-9])(?:AKIA|ASIA)[0-9A-Z]{16}"),
    # TM-03: AWS secret access key (see narrowing note above).
    _BARE_SECRET_TOKEN_RE,
    # Bearer tokens.
    re.compile(r"Bearer\s+[A-Za-z0-9\-._~+/]{16,}={0,2}"),
    # password/secret/token/api_key = value shapes.
    _SECRET_KV_RE,
)


# A well-formed AWS ARN (IH-01): a structural *reference* — including a Secrets
# Manager ARN, whose ``secret:<name>`` segment would otherwise match the
# secret=value pattern above. The library only ever references secrets by ARN
# (module docstring; AGENTS.md §8.5), so an ARN string is exempt from the
# secret=value pattern in ``assert_no_secrets`` — the same structural exemption
# URLs get from the bare-token pattern. The exemption is exact-string: the whole
# string must be an ARN, so a real secret value (which is not a well-formed
# ``arn:…`` string) is still caught, and a secret smuggled next to an ARN
# (e.g. ``"arn:… password=hunter2"``) still matches.
_ARN_RE = re.compile(
    r"arn:aws[a-zA-Z0-9-]*:[a-z0-9-]+:[a-z0-9-]*:(?:[0-9]{12})?:"
    r"[A-Za-z0-9/._+=@:%-]+",
    re.IGNORECASE,
)


def _is_aws_arn(text: str) -> bool:
    """True when the string is a well-formed AWS ARN (a reference, not a value)."""
    return bool(_ARN_RE.fullmatch(text.strip()))


# SR-PD-1 (m-2384): a SigV4 **presigned** S3 URL embeds two ephemeral bearer
# credential shapes that are not secret *leaks*: the access-key id inside
# ``X-Amz-Credential=ASIA…`` (matches the AKIA/ASIA pattern) and the session
# token inside ``X-Amz-Security-Token=…`` (matches the ``token=value`` KV
# pattern). The marker ``X-Amz-Signature=`` gates the exemption: only a string
# carrying the SigV4 presigned marker gets the exemption. For such strings the
# three SigV4 parameter assignments are *scrubbed* before the patterns run —
# the exemption applies to the SigV4 parameter values only, never to the rest
# of the string, so a genuine secret smuggled into the same URL (e.g.
# ``&password=hunter2``) or into any other payload field still fails closed.
# The stored presigned URL is the accepted T-I6 residual (dead after 15 min,
# principal-scoped); the URL already skips the bare-token pattern via the
# ``://`` exemption.
_SIGV4_PRESIGNED_MARKER = "X-Amz-Signature="

_SIGV4_PARAM_RE = re.compile(
    r"X-Amz-(?:Credential|Security-Token|Signature)=[^\s&\"']*",
    re.IGNORECASE,
)


def _is_sigv4_presigned(text: str) -> bool:
    """True when the string carries the SigV4 presigned-URL marker."""
    return _SIGV4_PRESIGNED_MARKER in text


def _scrub_sigv4_params(text: str) -> str:
    """Remove the SigV4 presigned parameter assignments (credential, session
    token, signature) so the credential-shape patterns cannot fire on the
    ephemeral bearer values. Only these three exact parameter names are
    removed; everything else in the string is checked unchanged."""
    return _SIGV4_PARAM_RE.sub("", text)


def _is_url_or_path(text: str) -> bool:
    """True when the string is a URL or an absolute path.

    Response ``href`` values are TMF resource links — full ``https://`` URLs or
    absolute paths like ``/tmf-api/identityAccessManagement/v1/user/{id}``. Their
    path segments are base64-alphabet runs that the bare-40-char secret pattern
    cannot tell from a real secret (e.g. ``api/identityAccessManagement/v1/user/new``
    is exactly 40 chars), so ``assert_no_secrets`` skips that one pattern for
    these structural strings. Every other pattern still applies, and a real
    secret access key stored as a field value does not start with ``/`` or carry
    ``://``, so it is still caught.
    """
    return "://" in text or text.startswith("/")


class SecretLeakError(Exception):
    """Raised when a payload that looks like it carries a secret is rejected.

    The message never includes the offending value — only that a secret-shaped
    value was detected (fail-closed, no echo).
    """

    def __init__(self, context: str) -> None:
        self.context = context
        super().__init__(
            f"secret-shaped value detected in {context}; refusing to store or publish "
            "the payload (fail-closed)"
        )


class RedactionFilter(logging.Filter):
    """Masks sensitive values on every log record. Never raises.

    Masks (a) record attributes whose key matches :data:`SENSITIVE_KEY_RE` and
    (b) sensitive ``key=value`` / ``"key": "value"`` shapes inside
    ``record.msg``. Attached to the Powertools logger handler by
    ``setup_observability()``.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            self._mask_attributes(record)
            self._mask_message(record)
        except Exception:  # noqa: S110, BLE001 - a logging filter must never
            pass  # break logging; masking is best-effort (design: secrets).
        return True

    @staticmethod
    def _mask_attributes(record: logging.LogRecord) -> None:
        for key, value in list(record.__dict__.items()):
            if isinstance(value, str) and SENSITIVE_KEY_RE.search(key):
                record.__dict__[key] = REDACTED

    @staticmethod
    def _mask_message(record: logging.LogRecord) -> None:
        # Masking the format string while %-args are present would desync the
        # placeholders and break formatting, so the message is only rewritten
        # when there are no args. Secrets must never be passed as log args in
        # the first place (factory rule: log method/path only); structured
        # extras are masked unconditionally by _mask_attributes.
        if record.args:
            return
        if not isinstance(record.msg, str):
            return
        # (b) sensitive key=value / "key": "value" shapes.
        masked = _SENSITIVE_MSG_RE.sub(lambda m: m.group(1) + REDACTED, record.msg)
        # Also mask bare secret-shaped tokens (e.g. a 40-char AWS secret access
        # key not written as key=value) — fail-closed, safe direction.
        for pattern in SECRET_VALUE_PATTERNS:
            masked = pattern.sub(REDACTED, masked)
        record.msg = masked


def _iter_strings(value: Any) -> Any:
    """Yield every string nested in a payload (dict keys, dict values, list items)."""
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


def assert_no_secrets(
    payload: dict[str, Any],
    *,
    context: str = "payload",
    skip_bare_token_for: frozenset[str] | set[str] | None = None,
) -> None:
    """Raise :class:`SecretLeakError` if any string in the payload looks secret.

    Called by ``OutboxWriter.write`` **before** any row is written and by the
    idempotency store **before** the response body is persisted — a payload
    that looks like it carries a secret is never published, never stored
    (fail-closed; threat model T-6). ``context`` names the surface in the error.

    ``skip_bare_token_for`` (board ruling m-0030/m-0031) lists **controlled
    catalog identifier values** — exact strings whose bare-token shape is a
    known false positive (e.g. a 40-character TMF event name such as
    ``ProductSpecificationLifecycleChangeEvent``). The bare-40-char token
    pattern is skipped **only** for those exact values; **every other
    pattern** (prefixed AWS key ids, Bearer tokens, ``key=value`` secret
    shapes) still applies everywhere, and the default (empty skip set) keeps
    the behaviour for all other callers unchanged.

    A string that is a well-formed AWS ARN (IH-01) is exempt from the
    ``key=value`` secret pattern only — an ARN is a structural *reference*
    (a Secrets Manager ARN's ``secret:<name>`` segment is not a secret value),
    exactly as URLs are exempt from the bare-token pattern. The exemption is
    exact-string, so real secret values are still caught.

    A string carrying the SigV4 presigned marker ``X-Amz-Signature=`` (SR-PD-1,
    board m-2384) is checked with its ``X-Amz-Credential`` /
    ``X-Amz-Security-Token`` / ``X-Amz-Signature`` parameter assignments
    scrubbed: a presigned S3 URL's access-key id and session token are the
    ephemeral bearer credential whose storage is the accepted T-I6 residual,
    not a secret leak. The scrub is parameter-scoped — every other pattern
    keeps firing on the rest of the string, so a genuine secret smuggled into
    the same URL or into any other field still fails closed.
    """
    skip = skip_bare_token_for or frozenset()
    for text in _iter_strings(payload):
        # A URL or absolute path (response hrefs) is a base64-alphabet run that
        # the bare-40-char secret pattern cannot tell from a real secret
        # (test-1); skip that one pattern for those strings. All other patterns
        # still apply. Controlled identifiers (skip set) are skipped the same
        # way — only for the bare-token pattern.
        skip_bare_token = _is_url_or_path(text) or text in skip
        # IH-01: a well-formed AWS ARN is a structural reference (the library
        # never stores secret *values*, only Secrets Manager ARNs), so the
        # secret=value pattern is skipped for ARN strings. Every other pattern
        # still applies, and the exemption is exact-string (see _ARN_RE).
        is_arn = _is_aws_arn(text)
        # SR-PD-1: a SigV4-presigned string (marker-gated) is checked with its
        # ephemeral SigV4 parameter assignments scrubbed — the credential id
        # and session token are the accepted T-I6 bearer residual, not leaks.
        # The scrub is parameter-scoped: a genuine secret elsewhere in the same
        # string (or in any other field) still matches and fails closed.
        check_text = _scrub_sigv4_params(text) if _is_sigv4_presigned(text) else text
        for pattern in SECRET_VALUE_PATTERNS:
            if skip_bare_token and pattern is _BARE_SECRET_TOKEN_RE:
                continue
            if is_arn and pattern is _SECRET_KV_RE:
                continue
            if pattern.search(check_text):
                raise SecretLeakError(context)

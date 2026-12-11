"""Export-stage masking hook (design › Masking).

``galaxy_mask_otel_spans`` is the Python ``mask_otel_spans`` hook: it runs at
export on raw OTel span attributes, so it also covers spans from the
third-party ADK instrumentation (the legacy ``mask`` hook does not).

**Fail-closed (TM-LF-01):** an internal error RAISES — the Langfuse SDK then
drops the whole export batch (verified against the current masking docs: "If
``mask_otel_spans`` raises an exception … Langfuse drops the whole export
batch"). Losing observability is acceptable; leaking is not. There is
deliberately NO try/except in this module.

The pattern list :data:`MASK_PATTERNS` is the **shared artifact** mirrored
verbatim in the factory plugin's ``masking.ts`` (task 3.2) and cited by both
READMEs (task 6.1). Order ids, correlation ids and user ids are NOT masked
(they are the correlation contract and are not secret — the pattern list does
not match their shapes).
"""

from __future__ import annotations

import json
import re
from typing import Any, NamedTuple

from langfuse.types import (
    MaskOtelSpansParams,
    MaskOtelSpansResult,
    OtelSpanIdentifier,
    OtelSpanPatch,
)

# ``[secret:NAME]`` placeholder form passes through untouched (design › Masking
# › "Placeholder handling": the form survives ANYWHERE in a value; opencode's
# secret mechanism already substitutes values in tool output). Non-anchored and
# mirrored verbatim from the plugin's ``PLACEHOLDER_RE`` (masking.ts) — the
# character class includes ``.`` for parity. Whole-value passthrough uses
# ``fullmatch``; embedded placeholders are protected via inert tokens.
_PLACEHOLDER_RE = re.compile(r"\[secret:[A-Za-z0-9_.-]+\]")

# Inert token standing in for a placeholder while patterns run (mirrors the
# plugin's ``placeholderToken``). Masking patterns cannot match these: they
# contain no keyword, ``:=`` or 40-char base64-alphabet run.
_TOKEN_RE = re.compile(r"\x00(\d+)\x00")

# ``langfuse.*.metadata.*`` keys hold JSON-encoded values in SDK v5 (masking
# docs): decode, mask recursively, re-encode.
_METADATA_KEY_RE = re.compile(r"^langfuse\..+\.metadata\..+")


class MaskPattern(NamedTuple):
    """One masking rule: name, compiled regex, replacement, and gating flags."""

    name: str
    pattern: re.Pattern[str]
    replacement: str
    pii_only: bool = False
    """Only applied when mask_pii is True (patterns 9–10)."""

    skip_for_urls: bool = False
    """Skipped for strings containing "://" (pattern 8; py-common TM-03
    narrowing — connection strings are pattern 6's job)."""


MASK_PATTERNS: tuple[MaskPattern, ...] = (
    # 1. Langfuse public key.
    MaskPattern(
        "langfuse-public-key",
        re.compile(r"pk-lf-[A-Za-z0-9-]{8,}"),
        "[REDACTED LANGFUSE PUBLIC KEY]",
        False,
        False,
    ),
    # 2. Langfuse secret key.
    MaskPattern(
        "langfuse-secret-key",
        re.compile(r"sk-lf-[A-Za-z0-9-]{8,}"),
        "[REDACTED LANGFUSE SECRET KEY]",
        False,
        False,
    ),
    # 3. AWS access key id.
    MaskPattern(
        "aws-access-key-id",
        re.compile(r"(AKIA|ASIA)[0-9A-Z]{16}"),
        "[REDACTED AWS ACCESS KEY ID]",
        False,
        False,
    ),
    # 4. Bearer token.
    MaskPattern(
        "bearer-token",
        re.compile(r"Bearer\s+[A-Za-z0-9\-._~+/]{16,}={0,2}"),
        "Bearer [REDACTED]",
        False,
        False,
    ),
    # 5. Keyword-embedded key=value secrets (TM-LF-02 extension): the keyword
    # may carry word characters before and after it, so "SecretString": "…",
    # AWS_SECRET_ACCESS_KEY=… and client_secret: … all match. The key is kept
    # (group 1), the value replaced.
    MaskPattern(
        "keyword-secret-value",
        re.compile(
            r"(?i)([\w.-]*(?:password|passwd|pwd|secret|token|api[_-]?key|"
            r"client[_-]?secret|access[_-]?key|credential|private[_-]?key)[\w.-]*"
            r"[\"']?\s*[:=]\s*[\"']?)[^\s\"',}]{6,}"
        ),
        r"\1[REDACTED]",
        False,
        False,
    ),
    # 6. Connection-string credentials (TM-LF-02 extension): redact the
    # password in scheme://user:pass@host (postgres, mysql, amqp, https, …).
    MaskPattern(
        "connection-string-credential",
        re.compile(r"(?i)([a-z][a-z0-9+.-]*:\/\/[^\/\s:@]+:)[^@\s\/]+(@)"),
        r"\1[REDACTED]\2",
        False,
        False,
    ),
    # 7. PEM private-key block (TM-LF-02 extension).
    MaskPattern(
        "pem-private-key",
        re.compile(
            r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----"
        ),
        "[REDACTED PRIVATE KEY]",
        False,
        False,
    ),
    # 8. Bare 40-char base64-alphabet token (AWS secret access key shape),
    # skipped for strings containing "://" (same narrowing as py-common TM-03;
    # connection strings are handled by pattern 6).
    MaskPattern(
        "bare-secret-token",
        re.compile(r"(?<![A-Za-z0-9/+=])[A-Za-z0-9/+=]{40}(?![A-Za-z0-9/+=])"),
        "[REDACTED]",
        False,
        True,
    ),
    # 9. Email (mask_pii only).
    MaskPattern(
        "email",
        re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b"),
        "[REDACTED EMAIL]",
        True,
        False,
    ),
    # 10. Phone (mask_pii only; the shape from the Langfuse masking docs).
    MaskPattern(
        "phone",
        re.compile(r"\b\d{3}[-. ]?\d{3}[-. ]?\d{4}\b"),
        "[REDACTED PHONE]",
        True,
        False,
    ),
)


def _protect_placeholders(value: str) -> tuple[str, list[str]]:
    """Replace every ``[secret:NAME]`` placeholder with an inert token.

    Mirrors the plugin's ``protectPlaceholders`` (masking.ts): placeholders
    ANYWHERE in the value survive the pattern pass, so pattern 5 (keyword
    secret) cannot mangle ``[secret:LONG_NAME]`` into ``[secret:[REDACTED]``.
    """
    placeholders: list[str] = []

    def _replace(match: re.Match[str]) -> str:
        placeholders.append(match.group(0))
        return f"\x00{len(placeholders) - 1}\x00"

    return _PLACEHOLDER_RE.sub(_replace, value), placeholders


def _restore_placeholders(text: str, placeholders: list[str]) -> str:
    """Swap inert tokens back to their placeholders (mirrors the plugin's
    ``restorePlaceholders``; an out-of-range token restores to empty)."""

    def _replace(match: re.Match[str]) -> str:
        index = int(match.group(1))
        return placeholders[index] if index < len(placeholders) else ""

    return _TOKEN_RE.sub(_replace, text)


def mask_text(value: str, *, mask_pii: bool = True) -> str:
    """Apply MASK_PATTERNS 1–10 in order to one string (no I/O, deterministic).

    ``[secret:NAME]`` placeholders pass through — ANYWHERE in the value, not
    only when the whole value is a placeholder (design › Masking › "Placeholder
    handling"; protect/restore via inert tokens, mirroring the plugin). Pattern
    8 is skipped for strings containing ``://``; patterns 9–10 only run when
    ``mask_pii``.
    """
    if _PLACEHOLDER_RE.fullmatch(value):
        return value
    protected, placeholders = _protect_placeholders(value)
    masked = protected
    for rule in MASK_PATTERNS:
        if rule.pii_only and not mask_pii:
            continue
        if rule.skip_for_urls and "://" in masked:
            continue
        masked = rule.pattern.sub(rule.replacement, masked)
    return _restore_placeholders(masked, placeholders)


def _mask_json_value(value: Any, *, mask_pii: bool) -> Any:
    """Recursively mask string values inside a decoded metadata structure.

    Dict keys are kept (they are structure, not payload); string values — at
    any nesting depth — go through :func:`mask_text`.
    """
    if isinstance(value, str):
        return mask_text(value, mask_pii=mask_pii)
    if isinstance(value, dict):
        return {k: _mask_json_value(v, mask_pii=mask_pii) for k, v in value.items()}
    if isinstance(value, list):
        return [_mask_json_value(v, mask_pii=mask_pii) for v in value]
    return value


def _mask_metadata_value(value: str, *, mask_pii: bool) -> str:
    """JSON-decode a ``langfuse.*.metadata.*`` value, mask, re-encode.

    Fail-closed: a malformed JSON value RAISES (the SDK drops the batch).
    """
    decoded = json.loads(value)
    return json.dumps(_mask_json_value(decoded, mask_pii=mask_pii))


def galaxy_mask_otel_spans(
    *, params: MaskOtelSpansParams, mask_pii: bool = True
) -> MaskOtelSpansResult | None:
    """The Langfuse ``mask_otel_spans`` hook (design › Masking).

    For every span in ``params.spans``, for every string attribute: apply
    MASK_PATTERNS in order (``langfuse.*.metadata.*`` keys are JSON-decoded
    first). Returns sparse ``MaskOtelSpansResult(span_patches=...)`` or
    ``None`` when nothing matched. Synchronous, deterministic, no I/O.
    On internal error: RAISE (fail-closed — the SDK drops the batch).

    ``mask_pii`` gates patterns 9–10; ``setup_tracing`` binds it from
    ``TracingConfig.mask_pii`` via ``functools.partial``.
    """
    patches: dict[OtelSpanIdentifier, OtelSpanPatch] = {}
    for identifier, span in params.spans.items():
        replacements: dict[str, str] = {}
        for key, value in span.attributes.items():
            if not isinstance(value, str):
                continue
            if _PLACEHOLDER_RE.fullmatch(value):
                continue
            if _METADATA_KEY_RE.match(key):
                masked = _mask_metadata_value(value, mask_pii=mask_pii)
            else:
                masked = mask_text(value, mask_pii=mask_pii)
            if masked != value:
                replacements[key] = masked
        if replacements:
            patches[identifier] = OtelSpanPatch(set_attributes=replacements)
    if not patches:
        return None
    return MaskOtelSpansResult(span_patches=patches)

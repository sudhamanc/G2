"""Shared reference-data validation (add-reference-data-management, task 1.1).

One module, two catalog components: the operational reference-data registry
(``product_catalog_reference_data`` / ``service_catalog_reference_data``)
enforces OM-CAT-19 (no catch-all values) and its tiny status state machine
through the functions here, so the rule is literally one implementation in
two places (design › Handlers › "Shared py-common module"; ADR-0021 decision
3 — the reserved list is deliberately **not** API-maintainable).

Catch-all rejection (threat-model **F-1** hardening): matching is
**case-insensitive** on `code` and `name` at create **and** patch, and the
comparison normalizes the input first — NFKC normalization, stripping of
unicode category Cc/Cf characters (zero-width spaces, bidi controls, soft
hyphen), whitespace trim, then casefold. The normalization is
**comparison-only**: stored values are never rewritten, so the
case-sensitive ``UNIQUE (type, code)`` rule is unaffected. Variants such as
``Ｕｎｋｎｏｗｎ`` (fullwidth), ``Gen\\u200beric`` (zero-width space) and
``" Generic "`` (padded) are therefore all rejected.

The reserved-token list is a frozen module constant with an environment
override (``GALAXY_REFERENCE_DATA_RESERVED_TOKENS``, comma-separated) read
on **every call** — tuning the list is a config change, never a code release
(design › Configuration). Malformed entries (empty after normalization) are
ignored, never fatal; unset/empty/all-malformed falls back to the constant.
"""

from __future__ import annotations

import os
import unicodedata
from collections.abc import Mapping

from galaxy_common.tmf import TmfApiError, TmfErrorKind

__all__ = [
    "REFERENCE_STATUS_TRANSITIONS",
    "RESERVED_CATCHALL_TOKENS",
    "RESERVED_TOKENS_ENV_VAR",
    "assert_entry_values_ok",
    "assert_value_ok",
    "next_status",
    "reserved_tokens",
]

#: The environment variable that overrides the reserved catch-all list
#: (comma-separated; read on every call — design › Configuration).
RESERVED_TOKENS_ENV_VAR = "GALAXY_REFERENCE_DATA_RESERVED_TOKENS"

#: The frozen default reserved list (casefolded). OM-CAT-19: a reference-data
#: `code` or `name` matching one of these (case-insensitively, after the F-1
#: normalization) is rejected with a TMF 400 naming the offending value.
RESERVED_CATCHALL_TOKENS: frozenset[str] = frozenset(
    {
        "generic",
        "unknown",
        "n/a",
        "none",
        "other",
        "misc",
        "tbd",
        "various",
        "multiple",
        "all",
        "default",
    }
)

#: The complete status state machine (design › Data model › State machine):
#: `active → retired` is the only transition; there is **no path back** —
#: retirement is final (reactivation is a 409). Re-applying the current
#: status is an idempotent no-op (200, no event), handled by :func:`next_status`.
REFERENCE_STATUS_TRANSITIONS: Mapping[str, frozenset[str]] = {
    "active": frozenset({"retired"}),
    "retired": frozenset(),
}

#: Unicode categories stripped before comparison (F-1): Cc = control
#: characters, Cf = format characters (zero-width space/joiner, bidi
#: controls, soft hyphen, …).
_IGNORED_CATEGORIES = frozenset({"Cc", "Cf"})


def _normalize_for_comparison(value: str) -> str:
    """The F-1 comparison normalization — **never** applied to stored values.

    NFKC normalize (fullwidth ``Ｕｎｋｎｏｗｎ`` → ``Unknown``), strip every
    Cc/Cf character (``Gen\\u200beric`` → ``Generic``), trim surrounding
    whitespace (``" Generic "`` → ``Generic``), then casefold
    (``GENERIC`` → ``generic``).
    """
    normalized = unicodedata.normalize("NFKC", value)
    stripped = "".join(
        char
        for char in normalized
        if unicodedata.category(char) not in _IGNORED_CATEGORIES
    )
    return stripped.strip().casefold()


def reserved_tokens() -> frozenset[str]:
    """The reserved catch-all tokens in force **right now**.

    Reads :data:`RESERVED_TOKENS_ENV_VAR` on every call (low-volume admin
    path — makes the override testable without a module reload). Each entry
    is normalized exactly like a compared value (F-1); entries that are empty
    after normalization are ignored (never fatal). Unset, empty or
    all-malformed input falls back to :data:`RESERVED_CATCHALL_TOKENS`.
    """
    raw = os.environ.get(RESERVED_TOKENS_ENV_VAR, "")
    if not raw.strip():
        return RESERVED_CATCHALL_TOKENS
    tokens = {
        normalized
        for normalized in (_normalize_for_comparison(part) for part in raw.split(","))
        if normalized
    }
    return frozenset(tokens) if tokens else RESERVED_CATCHALL_TOKENS


def assert_value_ok(field: str, value: str) -> None:
    """Reject one field value that is a reserved catch-all token (OM-CAT-19).

    The field-level check behind :func:`assert_entry_values_ok` — the patch
    path uses it for the new `name` alone (`code` is immutable and was
    validated at create). Raises :class:`~galaxy_common.tmf.TmfApiError`
    (VALIDATION → TMF 400, reason ``InvalidInput``) naming the offending
    value; the comparison is the F-1 normalization, the stored value is
    untouched.
    """
    if _normalize_for_comparison(value) in reserved_tokens():
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message=f"Reserved catch-all value '{value}' is not permitted for {field}",
        )


def assert_entry_values_ok(code: str, name: str) -> None:
    """Reject a reserved catch-all `code` or `name` (OM-CAT-19, threat-model F-1).

    Both fields are checked, `code` first (the pinned create order validates
    `code` then `name`). The comparison is the F-1 normalization — casefold,
    NFKC, Cc/Cf strip, trim — so case variants, unicode homoglyph scripts and
    padded values are all caught; the **stored** values are untouched. Raises
    :class:`~galaxy_common.tmf.TmfApiError` (VALIDATION → TMF 400, reason
    ``InvalidInput``) naming the offending value, so the handler stays a thin
    mapper.
    """
    assert_value_ok("code", code)
    assert_value_ok("name", name)


def next_status(current: str, requested: str) -> str:
    """The reference-data status state machine as a pure function.

    - ``requested == current`` → the current status (an idempotent **no-op**:
      200, no event — the command is state-idempotent by domain design);
    - ``active → retired`` → ``retired`` (the only transition; 200 + one
      event via the guarded conditional update);
    - ``retired → active`` → **refused**: raises
      :class:`~galaxy_common.tmf.TmfApiError` (STATE_CONFLICT → TMF 409,
      reason ``StateConflict``), state unchanged, no event;
    - anything else → TMF 400 ``InvalidInput`` (defensive — the contract
      enums reject unknown values at the boundary first).
    """
    if current not in REFERENCE_STATUS_TRANSITIONS:
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message=f"Unknown reference data status '{current}'",
        )
    if requested == current:
        return current
    if requested in REFERENCE_STATUS_TRANSITIONS[current]:
        return requested
    if current == "retired" and requested == "active":
        raise TmfApiError(
            TmfErrorKind.STATE_CONFLICT,
            reason="StateConflict",
            message=(
                "Retired reference data entries cannot be reactivated; "
                "retirement is final"
            ),
        )
    raise TmfApiError(
        TmfErrorKind.VALIDATION,
        reason="InvalidInput",
        message=f"Unknown reference data status '{requested}'",
    )

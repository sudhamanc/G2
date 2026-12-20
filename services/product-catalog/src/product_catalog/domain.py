"""Pure domain logic: lifecycle state machine, versioning, validation rules.

No I/O, no AWS — fully unit-testable (design › Domain model). Every failure
raises a :class:`~galaxy_common.tmf.TmfApiError` with the TMF kind the handler
factory maps to the response status, so the domain owns the *what* (which rule
failed, naming the offending characteristic/key) and the handler factory owns
the *how* (the TMF ``Error`` body).

Three rule groups live here:

- **Lifecycle** (design §3.1): ``ALLOWED_TRANSITIONS`` (draft→test, test→
  active, active→retired; retired terminal). Anything else — including a
  no-op or a backwards move — is a 409 ``StateConflict`` naming
  ``current → target``.
- **Versioning** (design §3.2): ``family_key = slug(family_name)`` (server-
  derived, never caller-controlled); the version number is ``payload.version ??
  max+1`` (the ``max+1`` is computed inside the INSERT transaction by
  :mod:`product_catalog.repository`; a unique violation is a 409
  ``AlreadyProcessed``).
- **Authoring-time validation** (design §3.3/§3.5): characteristic definitions
  (value type, cardinality, constraints) and service-link shape, plus the
  merge-patch mutable-field allowlist (threat-model TM-01).
"""

from __future__ import annotations

import re
import unicodedata
from datetime import datetime
from typing import Any

from galaxy_common.tmf import TmfApiError, TmfErrorKind

__all__ = [
    "ALLOWED_TRANSITIONS",
    "CONTENT_FIELDS",
    "DEFAULT_ENVIRONMENT",
    "EFFECTIVE_DATE_FIELDS",
    "ENVIRONMENTS",
    "IMMUTABLE_AFTER_CREATION",
    "LIFECYCLE_STATES",
    "MUTABLE_FIELDS",
    "SERVICE_LINK_ROLES",
    "VALUE_TYPES",
    "derive_family_key",
    "is_content_edit",
    "next_version_number",
    "slug",
    "validate_characteristics",
    "validate_effective_window",
    "validate_environment",
    "validate_lifecycle_transition",
    "validate_service_links",
    "validate_transition_target",
]

# --------------------------------------------------------------------------
# Lifecycle state machine (design §3.1)
# --------------------------------------------------------------------------

#: The four lifecycle states (project convention; the published TMF620 enum
#: differs — proposal assumption).
LIFECYCLE_STATES: frozenset[str] = frozenset({"draft", "test", "active", "retired"})

#: The only allowed transitions. ``retired`` is terminal (empty set).
ALLOWED_TRANSITIONS: dict[str, set[str]] = {
    "draft": {"test"},
    "test": {"active"},
    "active": {"retired"},
    "retired": set(),
}


def validate_lifecycle_transition(current: str, target: str) -> None:
    """Raise a 409 ``StateConflict`` unless ``current → target`` is allowed.

    The message names ``current → target`` (the spec scenario requires it).
    State is unchanged and no event is written on the failure path (the caller
    never reaches the apply step).
    """
    if target not in ALLOWED_TRANSITIONS.get(current, set()):
        raise TmfApiError(
            TmfErrorKind.STATE_CONFLICT,
            reason="StateConflict",
            message=f"Transition {current} -> {target} is not allowed",
        )


def validate_transition_target(target: Any) -> str:
    """Validate a PATCH ``lifecycleStatus`` value is one of the four states.

    A value outside ``LIFECYCLE_STATES`` is a schema violation (400), not a
    transition conflict — it never names a ``current → target`` pair.
    """
    if not isinstance(target, str) or target not in LIFECYCLE_STATES:
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message=(
                "lifecycleStatus must be one of " + ", ".join(sorted(LIFECYCLE_STATES))
            ),
        )
    return target


# --------------------------------------------------------------------------
# Environments (design D1 / ADR-0026)
# --------------------------------------------------------------------------

#: The catalog environments. Configuration is authored directly only in ``dev``;
#: ``test``/``prod`` receive content exclusively through approved promotions
#: (the dev-only Cedar forbid rejects a create/patch naming another environment).
ENVIRONMENTS: frozenset[str] = frozenset({"dev", "test", "prod"})

#: The environment a version is created in when the payload does not name one
#: (direct authoring is dev-only).
DEFAULT_ENVIRONMENT = "dev"


def validate_environment(environment: Any) -> str:
    """Validate an ``environment`` value is one of dev/test/prod (400 otherwise).

    A non-dev value is **not** rejected here — the dev-only Cedar forbid owns
    that 403 (design D1). This only rejects a value outside the enum (a schema
    violation).
    """
    if not isinstance(environment, str) or environment not in ENVIRONMENTS:
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message="environment must be one of dev, test, prod",
        )
    return environment


# --------------------------------------------------------------------------
# Effective dates (design D6)
# --------------------------------------------------------------------------


def validate_effective_window(
    valid_from: datetime | None, valid_to: datetime | None
) -> None:
    """Raise a 400 ``InvalidInput`` when ``valid_to <= valid_from`` (both set).

    The window check runs on the **effective** window (the patch values over the
    stored ones) at the boundary, so nothing is stored on the failure path. An
    absent bound means unbounded (``None``).
    """
    if valid_from is not None and valid_to is not None and valid_to <= valid_from:
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message=(
                f"validTo {valid_to.isoformat()} must be after "
                f"validFrom {valid_from.isoformat()}"
            ),
        )


# --------------------------------------------------------------------------
# Versioning (design §3.2)
# --------------------------------------------------------------------------

#: Runs of characters outside ``[a-z0-9]`` collapse to a single ``-``.
_NON_SLUG_RE = re.compile(r"[^a-z0-9]+")


def slug(value: str) -> str:
    """Derive the family key: lowercase, non-``[a-z0-9]`` runs → ``-``, trimmed.

    The key is **server-derived** from the family name — never caller-controlled
    SQL or free-form identifiers (design §3.2, threat-model T-6). Two distinct
    family names that slugify identically share a family (accepted at showcase
    scale; the ``UNIQUE(family_key, version_number)`` constraint still prevents
    version-number races).
    """
    # Fold accents/diacritics so "Câble" slugifies to "cable", not "c226ble".
    folded = unicodedata.normalize("NFKD", value)
    ascii_only = "".join(ch for ch in folded if not unicodedata.combining(ch))
    lowered = ascii_only.lower()
    slugged = _NON_SLUG_RE.sub("-", lowered).strip("-")
    return slugged


def derive_family_key(family_name: str) -> str:
    """The ``family_key`` for a family name (the slug; never empty)."""
    return slug(family_name)


def next_version_number(max_existing: int) -> int:
    """The server-assigned version number: ``max(existing) + 1``.

    The ``max(existing)`` is computed inside the INSERT transaction by
    :mod:`product_catalog.repository`; this is the pure increment.
    """
    return max_existing + 1


# --------------------------------------------------------------------------
# Characteristic-definition validation (design §3.3)
# --------------------------------------------------------------------------

#: The supported characteristic value types.
VALUE_TYPES: frozenset[str] = frozenset({"string", "integer", "decimal", "boolean"})

#: Value types that may carry numeric ``minValue``/``maxValue`` bounds.
_NUMERIC_VALUE_TYPES: frozenset[str] = frozenset({"integer", "decimal"})


def _char_label(index: int, char: dict[str, Any]) -> str:
    """The label used to name the offending characteristic in a 400 message."""
    name = char.get("name")
    if isinstance(name, str) and name.strip():
        return name
    return f"#{index}"


def validate_characteristics(characteristics: list[Any]) -> None:
    """Validate a characteristic-definition list; raise 400 naming the offender.

    Rules (design §3.3):

    - each entry is an object with a non-empty ``name``, unique within the set;
    - ``valueType`` ∈ ``{string, integer, decimal, boolean}``;
    - ``cardinality``: ``min ≥ 0``, ``max ≥ 1`` or ``null``, ``min ≤ max``;
    - ``constraints``: ``minValue``/``maxValue`` only for numeric types,
      ``minValue ≤ maxValue``, ``allowedValues`` a non-empty array when present.

    Every 400 names the offending characteristic in ``message``; nothing is
    stored on any 400 (the caller validates before the INSERT transaction).
    Order-item **value** validation against these constraints is change 4's
    obligation — the catalog stores and exposes them only.
    """
    seen_names: set[str] = set()
    for index, char in enumerate(characteristics):
        label = _char_label(index, char if isinstance(char, dict) else {})
        if not isinstance(char, dict):
            raise TmfApiError(
                TmfErrorKind.VALIDATION,
                reason="InvalidInput",
                message=f"characteristic '{label}' must be an object",
            )

        # name: non-empty, unique within the version.
        name = char.get("name")
        if not isinstance(name, str) or not name.strip():
            raise TmfApiError(
                TmfErrorKind.VALIDATION,
                reason="InvalidInput",
                message=f"characteristic '{label}' has an empty name",
            )
        name = name.strip()
        if name in seen_names:
            raise TmfApiError(
                TmfErrorKind.VALIDATION,
                reason="InvalidInput",
                message=f"duplicate characteristic name '{name}'",
            )
        seen_names.add(name)

        # valueType.
        value_type = char.get("valueType")
        if not isinstance(value_type, str) or value_type not in VALUE_TYPES:
            raise TmfApiError(
                TmfErrorKind.VALIDATION,
                reason="InvalidInput",
                message=(
                    f"characteristic '{name}' has unsupported valueType "
                    f"'{value_type}'; allowed: string, integer, decimal, boolean"
                ),
            )

        # required flag (optional, defaults false).
        required = char.get("required", False)
        if not isinstance(required, bool):
            raise TmfApiError(
                TmfErrorKind.VALIDATION,
                reason="InvalidInput",
                message=f"characteristic '{name}' has a non-boolean required flag",
            )

        # cardinality: min ≥ 0, max ≥ 1 or null, min ≤ max.
        _validate_cardinality(name, char.get("cardinality"))

        # constraints: numeric bounds only for numeric types; min ≤ max;
        # allowedValues non-empty when present.
        _validate_constraints(name, value_type, char.get("constraints"))


def _validate_cardinality(char_name: str, cardinality: Any) -> None:
    if cardinality is None:
        return
    if not isinstance(cardinality, dict):
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message=f"characteristic '{char_name}' has a non-object cardinality",
        )
    min_card = cardinality.get("min", 0)
    max_card = cardinality.get("max", 1)
    if not isinstance(min_card, int) or isinstance(min_card, bool) or min_card < 0:
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message=f"characteristic '{char_name}' has an invalid cardinality min",
        )
    if max_card is not None:
        if not isinstance(max_card, int) or isinstance(max_card, bool) or max_card < 1:
            raise TmfApiError(
                TmfErrorKind.VALIDATION,
                reason="InvalidInput",
                message=f"characteristic '{char_name}' has an invalid cardinality max",
            )
        if min_card > max_card:
            raise TmfApiError(
                TmfErrorKind.VALIDATION,
                reason="InvalidInput",
                message=(
                    f"characteristic '{char_name}' has cardinality min {min_card} "
                    f"greater than max {max_card}"
                ),
            )


def _validate_constraints(char_name: str, value_type: str, constraints: Any) -> None:
    if constraints is None:
        return
    if not isinstance(constraints, dict):
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message=f"characteristic '{char_name}' has a non-object constraints",
        )
    min_value = constraints.get("minValue")
    max_value = constraints.get("maxValue")
    for bound_name, bound in (("minValue", min_value), ("maxValue", max_value)):
        if bound is None:
            continue
        if value_type not in _NUMERIC_VALUE_TYPES:
            raise TmfApiError(
                TmfErrorKind.VALIDATION,
                reason="InvalidInput",
                message=(
                    f"characteristic '{char_name}' has a {bound_name} bound on a "
                    f"'{value_type}' characteristic; numeric bounds are only "
                    "allowed for integer/decimal"
                ),
            )
        if isinstance(bound, bool) or not isinstance(bound, (int, float)):
            raise TmfApiError(
                TmfErrorKind.VALIDATION,
                reason="InvalidInput",
                message=f"characteristic '{char_name}' has a non-numeric {bound_name}",
            )
    if min_value is not None and max_value is not None and min_value > max_value:
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message=(
                f"characteristic '{char_name}' has minValue {min_value} greater "
                f"than maxValue {max_value}"
            ),
        )
    allowed_values = constraints.get("allowedValues")
    if allowed_values is not None and (
        not isinstance(allowed_values, list) or len(allowed_values) == 0
    ):
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message=(
                f"characteristic '{char_name}' has an empty or non-array allowedValues"
            ),
        )


# --------------------------------------------------------------------------
# Service-link validation (design §3.5 / D5)
# --------------------------------------------------------------------------

#: The allowed service-specification link roles.
SERVICE_LINK_ROLES: frozenset[str] = frozenset({"CFS", "RFS"})


def validate_service_links(links: list[Any]) -> None:
    """Validate a service-link list; raise 400 naming the offender.

    Shape validation only in this change (design › D5): each link carries a
    TMF633 reference (a non-empty ``id`` **or** ``href``) and a role of ``CFS``
    or ``RFS``. Existence checking of the referenced service spec arrives with
    the service catalog (change 2).
    """
    for index, link in enumerate(links):
        if not isinstance(link, dict):
            raise TmfApiError(
                TmfErrorKind.VALIDATION,
                reason="InvalidInput",
                message=f"service link #{index} must be an object",
            )
        ref = link.get("serviceSpecification")
        if not isinstance(ref, dict):
            raise TmfApiError(
                TmfErrorKind.VALIDATION,
                reason="InvalidInput",
                message=f"service link #{index} has a non-object serviceSpecification",
            )
        # Type-validate the reference fields (contract › ServiceSpecificationRef
        # types ``@type``/``id``/``href`` as string): a present-but-non-string
        # value is a schema violation → 400. Without this a non-string value
        # (e.g. ``"@type": []``) would be silently dropped by the repository
        # mapping instead of rejected (test-3).
        for field in ("@type", "id", "href"):
            if field in ref and not isinstance(ref[field], str):
                raise TmfApiError(
                    TmfErrorKind.VALIDATION,
                    reason="InvalidInput",
                    message=(
                        f"service link #{index} has a non-string "
                        f"serviceSpecification.{field}"
                    ),
                )
        # Enforce the contract's per-field ``minLength: 1`` on ``id`` and
        # ``href`` (contract › ServiceSpecificationRef): a present-but-empty
        # value is a schema violation → 400, even when the other field is
        # populated (TEST-CAT-2, board m-2407). This is stricter than the
        # "at least one non-empty" anyOf rule below and matches the contract's
        # declared constraints exactly.
        for field in ("id", "href"):
            if field in ref and isinstance(ref[field], str) and len(ref[field]) == 0:
                raise TmfApiError(
                    TmfErrorKind.VALIDATION,
                    reason="InvalidInput",
                    message=(
                        f"service link #{index} has an empty "
                        f"serviceSpecification.{field} (minLength 1)"
                    ),
                )
        ref_id = ref.get("id")
        ref_href = ref.get("href")
        has_id = isinstance(ref_id, str) and ref_id.strip() != ""
        has_href = isinstance(ref_href, str) and ref_href.strip() != ""
        if not has_id and not has_href:
            raise TmfApiError(
                TmfErrorKind.VALIDATION,
                reason="InvalidInput",
                message=(
                    f"service link #{index} has an empty reference; a non-empty "
                    "id or href is required"
                ),
            )
        role = link.get("role")
        if not isinstance(role, str) or role not in SERVICE_LINK_ROLES:
            raise TmfApiError(
                TmfErrorKind.VALIDATION,
                reason="InvalidInput",
                message=(
                    f"service link #{index} has role '{role}'; allowed roles are "
                    "CFS, RFS"
                ),
            )


# --------------------------------------------------------------------------
# Merge-patch mutable-field allowlist (design §3.5, threat-model TM-01)
# --------------------------------------------------------------------------

#: The single source of truth for what a PATCH may carry. Any other key —
#: including the immutable-after-creation fields — is a 400 naming the key, in
#: every lifecycle state (checked **before** the state-based 409s). The
#: effective dates (``validFrom``/``validTo``) joined the allowlist with
#: add-catalog-effective-dates-and-promotion.
MUTABLE_FIELDS: frozenset[str] = frozenset(
    {
        "name",
        "description",
        "validFrom",
        "validTo",
        "characteristics",
        "serviceLinks",
        "lifecycleStatus",
    }
)

#: The content fields (the allowlist minus ``lifecycleStatus``): editable only
#: while the version is ``draft`` or ``test`` — this includes the effective
#: dates (a change to ``validFrom``/``validTo`` on an ``active``/``retired``
#: version is a 409).
CONTENT_FIELDS: frozenset[str] = MUTABLE_FIELDS - {"lifecycleStatus"}

#: The effective-date fields (a subset of ``CONTENT_FIELDS``): the patch handler
#: applies them through the dedicated effective-dates update.
EFFECTIVE_DATE_FIELDS: frozenset[str] = frozenset({"validFrom", "validTo"})

#: Never patchable in any state (immutable after creation). ``environment``
#: joined this set with add-catalog-effective-dates-and-promotion (a patch
#: naming it is a 400 like any other immutable key).
IMMUTABLE_AFTER_CREATION: frozenset[str] = frozenset(
    {"familyName", "version", "environment", "id", "href", "createdAt", "updatedAt"}
)


def is_content_edit(patch_keys: set[str]) -> bool:
    """True when the patch touches at least one content field.

    A content edit on an ``active`` or ``retired`` version is a 409 (active
    versions are immutable; create a new draft version). ``lifecycleStatus``
    alone is **not** a content edit — it is the transition mechanism, allowed
    on any state.
    """
    return bool(patch_keys & CONTENT_FIELDS)

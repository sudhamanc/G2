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
from collections.abc import Iterable, Mapping, Sequence
from datetime import datetime
from typing import Any, Protocol, Self

from galaxy_common.tmf import TmfApiError, TmfErrorKind
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictInt,
    ValidationError,
    model_validator,
)

__all__ = [
    "ALLOWED_TRANSITIONS",
    "ARCHETYPE_CODE_PATTERN",
    "CONTENT_FIELDS",
    "DEFAULT_ENVIRONMENT",
    "EFFECTIVE_DATE_FIELDS",
    "ENVIRONMENTS",
    "IMMUTABLE_AFTER_CREATION",
    "LIFECYCLE_STATES",
    "MODIFIER_VALUE_TYPES",
    "MUTABLE_FIELDS",
    "SERVICE_LINK_ROLES",
    "VALUE_TYPES",
    "ArchetypeDeclaration",
    "ArchetypeDefinitionView",
    "ModifierDeclaration",
    "ModifierDefinitionView",
    "apply_declaration_patch",
    "derive_family_key",
    "is_content_edit",
    "next_version_number",
    "normalise_modifiers",
    "slug",
    "validate_archetype_code",
    "validate_characteristics",
    "validate_declaration",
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


# --------------------------------------------------------------------------
# Archetype + modifier declaration validation (design › Guard and
# validation rules 1-4, OM-CAT-02)
# --------------------------------------------------------------------------

#: Stable lower-kebab archetype code (contract › ProductSpecification.archetype).
ARCHETYPE_CODE_PATTERN = r"^[a-z][a-z0-9-]{0,63}$"
_ARCHETYPE_CODE_RE = re.compile(r"[a-z][a-z0-9-]{0,63}")

#: Modifier code pattern (contract › EnumeratedModifierDeclaration.modifier).
_MODIFIER_CODE_PATTERN = r"^[a-z][A-Za-z0-9]{0,63}$"
_MODIFIER_CODE_RE = re.compile(r"[a-z][A-Za-z0-9]{0,63}")

#: Contract declaration bounds (minItems 1, maxItems 20; value maxLength 64).
_MAX_DECLARATIONS = 20
_MAX_MODIFIER_VALUE_LEN = 64
_DECLARATION_KEYS = frozenset({"modifier", "value", "minimum", "maximum"})

#: The modifier definition value types (contract › Modifier.valueType).
MODIFIER_VALUE_TYPES: frozenset[str] = frozenset({"enumerated", "integer"})


class ArchetypeDefinitionView(Protocol):
    """What declaration validation needs from a parsed archetype registry view."""

    @property
    def code(self) -> str: ...

    @property
    def status(self) -> str: ...

    @property
    def applicable_modifiers(self) -> tuple[str, ...]: ...

    @property
    def ponr_milestone(self) -> str: ...


class ModifierDefinitionView(Protocol):
    """What declaration validation needs from a parsed modifier definition view."""

    @property
    def code(self) -> str: ...

    @property
    def status(self) -> str: ...

    @property
    def value_type(self) -> str: ...

    @property
    def allowed_values(self) -> tuple[str, ...]: ...

    @property
    def minimum(self) -> int | None: ...

    @property
    def maximum(self) -> int | None: ...


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _invalid(message: str) -> TmfApiError:
    """A 400 ``InvalidInput`` naming the offending declaration item."""
    return TmfApiError(
        TmfErrorKind.VALIDATION,
        reason="InvalidInput",
        message=message,
    )


def _archetype_code_error(value: Any) -> str | None:
    """The 400 message for an invalid archetype code, or ``None`` when valid."""
    if not isinstance(value, str) or not value:
        return "archetype is required"
    if not _ARCHETYPE_CODE_RE.fullmatch(value):
        return f"archetype '{value}' must match {ARCHETYPE_CODE_PATTERN}"
    return None


def validate_archetype_code(value: Any) -> str:
    """Validate the declared archetype code against the pinned pattern.

    The code is ``^[a-z][a-z0-9-]{0,63}$`` (contract
    › ProductSpecification.archetype); a missing, empty or malformed value is a
    400 ``InvalidInput`` naming ``archetype``, checked before any registry read.
    """
    error = _archetype_code_error(value)
    if error is not None:
        raise _invalid(error)
    assert isinstance(value, str)
    return value


class ModifierDeclaration(BaseModel):
    """One closed modifier declaration (contract › ModifierDeclaration oneOf).

    Exactly one shape is allowed — an enumerated ``value`` **or** integer
    ``minimum``/``maximum`` bounds — with no unknown keys and no null values.
    The integer bounds must be ordered (``minimum <= maximum``); bounds against
    the modifier definition's own range are validated in
    :func:`validate_declaration`.
    """

    model_config = ConfigDict(extra="forbid")

    modifier: str = Field(min_length=1, max_length=64, pattern=_MODIFIER_CODE_PATTERN)
    value: str | None = Field(
        default=None, min_length=1, max_length=_MAX_MODIFIER_VALUE_LEN
    )
    minimum: StrictInt | None = None
    maximum: StrictInt | None = None

    @model_validator(mode="before")
    @classmethod
    def _validate_one_of(cls, data: Any) -> Any:
        if not isinstance(data, Mapping):
            return data
        modifier = data.get("modifier")
        if not isinstance(modifier, str) or not modifier:
            raise ValueError("modifier is required")
        if not _MODIFIER_CODE_RE.fullmatch(modifier):
            raise ValueError(f"modifier '{modifier}' is invalid")
        label = f"Modifier '{modifier}'"
        unknown = [key for key in data if key not in _DECLARATION_KEYS]
        if unknown:
            raise ValueError(f"Unknown field '{unknown[0]}' in {label}")
        for key in ("value", "minimum", "maximum"):
            if key in data and data[key] is None:
                raise ValueError(f"{label} {key} must not be null")
        has_value = "value" in data
        has_min = "minimum" in data
        has_max = "maximum" in data
        if has_value and (has_min or has_max):
            raise ValueError(
                f"{label} must declare either a value or minimum and maximum, not both"
            )
        if not (has_value or has_min or has_max):
            raise ValueError(
                f"{label} must declare either a value or minimum and maximum"
            )
        if has_value:
            value = data["value"]
            if (
                not isinstance(value, str)
                or not value
                or len(value) > _MAX_MODIFIER_VALUE_LEN
            ):
                raise ValueError(f"{label} requires a value")
            return data
        if not (has_min and has_max):
            raise ValueError(f"{label} requires both minimum and maximum")
        minimum = data["minimum"]
        maximum = data["maximum"]
        if not _is_int(minimum) or not _is_int(maximum):
            raise ValueError(f"{label} requires both minimum and maximum")
        if minimum > maximum:
            raise ValueError(
                f"{label} bounds minimum {minimum} maximum {maximum} are invalid"
            )
        return data


class ArchetypeDeclaration(BaseModel):
    """A closed product specification declaration (archetype + modifiers).

    ``extra="forbid"`` rejects unknown keys; the archetype code is validated
    against ``^[a-z][a-z0-9-]{0,63}$``; ``modifiers`` holds 1..20 closed
    :class:`ModifierDeclaration` entries with unique modifier codes.
    """

    model_config = ConfigDict(extra="forbid")

    archetype: str = Field(min_length=1, max_length=64, pattern=ARCHETYPE_CODE_PATTERN)
    modifiers: list[ModifierDeclaration] = Field(
        min_length=1, max_length=_MAX_DECLARATIONS
    )

    @model_validator(mode="before")
    @classmethod
    def _validate_top_level(cls, data: Any) -> Any:
        if not isinstance(data, Mapping):
            return data
        error = _archetype_code_error(data.get("archetype"))
        if error is not None:
            raise ValueError(error)
        modifiers = data.get("modifiers")
        if (
            modifiers is None
            or isinstance(modifiers, (str, bytes))
            or not isinstance(modifiers, Sequence)
        ):
            raise ValueError("modifiers must contain at least one declaration")
        if len(modifiers) == 0:
            raise ValueError("modifiers must contain at least one declaration")
        if len(modifiers) > _MAX_DECLARATIONS:
            raise ValueError(
                f"modifiers must contain at most {_MAX_DECLARATIONS} declarations"
            )
        return data

    @model_validator(mode="after")
    def _unique_modifiers(self) -> Self:
        seen: set[str] = set()
        for item in self.modifiers:
            if item.modifier in seen:
                raise ValueError(
                    f"modifier '{item.modifier}' is declared more than once"
                )
            seen.add(item.modifier)
        return self


def _declaration_api_error(exc: ValidationError) -> TmfApiError:
    """Convert a declaration Pydantic error to a 400 naming the offender."""
    errors = exc.errors()
    if not errors:
        return _invalid("invalid declaration")
    first = errors[0]
    message = str(first.get("msg", "invalid declaration")).removeprefix("Value error, ")
    loc = tuple(str(part) for part in first.get("loc", ()))
    if first.get("type") == "extra_forbidden" and loc:
        message = f"Unknown field '{loc[0]}' is not allowed"
    return _invalid(message)


def _prepared_modifiers(modifiers: Any) -> Any:
    """Normalise container/mapping inputs before Pydantic validation."""
    if modifiers is None or isinstance(modifiers, (str, bytes, Mapping)):
        return modifiers
    try:
        items = list(modifiers)
    except TypeError:
        return modifiers
    prepared: list[Any] = []
    for item in items:
        prepared.append(dict(item) if isinstance(item, Mapping) else item)
    return prepared


def _resolve_archetype(
    code: str, definition: ArchetypeDefinitionView | None
) -> ArchetypeDefinitionView:
    """Rule 1: the archetype must resolve and be ``active``."""
    if definition is None or definition.code != code:
        raise _invalid(f"Archetype '{code}' does not exist")
    if definition.status != "active":
        raise _invalid(f"Archetype '{code}' is in state '{definition.status}'")
    return definition


def _check_modifier_coverage(
    archetype: str,
    declarations: Sequence[ModifierDeclaration],
    applicable_modifiers: Sequence[str],
) -> None:
    """Rule 2: exactly one declaration per applicable modifier code."""
    declared = {item.modifier for item in declarations}
    applicable = set(applicable_modifiers)
    for code in applicable_modifiers:
        if code not in declared:
            raise _invalid(f"modifier '{code}' is required by archetype '{archetype}'")
    for code in sorted(declared):
        if code not in applicable:
            raise _invalid(
                f"modifier '{code}' is not applicable to archetype '{archetype}'"
            )


def _check_modifier_value(
    item: ModifierDeclaration, definition: ModifierDefinitionView
) -> None:
    """Rule 4: the declared value or integer bounds fit the definition."""
    code = item.modifier
    if definition.value_type == "enumerated":
        if item.value is None:
            raise _invalid(
                f"Modifier '{code}' must declare a value (enumerated modifier)"
            )
        allowed = tuple(definition.allowed_values)
        if item.value not in allowed:
            allowed_text = ", ".join(allowed)
            raise _invalid(
                f"Modifier '{code}' value '{item.value}' is not allowed; "
                f"allowed: {allowed_text}"
            )
        return
    if definition.value_type == "integer":
        if item.value is not None:
            raise _invalid(
                f"Modifier '{code}' must declare minimum and maximum (integer modifier)"
            )
        minimum = item.minimum
        maximum = item.maximum
        if minimum is None or maximum is None:
            raise _invalid(f"Modifier '{code}' requires both minimum and maximum")
        if minimum > maximum:
            raise _invalid(
                f"Modifier '{code}' bounds minimum {minimum} maximum {maximum} "
                "are invalid"
            )
        definition_min = definition.minimum
        definition_max = definition.maximum
        if definition_min is None or definition_max is None:
            raise _invalid(f"Modifier '{code}' definition has no integer bounds")
        if minimum < definition_min or maximum > definition_max:
            raise _invalid(
                f"Modifier '{code}' bounds minimum {minimum} maximum {maximum} "
                f"are outside the definition bounds minimum {definition_min} "
                f"maximum {definition_max}"
            )
        return
    raise _invalid(
        f"Modifier '{code}' has unsupported valueType '{definition.value_type}'"
    )


def _check_modifier_definitions(
    declarations: Sequence[ModifierDeclaration],
    definitions: Mapping[str, ModifierDefinitionView],
) -> None:
    """Rules 3-4: every declared modifier resolves to an active definition."""
    for item in sorted(declarations, key=lambda declaration: declaration.modifier):
        definition = definitions.get(item.modifier)
        if definition is None:
            raise _invalid(f"Modifier '{item.modifier}' does not exist")
        if definition.status != "active":
            raise _invalid(
                f"Modifier '{item.modifier}' is in state '{definition.status}'"
            )
        _check_modifier_value(item, definition)


def _declaration_dict(item: ModifierDeclaration) -> dict[str, Any]:
    """The canonical JSON-ready shape of one validated declaration."""
    if item.value is not None:
        return {"modifier": item.modifier, "value": item.value}
    return {
        "modifier": item.modifier,
        "minimum": item.minimum,
        "maximum": item.maximum,
    }


def normalise_modifiers(
    modifiers: Iterable[ModifierDeclaration],
) -> list[dict[str, Any]]:
    """Sort declarations by modifier code and project their canonical shape.

    Declarations are normalised before storage/audit (design › Guard and
    validation rules item 5); the declaration array is replaced wholesale by a
    PATCH.
    """
    ordered = sorted(modifiers, key=lambda item: item.modifier)
    return [_declaration_dict(item) for item in ordered]


def validate_declaration(
    archetype: Any,
    modifiers: Any,
    *,
    archetype_definition: ArchetypeDefinitionView | None,
    modifier_definitions: Iterable[ModifierDefinitionView],
) -> list[dict[str, Any]]:
    """Validate a declaration against parsed registry views (rules 1-4).

    Pure and I/O-free: the caller performs the registry reads and passes the
    parsed :class:`ArchetypeDefinitionView` (``None`` when the code does not
    resolve) and the active :class:`ModifierDefinitionView` list. Every failure
    raises a 400 ``InvalidInput`` naming the offending archetype, modifier,
    value or bounds. On success the declarations are returned normalised
    (sorted by modifier code) in their canonical JSON-ready shape.
    """
    payload = {
        "archetype": archetype,
        "modifiers": _prepared_modifiers(modifiers),
    }
    try:
        declaration = ArchetypeDeclaration.model_validate(payload)
    except ValidationError as exc:
        raise _declaration_api_error(exc) from exc

    resolved = _resolve_archetype(declaration.archetype, archetype_definition)
    _check_modifier_coverage(
        declaration.archetype,
        declaration.modifiers,
        resolved.applicable_modifiers,
    )
    definitions = {view.code: view for view in modifier_definitions}
    _check_modifier_definitions(declaration.modifiers, definitions)
    return normalise_modifiers(declaration.modifiers)


def _coerce_modifier(
    item: ModifierDeclaration | Mapping[str, Any],
) -> ModifierDeclaration:
    if isinstance(item, ModifierDeclaration):
        return item
    try:
        return ModifierDeclaration.model_validate(dict(item))
    except ValidationError as exc:
        raise _declaration_api_error(exc) from exc


def apply_declaration_patch(
    *,
    stored_archetype: str | None,
    stored_modifiers: Sequence[ModifierDeclaration | Mapping[str, Any]],
    patch_archetype: str | None = None,
    patch_modifiers: Sequence[ModifierDeclaration | Mapping[str, Any]] | None = None,
) -> tuple[str | None, list[ModifierDeclaration]]:
    """Effective declaration after a merge-patch (arrays replaced wholesale).

    Omitted patch fields keep their stored value; a present ``modifiers`` array
    replaces the stored array wholesale (never merged) and the result is
    normalised (sorted by modifier code).
    """
    archetype = patch_archetype if patch_archetype is not None else stored_archetype
    source = patch_modifiers if patch_modifiers is not None else stored_modifiers
    parsed = [_coerce_modifier(item) for item in source]
    parsed.sort(key=lambda item: item.modifier)
    return archetype, parsed

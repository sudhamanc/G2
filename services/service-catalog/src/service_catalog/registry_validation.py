"""Pure validation rules for the archetype and modifier registry (task 5.3).

No I/O and no AWS: every function takes already-loaded rows (the internal
snake_case shapes of :mod:`service_catalog.registry_repository` and
:func:`service_catalog.repository.load_pattern`) or parsed views from
:mod:`service_catalog.product_catalog_client`, and either returns a value or
raises :class:`galaxy_common.tmf.TmfApiError` (400 ``InvalidInput`` for an
invalid candidate, 409 ``StateConflict`` for a guard conflict). Nothing here
reads or writes DSQL, calls a peer or logs.

**Archetype candidate shape (rules 4a-4g):**

.. code-block:: python

    {
        "code": "ship-and-bill",
        "status": "active",                 # optional, default "active"
        "pattern_id": "<uuid>",
        "ponr_milestone": "Delivery confirmed",
        "applicable_modifiers": ["install"],
        "variants": [
            {
                "pattern_id": "<uuid>",
                "ponr_milestone_override": "...",  # optional, may be absent
                "condition": [{"modifier": "install", "value": "pro"}],
            },
        ],
    }

``patterns`` maps pattern id -> loaded pattern row (``id``,
``lifecycle_status``, ``content`` with ``steps``) or ``None`` when absent;
``modifiers`` maps modifier code -> loaded modifier row or ``None``;
``other_active_pattern_refs`` is the result of
``registry_repository.active_archetype_pattern_refs(conn,
exclude_archetype_id=...)`` (``{archetype_id, code, pattern_id, reference}``
rows, already excluding the candidate itself).

Rules 4a-4g (first failure wins, in this order):

a. every referenced pattern exists and is ``published``;
b. every referenced pattern has exactly one ``ponr``-flagged step and that
   step has a non-empty ``name``;
c. the default ``ponr_milestone`` equals the base pattern's PONR step name and
   each variant's effective milestone (override else default) equals its
   pattern's PONR step name;
d. every ``applicable_modifiers`` code exists and is ``active``;
e. every variant ``condition`` is non-empty, each modifier is applicable and
   enumerated, appears at most once per condition, and its value is in the
   definition's ``allowed_values``;
f. variant conditions are pairwise disjoint (a condition is a conjunction of
   ``modifier=value``; two conditions can both match iff every shared modifier
   carries the same value - no shared modifier always overlaps);
g. a pattern referenced by an *active* candidate (base or variant) is not
   referenced by another active archetype (a retired candidate skips rule g).

**Declaration rules 1-4** reproduce the exact message strings of
product-catalog ``domain.validate_declaration`` (task 4.3) so the two catalogs
share one problem model. **Candidate-vs-active-declaration evaluation**
(``validate_active_declarations`` and the archetype/modifier wrappers) evaluates
every active product-specification declaration fetched from the peer against
the candidate state and raises 409 ``StateConflict`` naming the specification
version; a declaration-less legacy active row is ignored (VS-ADV-1).
**Modifier local guards:** ``validate_modifier_retirement`` (any active
archetype listing the modifier -> 409 naming the archetype) and
``validate_modifier_allowed_values_edit`` (F-3: an active archetype variant
condition using a removed value -> 409 naming the archetype). Integer bound
edits have no local guard and are guarded only by the active-specification
check. ``evaluate_status_change`` returns ``True`` only for ``active ->
retired`` (the single event-emitting transition), ``False`` for a same-status
or omitted-status no-op (content edits still apply), and refuses ``retired ->
active`` with 409 ``StateConflict`` naming the definition.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Protocol

from service_catalog.common import invalid_input, state_conflict

__all__ = [
    "ARCHETYPE_CODE_PATTERN",
    "ModifierDeclarationLike",
    "ProductSpecViewLike",
    "declaration_problem",
    "evaluate_status_change",
    "ponr_step",
    "ponr_step_name",
    "validate_active_declarations",
    "validate_archetype_candidate",
    "validate_archetype_candidate_declarations",
    "validate_declaration",
    "validate_modifier_allowed_values_edit",
    "validate_modifier_candidate_declarations",
    "validate_modifier_retirement",
    "validate_pattern_published",
]

#: Stable lower-kebab archetype code (contract › ProductSpecification.archetype).
ARCHETYPE_CODE_PATTERN = r"^[a-z][a-z0-9-]{0,63}$"
_ARCHETYPE_CODE_RE = re.compile(r"[a-z][a-z0-9-]{0,63}")

#: Modifier code pattern (contract › EnumeratedModifierDeclaration.modifier).
_MODIFIER_CODE_PATTERN = r"^[a-z][A-Za-z0-9]{0,63}$"
_MODIFIER_CODE_RE = re.compile(r"[a-z][A-Za-z0-9]{0,63}")

#: Contract declaration bound (minItems 1, maxItems 20).
_MAX_DECLARATIONS = 20


class ModifierDeclarationLike(Protocol):
    """What declaration validation needs from a parsed modifier declaration."""

    @property
    def modifier(self) -> str: ...

    @property
    def value(self) -> str | None: ...

    @property
    def minimum(self) -> int | None: ...

    @property
    def maximum(self) -> int | None: ...


class ProductSpecViewLike(Protocol):
    """What candidate-vs-declaration evaluation needs from a peer spec view."""

    @property
    def id(self) -> str: ...

    @property
    def archetype(self) -> str | None: ...

    @property
    def modifiers(self) -> Sequence[ModifierDeclarationLike]: ...


type Row = Mapping[str, Any]
type DeclarationInput = ModifierDeclarationLike | Mapping[str, Any]


@dataclass(frozen=True)
class _Declaration:
    modifier: str
    value: str | None = None
    minimum: int | None = None
    maximum: int | None = None


def _is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _opt_int(value: object) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    return None


def _text(value: object) -> str:
    return value if isinstance(value, str) else ""


def _text_list(value: object) -> list[str]:
    if not isinstance(value, Sequence) or isinstance(value, (str, bytes)):
        return []
    return [item for item in value if isinstance(item, str)]


# --------------------------------------------------------------------------
# Pattern and PONR helpers (rules 4a-4b)
# --------------------------------------------------------------------------


def validate_pattern_published(pattern: Row | None, pattern_id: str) -> Row:
    """Rule 4a: the referenced pattern exists and is ``published``.

    An unknown pattern names the id; a non-published pattern names the id and
    its lifecycle state.
    """
    if pattern is None:
        raise invalid_input(f"Fulfillment pattern '{pattern_id}' does not exist")
    status = pattern.get("lifecycle_status")
    if status != "published":
        raise invalid_input(
            f"Fulfillment pattern '{pattern_id}' is in state '{status}'"
        )
    return pattern


def _pattern_steps(pattern: Row, pattern_id: str) -> list[Row]:
    content = pattern.get("content")
    if not isinstance(content, Mapping):
        raise invalid_input(f"Fulfillment pattern '{pattern_id}' has invalid content")
    steps = content.get("steps")
    if not isinstance(steps, list):
        raise invalid_input(f"Fulfillment pattern '{pattern_id}' has invalid content")
    if any(not isinstance(item, Mapping) for item in steps):
        raise invalid_input(f"Fulfillment pattern '{pattern_id}' has invalid content")
    return [item for item in steps if isinstance(item, Mapping)]


def _step_label(step: Row, index: int) -> str:
    step_id = step.get("id")
    if isinstance(step_id, str) and step_id:
        return step_id
    return f"#{index}"


def ponr_step(pattern: Row, pattern_id: str) -> Row:
    """Rule 4b: return the single named ``ponr``-flagged step of the pattern.

    Zero flagged steps, more than one flagged step, or a flagged step with an
    empty/whitespace-only ``name`` is a 400 naming the pattern and the step(s).
    """
    steps = _pattern_steps(pattern, pattern_id)
    flagged = [
        (index, step) for index, step in enumerate(steps) if step.get("ponr") is True
    ]
    if not flagged:
        raise invalid_input(
            f"Fulfillment pattern '{pattern_id}' has no PONR-flagged step"
        )
    if len(flagged) > 1:
        labels = ", ".join(f"'{_step_label(step, index)}'" for index, step in flagged)
        raise invalid_input(
            f"Fulfillment pattern '{pattern_id}' has more than one PONR-flagged "
            f"step: {labels}"
        )
    index, step = flagged[0]
    name = step.get("name")
    if not isinstance(name, str) or not name.strip():
        raise invalid_input(
            f"Fulfillment pattern '{pattern_id}' PONR-flagged step "
            f"'{_step_label(step, index)}' has no name"
        )
    return step


def ponr_step_name(pattern: Row, pattern_id: str) -> str:
    """The name of the pattern's single named PONR-flagged step (rule 4b)."""
    name = ponr_step(pattern, pattern_id).get("name")
    assert isinstance(name, str)
    return name


# --------------------------------------------------------------------------
# Archetype candidate validation (rules 4a-4g)
# --------------------------------------------------------------------------


def _condition_pair_text(pair: object) -> str:
    if isinstance(pair, Mapping):
        return f"{pair.get('modifier')}={pair.get('value')}"
    return str(pair)


def _condition_text(condition: object) -> str:
    if not isinstance(condition, list) or not condition:
        return ""
    return ", ".join(_condition_pair_text(pair) for pair in condition)


def _variant_label(variant: Row, index: int) -> str:
    condition = _condition_text(variant.get("condition"))
    if condition:
        return f"Variant {index} ({condition})"
    return f"Variant {index}"


def _condition_pairs(raw: object, index: int) -> list[Row]:
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise invalid_input(
            f"Variant {index} condition must be an array of modifier/value pairs"
        )
    pairs: list[Row] = []
    for pair in raw:
        if not isinstance(pair, Mapping):
            raise invalid_input(
                f"Variant {index} condition pair must be an object {{modifier, value}}"
            )
        pairs.append(pair)
    return pairs


def _variant_pattern_id(variant: Row) -> str:
    return _text(variant.get("pattern_id"))


def _variant_override(variant: Row) -> str | None:
    override = variant.get("ponr_milestone_override")
    return override if isinstance(override, str) else None


def _condition_map_label(condition: Mapping[str, str]) -> str:
    return ", ".join(f"{code}={condition[code]}" for code in sorted(condition))


def _validate_variant_conditions(
    code: str,
    variants: Sequence[Row],
    applicable: Sequence[str],
    modifiers: Mapping[str, Row | None],
) -> list[dict[str, str]]:
    """Rule 4e: validate every variant condition; return per-variant maps."""
    applicable_set = set(applicable)
    parsed: list[dict[str, str]] = []
    for index, variant in enumerate(variants):
        pairs = _condition_pairs(variant.get("condition"), index)
        if not pairs:
            raise invalid_input(
                f"Variant {index} condition must contain at least one modifier pair"
            )
        seen: dict[str, str] = {}
        for pair in pairs:
            modifier = pair.get("modifier")
            value = pair.get("value")
            if not isinstance(modifier, str) or not modifier:
                raise invalid_input(f"Variant {index} condition modifier is required")
            if not isinstance(value, str) or not value:
                raise invalid_input(
                    f"Variant {index} condition requires a string value for "
                    f"modifier '{modifier}'"
                )
            if modifier not in applicable_set:
                raise invalid_input(
                    f"modifier '{modifier}' is not applicable to archetype '{code}'"
                )
            definition = modifiers.get(modifier)
            assert definition is not None  # rule 4d validated applicability
            if definition.get("value_type") != "enumerated":
                raise invalid_input(
                    f"Modifier '{modifier}' is not enumerated and cannot be used in "
                    f"a variant condition (value '{value}')"
                )
            if modifier in seen:
                raise invalid_input(
                    f"Variant {index} condition declares modifier '{modifier}' "
                    "more than once"
                )
            allowed = _text_list(definition.get("allowed_values"))
            if value not in allowed:
                allowed_text = ", ".join(allowed)
                raise invalid_input(
                    f"Variant {index} condition: Modifier '{modifier}' value "
                    f"'{value}' is not allowed; allowed: {allowed_text}"
                )
            seen[modifier] = value
        parsed.append(seen)
    return parsed


def _validate_pairwise_disjoint(conditions: Sequence[Mapping[str, str]]) -> None:
    """Rule 4f: no two variant conditions can both match."""
    for first_index in range(len(conditions)):
        first = conditions[first_index]
        for second_index in range(first_index + 1, len(conditions)):
            second = conditions[second_index]
            shared = sorted(code for code in first if code in second)
            if not all(first[code] == second[code] for code in shared):
                continue
            shared_text = ""
            if shared:
                word = "modifier" if len(shared) == 1 else "modifiers"
                names = ", ".join(f"'{code}'" for code in shared)
                shared_text = f" (shared {word}: {names})"
            raise invalid_input(
                f"Variant conditions {first_index} [{_condition_map_label(first)}] "
                f"and {second_index} [{_condition_map_label(second)}] can both "
                f"match{shared_text}"
            )


def _validate_reservation(
    code: str,
    referenced_pattern_ids: Sequence[str],
    other_active_pattern_refs: Sequence[Row],
) -> None:
    """Rule 4g: no other active archetype references the candidate's patterns."""
    for pattern_id in referenced_pattern_ids:
        for ref in other_active_pattern_refs:
            if ref.get("pattern_id") != pattern_id:
                continue
            other_code = _text(ref.get("code"))
            raise invalid_input(
                f"Fulfillment pattern '{pattern_id}' is reserved by active "
                f"archetype '{other_code}'"
            )


def validate_archetype_candidate(
    candidate: Row,
    *,
    patterns: Mapping[str, Row | None],
    modifiers: Mapping[str, Row | None],
    other_active_pattern_refs: Sequence[Row] = (),
) -> None:
    """Validate an archetype candidate against rules 4a-4g (design › Workflow A).

    ``candidate`` is the internal row-shaped definition (see module docstring).
    The first failing rule raises 400 ``InvalidInput`` naming the offending
    pattern, step, milestone, variant, modifier, value or archetype; nothing is
    stored by this module.
    """
    code = _text(candidate.get("code"))
    base_pattern_id = _text(candidate.get("pattern_id"))
    default_milestone = candidate.get("ponr_milestone")
    applicable = _text_list(candidate.get("applicable_modifiers"))
    raw_variants = candidate.get("variants")
    variants: list[Row] = (
        [item for item in raw_variants if isinstance(item, Mapping)]
        if isinstance(raw_variants, list)
        else []
    )
    if isinstance(raw_variants, list) and len(variants) != len(raw_variants):
        raise invalid_input("patternVariants entries must be objects")

    # 4a — every referenced pattern exists and is published (base first).
    base_pattern = validate_pattern_published(
        patterns.get(base_pattern_id), base_pattern_id
    )
    variant_pattern_ids: list[str] = []
    variant_patterns: list[Row] = []
    for variant in variants:
        pattern_id = _variant_pattern_id(variant)
        variant_pattern_ids.append(pattern_id)
        variant_patterns.append(
            validate_pattern_published(patterns.get(pattern_id), pattern_id)
        )

    # 4b — every referenced pattern has exactly one named PONR step.
    base_step_name = ponr_step_name(base_pattern, base_pattern_id)
    variant_step_names = [
        ponr_step_name(pattern_row, pattern_id)
        for pattern_row, pattern_id in zip(
            variant_patterns, variant_pattern_ids, strict=True
        )
    ]

    # 4c — default and effective variant milestones equal the PONR step names.
    if default_milestone != base_step_name:
        raise invalid_input(
            f"ponrMilestone '{default_milestone}' does not match PONR step name "
            f"'{base_step_name}' of pattern '{base_pattern_id}'"
        )
    for index, variant in enumerate(variants):
        override = _variant_override(variant)
        effective = override if override is not None else default_milestone
        expected = variant_step_names[index]
        if effective != expected:
            raise invalid_input(
                f"{_variant_label(variant, index)} ponrMilestone '{effective}' "
                f"does not match PONR step name '{expected}' of pattern "
                f"'{variant_pattern_ids[index]}'"
            )

    # 4d — every applicable modifier code exists and is active.
    for modifier_code in applicable:
        definition = modifiers.get(modifier_code)
        if definition is None:
            raise invalid_input(f"Modifier '{modifier_code}' does not exist")
        status = definition.get("status")
        if status != "active":
            raise invalid_input(f"Modifier '{modifier_code}' is in state '{status}'")

    # 4e — variant conditions: non-empty, applicable, enumerated, unique pairs,
    # allowed values.
    condition_maps = _validate_variant_conditions(code, variants, applicable, modifiers)

    # 4f — variant conditions are pairwise disjoint.
    _validate_pairwise_disjoint(condition_maps)

    # 4g — reservation: only for an active candidate.
    if candidate.get("status", "active") == "active":
        referenced = [base_pattern_id, *variant_pattern_ids]
        _validate_reservation(code, referenced, other_active_pattern_refs)


# --------------------------------------------------------------------------
# Declaration rules 1-4 (exact task 4.3 message strings)
# --------------------------------------------------------------------------


def _declaration(item: DeclarationInput) -> _Declaration:
    if isinstance(item, Mapping):
        modifier = item.get("modifier")
        value = item.get("value")
        minimum = item.get("minimum")
        maximum = item.get("maximum")
    else:
        modifier = item.modifier
        value = item.value
        minimum = item.minimum
        maximum = item.maximum
    return _Declaration(
        modifier=modifier if isinstance(modifier, str) else "",
        value=value if isinstance(value, str) else None,
        minimum=minimum if _is_int(minimum) else None,
        maximum=maximum if _is_int(maximum) else None,
    )


def _modifier_value_problem(decl: _Declaration, definition: Row) -> str | None:
    """Rule 4: the declared value or integer bounds fit the definition."""
    code = decl.modifier
    value_type = definition.get("value_type")
    if value_type == "enumerated":
        if decl.value is None:
            return f"Modifier '{code}' must declare a value (enumerated modifier)"
        allowed = _text_list(definition.get("allowed_values"))
        if decl.value not in allowed:
            allowed_text = ", ".join(allowed)
            return (
                f"Modifier '{code}' value '{decl.value}' is not allowed; "
                f"allowed: {allowed_text}"
            )
        return None
    if value_type == "integer":
        if decl.value is not None:
            return (
                f"Modifier '{code}' must declare minimum and maximum (integer modifier)"
            )
        minimum = decl.minimum
        maximum = decl.maximum
        if minimum is None or maximum is None:
            return f"Modifier '{code}' requires both minimum and maximum"
        if minimum > maximum:
            return (
                f"Modifier '{code}' bounds minimum {minimum} maximum {maximum} "
                "are invalid"
            )
        definition_min = _opt_int(definition.get("minimum"))
        definition_max = _opt_int(definition.get("maximum"))
        if definition_min is None or definition_max is None:
            return f"Modifier '{code}' definition has no integer bounds"
        if minimum < definition_min or maximum > definition_max:
            return (
                f"Modifier '{code}' bounds minimum {minimum} maximum {maximum} "
                f"are outside the definition bounds minimum {definition_min} "
                f"maximum {definition_max}"
            )
        return None
    return f"Modifier '{code}' has unsupported valueType '{value_type}'"


def declaration_problem(
    archetype_code: str | None,
    declarations: Sequence[DeclarationInput] | None,
    *,
    archetype_definition: Row | None,
    modifier_definitions: Mapping[str, Row | None],
) -> str | None:
    """Return the first declaration rule 1-4 problem message, or ``None``.

    The exact strings match product-catalog ``domain.validate_declaration``
    (task 4.3) so create/patch (400) and transition/resolution/guard (409)
    paths name the same item. Pure: no I/O, nothing stored.
    """
    if not isinstance(archetype_code, str) or not archetype_code:
        return "archetype is required"
    if not _ARCHETYPE_CODE_RE.fullmatch(archetype_code):
        return f"archetype '{archetype_code}' must match {ARCHETYPE_CODE_PATTERN}"
    if declarations is None:
        return "modifiers must contain at least one declaration"
    items = list(declarations)
    if not items:
        return "modifiers must contain at least one declaration"
    if len(items) > _MAX_DECLARATIONS:
        return f"modifiers must contain at most {_MAX_DECLARATIONS} declarations"

    parsed: list[_Declaration] = []
    for raw in items:
        decl = _declaration(raw)
        if not decl.modifier:
            return "modifier is required"
        if not _MODIFIER_CODE_RE.fullmatch(decl.modifier):
            return f"modifier '{decl.modifier}' is invalid"
        parsed.append(decl)

    seen: set[str] = set()
    for decl in parsed:
        if decl.modifier in seen:
            return f"modifier '{decl.modifier}' is declared more than once"
        seen.add(decl.modifier)

    # Rule 1 — the archetype resolves and is active.
    if archetype_definition is None or (
        archetype_definition.get("code") != archetype_code
    ):
        return f"Archetype '{archetype_code}' does not exist"
    status = archetype_definition.get("status")
    if status != "active":
        return f"Archetype '{archetype_code}' is in state '{status}'"

    # Rule 2 — exactly one declaration per applicable modifier code.
    applicable = _text_list(archetype_definition.get("applicable_modifiers"))
    applicable_set = set(applicable)
    declared = {decl.modifier for decl in parsed}
    for modifier_code in applicable:
        if modifier_code not in declared:
            return (
                f"modifier '{modifier_code}' is required by archetype "
                f"'{archetype_code}'"
            )
    for modifier_code in sorted(declared):
        if modifier_code not in applicable_set:
            return (
                f"modifier '{modifier_code}' is not applicable to archetype "
                f"'{archetype_code}'"
            )

    # Rules 3-4 — each declared modifier resolves to an active definition and
    # its value/bounds fit the definition (sorted by modifier code, as 4.3).
    for decl in sorted(parsed, key=lambda item: item.modifier):
        definition = modifier_definitions.get(decl.modifier)
        if definition is None:
            return f"Modifier '{decl.modifier}' does not exist"
        if definition.get("status") != "active":
            return (
                f"Modifier '{decl.modifier}' is in state '{definition.get('status')}'"
            )
        problem = _modifier_value_problem(decl, definition)
        if problem is not None:
            return problem
    return None


def validate_declaration(
    archetype_code: str | None,
    declarations: Sequence[DeclarationInput] | None,
    *,
    archetype_definition: Row | None,
    modifier_definitions: Mapping[str, Row | None],
) -> None:
    """Raise 400 ``InvalidInput`` on the first declaration rule 1-4 problem."""
    problem = declaration_problem(
        archetype_code,
        declarations,
        archetype_definition=archetype_definition,
        modifier_definitions=modifier_definitions,
    )
    if problem is not None:
        raise invalid_input(problem)


# --------------------------------------------------------------------------
# Candidate-vs-active-declaration evaluation and local guards
# --------------------------------------------------------------------------


def validate_active_declarations(
    active_specs: Sequence[ProductSpecViewLike],
    *,
    archetypes: Mapping[str, Row | None],
    modifiers: Mapping[str, Row | None],
) -> None:
    """Evaluate every peer active declaration against the candidate state.

    Each active product-specification declaration must still pass rules 1-4
    with the supplied archetype and modifier definitions; the first invalid
    declaration raises 409 ``StateConflict`` naming the specification version
    (and the offending item through the problem message). A legacy active row
    with no declaration (``archetype`` absent and no ``modifiers``) is ignored
    (VS-ADV-1); an empty list means "no active declarations".
    """
    for spec in active_specs:
        archetype_code = spec.archetype
        declarations = list(spec.modifiers)
        if not archetype_code and not declarations:
            continue
        definition = (
            archetypes.get(archetype_code) if isinstance(archetype_code, str) else None
        )
        problem = declaration_problem(
            archetype_code,
            declarations,
            archetype_definition=definition,
            modifier_definitions=modifiers,
        )
        if problem is not None:
            raise state_conflict(
                f"Active product specification version '{spec.id}' would become "
                f"invalid: {problem}"
            )


def validate_archetype_candidate_declarations(
    candidate_archetype: Row,
    active_specs: Sequence[ProductSpecViewLike],
    *,
    modifier_definitions: Mapping[str, Row | None],
) -> None:
    """Archetype-candidate guard: active specs must stay valid under candidate.

    The candidate archetype definition replaces the stored definition for its
    ``code`` (status, applicable modifier set); modifier definitions stay
    unchanged. Any invalid active declaration is 409 naming the specification
    version. A retirement candidate with an active declaration fails rule 1 as
    ``Archetype '<code>' is in state 'retired'``.
    """
    code = candidate_archetype.get("code")
    if not isinstance(code, str) or not code:
        raise invalid_input("archetype code is required")
    validate_active_declarations(
        active_specs,
        archetypes={code: candidate_archetype},
        modifiers=modifier_definitions,
    )


def validate_modifier_candidate_declarations(
    candidate_modifier: Row,
    active_specs: Sequence[ProductSpecViewLike],
    *,
    archetype_definitions: Mapping[str, Row | None],
    modifier_definitions: Mapping[str, Row | None],
) -> None:
    """Modifier-candidate guard: active specs must stay valid under candidate.

    The candidate modifier definition replaces the stored definition for its
    ``code`` (new status, allowed values or bounds); archetype definitions stay
    unchanged. Any invalid active declaration is 409 naming the specification
    version. Callers run the local modifier guards (retirement and enumerated
    allowed-values edit) separately.
    """
    code = candidate_modifier.get("code")
    if not isinstance(code, str) or not code:
        raise invalid_input("modifier code is required")
    combined: dict[str, Row | None] = dict(modifier_definitions)
    combined[code] = candidate_modifier
    validate_active_declarations(
        active_specs,
        archetypes=archetype_definitions,
        modifiers=combined,
    )


def validate_modifier_retirement(
    modifier_code: str,
    active_archetypes_applying: Sequence[Row],
) -> None:
    """Local guard: refuse retiring a modifier an active archetype applies.

    ``active_archetypes_applying`` is the result of
    ``registry_repository.active_archetypes_applying_modifier`` (``{id,
    code}`` rows); when non-empty the first is named in a 409 ``StateConflict``.
    """
    if active_archetypes_applying:
        archetype_code = _text(active_archetypes_applying[0].get("code"))
        raise state_conflict(
            f"Modifier '{modifier_code}' is referenced by active archetype "
            f"'{archetype_code}'"
        )


def validate_modifier_allowed_values_edit(
    modifier_code: str,
    allowed_values: Sequence[str],
    active_condition_pairs: Sequence[Row],
) -> None:
    """Local guard (F-3): refuse removing a value an active archetype uses.

    ``active_condition_pairs`` is the result of
    ``registry_repository.active_archetype_conditions_for_modifier``
    (``{archetype_id, code, modifier, value}`` rows). A condition pair naming
    this modifier whose value is not in the candidate ``allowed_values`` is a
    409 ``StateConflict`` naming the archetype; removing an unused value passes.
    Integer modifiers never appear in conditions, so their bound edits have no
    local guard (only the active-specification check applies).
    """
    allowed = set(allowed_values)
    for pair in active_condition_pairs:
        if pair.get("modifier") != modifier_code:
            continue
        value = pair.get("value")
        if isinstance(value, str) and value in allowed:
            continue
        archetype_code = _text(pair.get("code"))
        raise state_conflict(
            f"Modifier '{modifier_code}' value '{value}' is used by active "
            f"archetype '{archetype_code}' variant condition"
        )


# --------------------------------------------------------------------------
# Registry status transitions (retire-never-delete, no reactivation)
# --------------------------------------------------------------------------


def evaluate_status_change(
    current_status: str,
    requested_status: str | None,
    *,
    kind: str = "Definition",
    code: str | None = None,
) -> bool:
    """Validate a requested registry status change; return ``True`` on retirement.

    - ``requested_status`` omitted (``None``) or equal to ``current_status``:
      a 200 state no-op (returns ``False``; content edits still apply and no
      event is written).
    - ``active -> retired``: the single retirement transition (returns ``True``,
      the caller emits one event and audits ``lifecycleTransition``).
    - ``retired -> active``: refused with 409 ``StateConflict`` naming the
      definition (retire-never-delete, no reactivation).
    - any status outside ``active``/``retired``: 400 ``InvalidInput``.
    """
    if requested_status is None:
        return False
    if requested_status not in ("active", "retired"):
        raise invalid_input(f"{kind} status must be 'active' or 'retired'")
    if requested_status == current_status:
        return False
    label = f"{kind} '{code}'" if code else kind.lower()
    if current_status == "active" and requested_status == "retired":
        return True
    if current_status == "retired" and requested_status == "active":
        raise state_conflict(
            f"{label} is in state 'retired' and cannot be changed to 'active'"
        )
    raise state_conflict(
        f"{label} is in state '{current_status}' and cannot be changed to "
        f"'{requested_status}'"
    )

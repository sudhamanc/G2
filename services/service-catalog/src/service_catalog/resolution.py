"""Read-only archetype resolution (Workflow C, task 5.6).

``GET /archetypeResolution?productSpecificationVersionId=<uuid>`` — a fixed
computed body (no ``fields=``, no TMF collection wrapper). Authentication only:
no Cedar decision, no ``Idempotency-Key``, no cache, no writes, no outbox row,
no event and no audit record.

The result is computed per request from three sources:

1. the product specification version read synchronously from product-catalog
   with the caller's forwarded bearer token (one bounded GET, no cache);
2. the local archetype (by ``code``), its variants, the modifier definitions for
   its ``applicableModifiers`` and the referenced pattern versions with their
   steps (one read-only local transaction, ``repository.load_pattern``);
3. the single ``ponr=true`` named milestone step of the resolved pattern version
   (the registry stores milestone names only; the step id is derived here).

Order of checks (design › Workflow C): 400 missing/empty version id → canonical
UUID or 404 ``ResolutionNotFound`` naming the version → peer read (404 → 404
naming the version; any other failure → fail-closed 503 ``UpstreamUnavailable``
naming product-catalog) → no archetype for the declared code → 409
``StaleDeclaration`` naming the code → retired archetype → 409 ``StateConflict``
naming it → declaration revalidated against the archetype (rules 1-4) → 409
``StaleDeclaration`` naming the offending modifier/value → variant match (every
condition pair equal; only enumerated declarations participate; pairwise
disjointness guarantees at most one match; none → base) → defensive 409
``StateConflict`` when published pattern content violates the single named
PONR-step invariant or the effective milestone does not equal its step name.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from galaxy_common import (
    TmfApiError,
    TmfErrorKind,
    TmfRequest,
    TmfResponse,
    db,
    tmf_handler,
)
from galaxy_common.db import Executor

from service_catalog import deps, registry_repository, repository, web
from service_catalog.common import Doc, canonical_uuid, invalid_input, state_conflict
from service_catalog.config import API_BASE_PATH, auth_config
from service_catalog.product_catalog_client import ProductSpecView
from service_catalog.registry_validation import (
    ModifierDeclarationLike,
    declaration_problem,
)

__all__ = [
    "match_variant",
    "resolve_archetype",
    "resolve_handler",
]

_VERSION_PARAM = "productSpecificationVersionId"


# --------------------------------------------------------------------------
# Error constructors (fixed reasons; messages name the offending item only)
# --------------------------------------------------------------------------


def _resolution_not_found(version_id: str) -> TmfApiError:
    return TmfApiError(
        TmfErrorKind.NOT_FOUND,
        reason="NotFound",
        message=f"Product specification version '{version_id}' does not exist",
    )


def _upstream_unavailable() -> TmfApiError:
    return TmfApiError(
        TmfErrorKind.DOWNSTREAM_UNAVAILABLE,
        reason="UpstreamUnavailable",
        message=(
            "product-catalog is unavailable; the archetype resolution was not computed"
        ),
    )


def _stale_declaration(message: str) -> TmfApiError:
    return TmfApiError(
        TmfErrorKind.STATE_CONFLICT, reason="StaleDeclaration", message=message
    )


# --------------------------------------------------------------------------
# Query validation and the peer read
# --------------------------------------------------------------------------


def _version_id(request: TmfRequest) -> str:
    """Require a present, non-empty canonical UUID version id.

    Missing or empty → 400 ``InvalidInput``; anything else that is not a
    canonical UUID → 404 ``ResolutionNotFound`` naming the value (before any
    peer call).
    """
    raw = request.query.get(_VERSION_PARAM)
    if raw is None:
        raise invalid_input(f"{_VERSION_PARAM} is required")
    if raw == "":
        raise invalid_input(f"{_VERSION_PARAM} must not be empty")
    canonical = canonical_uuid(raw)
    if canonical is None:
        raise _resolution_not_found(raw)
    return canonical


def _read_product_spec(version_id: str, request: TmfRequest) -> ProductSpecView:
    """One forwarded-token GET; 404 → 404 naming the version, else fail closed.

    Every failure other than the peer's "not found" maps to the fixed 503
    ``UpstreamUnavailable`` naming product-catalog, raised ``from None`` so no
    exception context (which could carry the forwarded token) is attached.
    """
    try:
        return deps.get_catalog().get_product_spec(
            version_id,
            authorization=web.bearer(request),
            correlation_id=web.correlation_id(),
            traceparent=request.headers.get("traceparent"),
        )
    except TmfApiError as exc:
        if exc.kind is TmfErrorKind.NOT_FOUND or (
            exc.kind is TmfErrorKind.VALIDATION and exc.reason == "UnknownReference"
        ):
            raise _resolution_not_found(version_id) from None
        raise _upstream_unavailable() from None
    except Exception:  # noqa: BLE001 - any peer failure fails closed (503)
        raise _upstream_unavailable() from None


# --------------------------------------------------------------------------
# Local read transaction
# --------------------------------------------------------------------------


def _load_registry(
    conn: Executor, code: str
) -> tuple[Doc | None, dict[str, Doc | None], dict[str, Doc | None]]:
    """Load the archetype (with variants), its modifier definitions and patterns.

    One read-only transaction: no writes, no guard row, no audit, no outbox.
    """
    archetype = registry_repository.load_archetype_by_code(conn, code)
    if archetype is None:
        return None, {}, {}

    modifiers: dict[str, Doc | None] = {}
    applicable = archetype.get("applicable_modifiers")
    if isinstance(applicable, list):
        for modifier_code in applicable:
            if isinstance(modifier_code, str) and modifier_code not in modifiers:
                modifiers[modifier_code] = registry_repository.load_modifier_by_code(
                    conn, modifier_code
                )

    pattern_ids: list[str] = []
    base_pattern_id = archetype.get("pattern_id")
    if isinstance(base_pattern_id, str) and base_pattern_id:
        pattern_ids.append(base_pattern_id)
    variants = archetype.get("variants")
    if isinstance(variants, list):
        for variant in variants:
            if not isinstance(variant, Mapping):
                continue
            variant_pattern_id = variant.get("pattern_id")
            if (
                isinstance(variant_pattern_id, str)
                and variant_pattern_id
                and variant_pattern_id not in pattern_ids
            ):
                pattern_ids.append(variant_pattern_id)

    patterns: dict[str, Doc | None] = {
        pattern_id: repository.load_pattern(conn, pattern_id)
        for pattern_id in pattern_ids
    }
    return archetype, modifiers, patterns


# --------------------------------------------------------------------------
# Variant matching, declaration mapping and the PONR step
# --------------------------------------------------------------------------


def match_variant(
    variants: Sequence[Doc],
    declarations: Sequence[ModifierDeclarationLike],
) -> Doc | None:
    """The variant whose condition the declared modifiers satisfy, or ``None``.

    A condition is a conjunction: it matches iff every ``modifier=value`` pair
    equals the declared value. Only enumerated declarations carry a ``value``
    and therefore participate (integer declarations are ignored). Pairwise
    disjointness guarantees at most one variant matches; variants are evaluated
    in their stored ``position`` order, so the result is deterministic for the
    same declaration and registry state.
    """
    declared = {
        decl.modifier: decl.value for decl in declarations if decl.value is not None
    }
    for variant in variants:
        condition = variant.get("condition")
        if not isinstance(condition, list) or not condition:
            continue
        matches = True
        for pair in condition:
            if not isinstance(pair, Mapping):
                matches = False
                break
            modifier = pair.get("modifier")
            value = pair.get("value")
            if (
                not isinstance(modifier, str)
                or not isinstance(value, str)
                or declared.get(modifier) != value
            ):
                matches = False
                break
        if matches:
            return variant
    return None


def _modifier_body(decl: ModifierDeclarationLike) -> dict[str, Any]:
    if decl.value is not None:
        return {"modifier": decl.modifier, "value": decl.value}
    minimum = decl.minimum
    maximum = decl.maximum
    if minimum is None or maximum is None:
        # Unreachable after declaration_problem passed; kept defensive.
        raise _stale_declaration(
            f"Modifier '{decl.modifier}' declaration has invalid integer bounds"
        )
    return {"modifier": decl.modifier, "minimum": minimum, "maximum": maximum}


def _variant_body(variant: Doc) -> dict[str, Any]:
    raw_condition = variant.get("condition")
    if not isinstance(raw_condition, list) or not raw_condition:
        raise state_conflict("Archetype variant condition is invalid")
    condition: list[dict[str, str]] = []
    for pair in raw_condition:
        if not isinstance(pair, Mapping):
            raise state_conflict("Archetype variant condition is invalid")
        modifier = pair.get("modifier")
        value = pair.get("value")
        if not isinstance(modifier, str) or not isinstance(value, str):
            raise state_conflict("Archetype variant condition is invalid")
        condition.append({"modifier": modifier, "value": value})
    pattern_id = variant.get("pattern_id")
    if not isinstance(pattern_id, str) or not pattern_id:
        raise state_conflict("Archetype variant pattern reference is invalid")
    body: dict[str, Any] = {
        "condition": condition,
        "pattern": {
            "id": pattern_id,
            "href": f"{API_BASE_PATH}/fulfillmentPattern/{pattern_id}",
            "@type": "FulfillmentPatternRef",
        },
    }
    override = variant.get("ponr_milestone_override")
    if isinstance(override, str):
        body["ponrMilestone"] = override
    return body


def _step_label(step: Mapping[str, Any], index: int) -> str:
    step_id = step.get("id")
    if isinstance(step_id, str) and step_id:
        return step_id
    return f"#{index}"


def _resolve_ponr_step(pattern: Doc | None, pattern_id: str) -> tuple[str, str]:
    """Return ``(step_id, step_name)`` of the pattern's single named PONR step.

    The save-time invariant (rule 4b) guarantees exactly one named ``ponr=true``
    step on every published pattern referenced by an archetype. Published
    pattern content is immutable, so any violation here is a defensive 409
    ``StateConflict`` naming the pattern and step — never a partial result.
    """
    if pattern is None:
        raise state_conflict(f"Fulfillment pattern '{pattern_id}' does not exist")
    status = pattern.get("lifecycle_status")
    if status != "published":
        raise state_conflict(
            f"Fulfillment pattern '{pattern_id}' is in state '{status}'"
        )
    content = pattern.get("content")
    steps = content.get("steps") if isinstance(content, Mapping) else None
    if not isinstance(steps, list) or any(
        not isinstance(step, Mapping) for step in steps
    ):
        raise state_conflict(
            f"Fulfillment pattern '{pattern_id}' has invalid step content"
        )
    flagged = [
        (index, step)
        for index, step in enumerate(steps)
        if isinstance(step, Mapping) and step.get("ponr") is True
    ]
    if not flagged:
        raise state_conflict(
            f"Fulfillment pattern '{pattern_id}' has no PONR-flagged step"
        )
    if len(flagged) > 1:
        labels = ", ".join(f"'{_step_label(step, index)}'" for index, step in flagged)
        raise state_conflict(
            f"Fulfillment pattern '{pattern_id}' has more than one PONR-flagged "
            f"step: {labels}"
        )
    index, step = flagged[0]
    label = _step_label(step, index)
    name = step.get("name")
    if not isinstance(name, str) or not name.strip():
        raise state_conflict(
            f"Fulfillment pattern '{pattern_id}' PONR-flagged step "
            f"'{label}' has no name"
        )
    step_id = step.get("id")
    if not isinstance(step_id, str) or not step_id.strip():
        raise state_conflict(
            f"Fulfillment pattern '{pattern_id}' PONR-flagged step '{label}' has no id"
        )
    return step_id, name


# --------------------------------------------------------------------------
# Handler (authn only — no Cedar decision, no idempotency)
# --------------------------------------------------------------------------


def resolve_archetype(request: TmfRequest) -> TmfResponse:
    """``GET /archetypeResolution`` — compute the resolution (read-only)."""
    version_id = _version_id(request)
    spec = _read_product_spec(version_id, request)

    code = spec.archetype
    if not isinstance(code, str) or not code:
        raise _stale_declaration(
            f"Product specification version '{version_id}' has no archetype declaration"
        )

    archetype, modifiers, patterns = db.transaction(
        lambda conn: _load_registry(conn, code),
        provider=deps.get_provider(),
    )
    if archetype is None:
        raise _stale_declaration(
            f"Product specification version '{version_id}' declares archetype "
            f"'{code}' which does not exist"
        )

    status = archetype.get("status")
    if status != "active":
        raise state_conflict(
            f"Archetype '{code}' is in state '{status}' and cannot be resolved"
        )

    problem = declaration_problem(
        code,
        list(spec.modifiers),
        archetype_definition=archetype,
        modifier_definitions=modifiers,
    )
    if problem is not None:
        raise _stale_declaration(
            f"Product specification version '{version_id}' declaration is stale "
            f"for archetype '{code}': {problem}"
        )

    raw_variants = archetype.get("variants")
    variants: list[Doc] = (
        [variant for variant in raw_variants if isinstance(variant, dict)]
        if isinstance(raw_variants, list)
        else []
    )
    variant = match_variant(variants, spec.modifiers)

    if variant is not None:
        raw_variant_pattern = variant.get("pattern_id")
        if not isinstance(raw_variant_pattern, str) or not raw_variant_pattern:
            raise state_conflict(
                f"Archetype '{code}' variant pattern reference is invalid"
            )
        pattern_id = raw_variant_pattern
        override = variant.get("ponr_milestone_override")
        effective_milestone = (
            override
            if isinstance(override, str)
            else str(archetype.get("ponr_milestone"))
        )
    else:
        raw_base_pattern = archetype.get("pattern_id")
        if not isinstance(raw_base_pattern, str) or not raw_base_pattern:
            raise state_conflict(
                f"Archetype '{code}' base pattern reference is invalid"
            )
        pattern_id = raw_base_pattern
        effective_milestone = str(archetype.get("ponr_milestone"))

    step_id, step_name = _resolve_ponr_step(patterns.get(pattern_id), pattern_id)
    if effective_milestone != step_name:
        raise state_conflict(
            f"Effective ponrMilestone '{effective_milestone}' does not match "
            f"PONR step name '{step_name}' of pattern '{pattern_id}'"
        )

    pattern = patterns.get(pattern_id)
    assert pattern is not None  # _resolve_ponr_step raised unless it exists
    version_number = pattern.get("version_number")
    if not isinstance(version_number, int) or isinstance(version_number, bool):
        raise state_conflict(
            f"Fulfillment pattern '{pattern_id}' has invalid version content"
        )

    body: dict[str, Any] = {
        "productSpecificationVersionId": version_id,
        "archetype": {
            "id": str(archetype.get("id")),
            "code": str(archetype.get("code")),
            "name": str(archetype.get("name")),
        },
        "modifiers": [_modifier_body(decl) for decl in spec.modifiers],
        "matchedVariant": _variant_body(variant) if variant is not None else None,
        "resolvedPattern": {
            "id": pattern_id,
            "href": f"{API_BASE_PATH}/fulfillmentPattern/{pattern_id}",
            "version": version_number,
            "lifecycleStatus": "published",
        },
        "ponrMilestone": {"name": effective_milestone, "stepId": step_id},
    }
    return TmfResponse(200, body)


#: Authentication-only handler (reads make no Cedar decision) and no
#: ``Idempotency-Key`` (read-only query — design › Handlers).
resolve_handler = tmf_handler(
    resolve_archetype,
    handler_name="archetypeResolution.resolve",
    auth=auth_config(),
)

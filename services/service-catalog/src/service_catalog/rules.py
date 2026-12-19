"""RuleService: decomposition rule versions (ADR-0007, design › Decomposition rule semantics).

Save-time validation order (first failure wins, nothing stored):

1. shape and limits (``InvalidInput``);
2. the product specification version exists in product-catalog (``UnknownReference``;
   upstream failure → ``503 UpstreamUnavailable``) — one GET carrying the caller's token;
3. each predicate's characteristic is declared and its value fits (``InvalidCondition``);
4. each target spec exists and is ``active`` (``UnknownReference`` / ``ReferenceNotActive``);
5. the target role equals the stored role and, when the product links the target, the
   link role (``RoleMismatch``); an unlinked target is accepted (``productLinkCheck``);
6. mappings reference declared characteristics (``InvalidMapping``).

Product-catalog I/O happens **before** the DSQL unit of work (never inside a
transaction). Activation touches the per-product guard row, retires the predecessor
and activates this version in one transaction (G1/G2), emitting one event per
rule whose state changed.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from galaxy_common.db import Executor
from galaxy_common.tmf import TmfApiError, TmfErrorKind
from galaxy_fulfillment_dsl.conditions import InvalidConditionError, parse_condition
from galaxy_fulfillment_dsl.evaluate import InvalidMappingError, check_mappings

from service_catalog import audit
from service_catalog import repository as repo
from service_catalog.common import (
    Doc,
    TransitionSink,
    canonical_uuid,
    invalid_input,
    not_found,
    reject_unknown_keys,
    require_uuid_or_404,
    state_conflict,
    unknown_reference,
)
from service_catalog.product_catalog_client import ProductCatalogPort, ProductSpecView

__all__ = ["RULE_TRANSITIONS", "RuleService", "rule_resource"]

RULE_STATES = ("draft", "active", "retired")
RULE_TRANSITIONS: dict[str, str] = {"draft": "active", "active": "retired"}
_CREATE_KEYS = ("productSpecificationVersionId", "condition", "targets", "environment")
_PATCH_KEYS = ("condition", "targets", "lifecycleStatus")
_TARGET_KEYS = (
    "serviceSpecificationId",
    "serviceRole",
    "multiplicity",
    "characteristicMappings",
)
_ROLES = ("CFS", "RFS")
_MULTIPLICITIES = ("perItem", "perSite")
#: The environments (rule create's ``environment``; direct authoring is dev-only
#: — the Cedar forbid rejects test/prod). Rules carry no effective dates.
_ENVIRONMENTS = ("dev", "test", "prod")
_MAX_TARGETS = 20
_MAX_MAPPINGS = 50


def _error(kind: TmfErrorKind, reason: str, message: str) -> TmfApiError:
    return TmfApiError(kind, reason=reason, message=message)


def rule_resource(rule: Doc) -> Doc:
    """API-shaped body (handlers add ``href``/``@type``)."""
    return {
        "id": rule["id"],
        "productSpecificationVersionId": rule["product_spec_id"],
        "versionNumber": rule["version_number"],
        "lifecycleStatus": rule["lifecycle_status"],
        "conditionVersion": rule["condition_version"],
        "condition": rule["condition"],
        # environment is always present (defaults dev; immutable after creation).
        "environment": rule.get("environment") or "dev",
        "targets": [
            {
                "serviceSpecificationId": t["spec_id"],
                "serviceRole": t["service_role"],
                "multiplicity": t["multiplicity"],
                "characteristicMappings": t["mappings"],
                "productLinkCheck": t["product_link_check"],
            }
            for t in rule["targets"]
        ],
        "createdAt": rule["created_at"],
        "updatedAt": rule["updated_at"],
    }


def _parse_targets(raw: object) -> list[Doc]:
    """Shape validation (step 1); returns repository-shaped targets (no link check yet)."""
    if not isinstance(raw, list) or not 1 <= len(raw) <= _MAX_TARGETS:
        raise invalid_input(f"targets must be an array of 1..{_MAX_TARGETS} targets")
    out: list[Doc] = []
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, dict):
            raise invalid_input("A target must be an object")
        reject_unknown_keys(item, _TARGET_KEYS, "target")
        spec_id = canonical_uuid(item.get("serviceSpecificationId"))
        if spec_id is None:
            raise unknown_reference(
                "serviceSpecificationId must be the UUID of a service specification"
            )
        if spec_id in seen:
            raise invalid_input(
                f"Service specification {spec_id} is targeted more than once"
            )
        seen.add(spec_id)
        if item.get("serviceRole") not in _ROLES:
            raise invalid_input("target serviceRole must be CFS or RFS")
        if item.get("multiplicity") not in _MULTIPLICITIES:
            raise invalid_input("target multiplicity must be perItem or perSite")
        out.append(
            {
                "spec_id": spec_id,
                "service_role": item["serviceRole"],
                "multiplicity": item["multiplicity"],
                "mappings": _parse_mappings(item.get("characteristicMappings", [])),
            }
        )
    return out


def _parse_mappings(raw: object) -> list[Doc]:
    if not isinstance(raw, list) or len(raw) > _MAX_MAPPINGS:
        raise invalid_input(
            f"characteristicMappings must be an array of at most {_MAX_MAPPINGS}"
        )
    seen: set[str] = set()
    out: list[Doc] = []
    for item in raw:
        if not isinstance(item, dict) or set(item) != {"from", "to"}:
            raise invalid_input("A characteristic mapping must be {from, to}")
        source, target = item["from"], item["to"]
        if (
            not isinstance(source, str)
            or not isinstance(target, str)
            or not source
            or not target
        ):
            raise invalid_input(
                "A characteristic mapping needs non-empty from and to names"
            )
        if target in seen:
            raise invalid_input(f"Mapping target '{target}' is mapped more than once")
        seen.add(target)
        out.append({"from": source, "to": target})
    return out


def _stored_targets(rule: Doc) -> list[Doc]:
    return [
        {k: t[k] for k in ("spec_id", "service_role", "multiplicity", "mappings")}
        for t in rule["targets"]
    ]


def _validated_condition(raw: object, product: ProductSpecView) -> list[Doc]:
    try:
        return [
            p.to_dict()
            for p in parse_condition(
                raw if raw is not None else [], product.characteristics
            )
        ]
    except InvalidConditionError as exc:
        raise _error(TmfErrorKind.VALIDATION, "InvalidCondition", str(exc)) from exc


def _checked_targets(
    conn: Executor, targets: Sequence[Doc], product: ProductSpecView
) -> list[Doc]:
    """Steps 4-6: existence/state, roles and link check, mappings."""
    links = dict(product.service_links)
    out: list[Doc] = []
    for target in targets:
        spec = repo.load_spec(conn, target["spec_id"])
        if spec is None:
            raise unknown_reference(
                f"Service specification {target['spec_id']} not found"
            )
        if spec["lifecycle_status"] != "active":
            raise _error(
                TmfErrorKind.VALIDATION,
                "ReferenceNotActive",
                f"Service specification {target['spec_id']} is {spec['lifecycle_status']}, not active",
            )
        if spec["service_role"] != target["service_role"]:
            raise _error(
                TmfErrorKind.VALIDATION,
                "RoleMismatch",
                f"Target {target['spec_id']} declares role {target['service_role']} but the "
                f"specification is {spec['service_role']}",
            )
        link_check = "notLinked"
        if target["spec_id"] in links:
            if links[target["spec_id"]] != target["service_role"]:
                raise _error(
                    TmfErrorKind.VALIDATION,
                    "RoleMismatch",
                    f"Target {target['spec_id']} declares role {target['service_role']} but "
                    f"product-catalog links it as {links[target['spec_id']]}",
                )
            link_check = "linked"
        try:
            check_mappings(
                [(m["from"], m["to"]) for m in target["mappings"]],
                product.characteristics,
                {c["name"] for c in spec["characteristics"]},
            )
        except InvalidMappingError as exc:
            raise _error(TmfErrorKind.VALIDATION, "InvalidMapping", str(exc)) from exc
        out.append({**target, "product_link_check": link_check})
    return out


class RuleService:
    def __init__(
        self,
        repository: repo.Repository,
        product_catalog: ProductCatalogPort,
        *,
        sink: TransitionSink | None = None,
    ) -> None:
        self._repo = repository
        self._catalog = product_catalog
        self._sink = sink

    # -- queries ------------------------------------------------------------

    def list(
        self,
        *,
        offset: int,
        limit: int,
        product_spec_id: str | None = None,
        lifecycle_status: str | None = None,
        environment: str | None = None,
    ) -> tuple[int, list[Doc]]:
        if lifecycle_status is not None and lifecycle_status not in RULE_STATES:
            raise invalid_input("lifecycleStatus filter is invalid")
        if environment is not None and environment not in _ENVIRONMENTS:
            raise invalid_input("environment filter is invalid")
        psv = None
        if product_spec_id is not None:
            psv = canonical_uuid(product_spec_id)
            if psv is None:
                raise invalid_input(
                    "productSpecificationVersionId filter must be a UUID"
                )

        def work(conn: Executor) -> tuple[int, list[Doc]]:
            total, rules = repo.list_rules(
                conn,
                product_spec_id=psv,
                lifecycle_status=lifecycle_status,
                environment=environment,
                offset=offset,
                limit=limit,
            )
            return total, [rule_resource(r) for r in rules]

        return self._repo.run(work)

    def get(self, rule_id: str) -> Doc:
        rid = require_uuid_or_404(rule_id)

        def work(conn: Executor) -> Doc:
            rule = repo.load_rule(conn, rid)
            if rule is None:
                raise not_found()
            return rule_resource(rule)

        return self._repo.run(work)

    # -- commands -----------------------------------------------------------

    def create(
        self,
        raw: object,
        *,
        authorization: str,
        correlation_id: str | None = None,
        traceparent: str | None = None,
    ) -> Doc:
        if not isinstance(raw, dict):
            raise invalid_input("The request body must be a JSON object")
        reject_unknown_keys(raw, _CREATE_KEYS, "decompositionRule")
        psv = canonical_uuid(raw.get("productSpecificationVersionId"))
        if psv is None:
            raise unknown_reference(
                "productSpecificationVersionId must be the UUID of a product specification version"
            )
        targets = _parse_targets(raw.get("targets"))
        condition_raw = raw.get("condition", [])
        if not isinstance(condition_raw, list):
            raise invalid_input("condition must be an array of predicates")
        # environment (default dev; direct authoring is dev-only — the Cedar
        # forbid rejects test/prod at the handler). Rules carry no effective dates.
        environment = raw.get("environment", "dev")
        if environment not in _ENVIRONMENTS:
            raise invalid_input(f"environment must be one of {_ENVIRONMENTS}")
        product = self._catalog.get_product_spec(
            psv,
            authorization=authorization,
            correlation_id=correlation_id,
            traceparent=traceparent,
        )
        condition = _validated_condition(condition_raw, product)

        def work(conn: Executor) -> Doc:
            checked = _checked_targets(conn, targets, product)
            rule = repo.create_rule(
                conn,
                product_spec_id=psv,
                version=None,
                condition_version="1",
                condition=condition,
                targets=checked,
                environment=str(environment),
            )
            # Same-transaction audit row (design D8): a rejected/failed create
            # raises above (before any write) and writes nothing — this runs
            # only on the committing path.
            audit.write(
                conn,
                entity_type="decompositionRule",
                entity_id=rule["id"],
                action="created",
                actor=audit.current_actor(),
                correlation_id=audit.current_correlation_id(),
                environment=str(environment),
                new_values={
                    "productSpecificationVersionId": psv,
                    "versionNumber": rule["version_number"],
                    "environment": str(environment),
                    "lifecycleStatus": rule["lifecycle_status"],
                    "condition": condition,
                },
            )
            return rule_resource(rule)

        return self._repo.run(work)

    def update(
        self,
        rule_id: str,
        raw: object,
        *,
        authorization: str,
        correlation_id: str | None = None,
        traceparent: str | None = None,
    ) -> Doc:
        """Merge-patch: draft content edits, activation and retirement."""
        rid = require_uuid_or_404(rule_id)
        if not isinstance(raw, dict):
            raise invalid_input("The patch body must be a JSON object")
        reject_unknown_keys(raw, _PATCH_KEYS, "decompositionRule")
        if any(v is None for v in raw.values()):
            raise invalid_input("null is not allowed in a merge-patch")
        target = raw.get("lifecycleStatus")
        if "lifecycleStatus" in raw and target not in ("active", "retired"):
            raise invalid_input("lifecycleStatus must be active or retired")
        if "condition" in raw and not isinstance(raw["condition"], list):
            raise invalid_input("condition must be an array of predicates")
        new_targets = _parse_targets(raw["targets"]) if "targets" in raw else None
        edits = "condition" in raw or new_targets is not None

        # Cheap state checks first so a refused edit never costs an upstream call.
        current = self._repo.run(lambda conn: self._load(conn, rid))
        self._check_state(current, edits=edits, target=target)
        product: ProductSpecView | None = None
        if edits or target == "active":
            product = self._catalog.get_product_spec(
                current["product_spec_id"],
                authorization=authorization,
                correlation_id=correlation_id,
                traceparent=traceparent,
            )

        def work(conn: Executor) -> Doc:
            rule = self._load(conn, rid)
            self._check_state(rule, edits=edits, target=target)
            # Capture the new content for the audit diff (the edit block below
            # computes the validated condition/targets).
            new_condition: Any = rule["condition"]
            new_targets_doc: list[Doc] = rule["targets"]
            content_updated = False
            if product is not None and (edits or target == "active"):
                condition = _validated_condition(
                    raw.get("condition", rule["condition"]), product
                )
                targets = _checked_targets(
                    conn,
                    new_targets if new_targets is not None else _stored_targets(rule),
                    product,
                )
                new_condition = condition
                new_targets_doc = targets
                if edits or targets != rule["targets"]:
                    repo.update_rule_content(
                        conn, rid, condition=condition, targets=targets
                    )
                    content_updated = True
            previous = rule["lifecycle_status"]
            predecessor_id: str | None = None
            if target == "active":
                assert product is not None
                if product.lifecycle_status not in ("test", "active"):
                    raise _error(
                        TmfErrorKind.VALIDATION,
                        "ReferenceNotActive",
                        f"Product specification version {rule['product_spec_id']} is "
                        f"{product.lifecycle_status}; it must be test or active",
                    )
                fresh = repo.load_rule(conn, rid) or rule
                predecessor_id = repo.activate_rule(
                    conn,
                    rid,
                    rule["product_spec_id"],
                    [t["spec_id"] for t in fresh["targets"]],
                    rule.get("environment") or "dev",
                )
                if predecessor_id is not None and self._sink is not None:
                    retired = repo.load_rule(conn, predecessor_id)
                    if retired is not None:
                        self._sink.rule_transition(conn, retired, "active")
            elif target == "retired":
                repo.retire_rule(
                    conn, rid, rule["product_spec_id"], rule.get("environment") or "dev"
                )
            # Audit diff (design D8): content edits and lifecycle transitions.
            # Activation records the retirement of the prior version in the same
            # change (context). A rejected transition raises above (before any
            # write) and writes nothing.
            audit_action = "lifecycleTransition" if target is not None else "updated"
            old_values: dict[str, Any] = {}
            new_values: dict[str, Any] = {}
            if content_updated:
                old_values["condition"] = rule["condition"]
                new_values["condition"] = new_condition
                old_values["targets"] = rule["targets"]
                new_values["targets"] = new_targets_doc
            if target is not None:
                old_values["lifecycleStatus"] = previous
                new_values["lifecycleStatus"] = str(target)
            context: dict[str, Any] = {}
            if predecessor_id is not None:
                context["predecessorRetired"] = predecessor_id
            audit.write(
                conn,
                entity_type="decompositionRule",
                entity_id=rid,
                action=audit_action,
                actor=audit.current_actor(),
                correlation_id=audit.current_correlation_id(),
                environment=rule.get("environment") or "dev",
                old_values=old_values,
                new_values=new_values,
                context=context,
            )
            updated = repo.load_rule(conn, rid) or {}
            if target is not None and self._sink is not None:
                self._sink.rule_transition(conn, updated, previous)
            return rule_resource(updated)

        return self._repo.run(work)

    @staticmethod
    def _load(conn: Executor, rule_id: str) -> Doc:
        rule = repo.load_rule(conn, rule_id)
        if rule is None:
            raise not_found()
        return rule

    @staticmethod
    def _check_state(rule: Mapping[str, Any], *, edits: bool, target: object) -> None:
        status = rule["lifecycle_status"]
        if edits and status != "draft":
            raise state_conflict(
                f"A {status} rule version cannot be edited; a new version must be created"
            )
        if target is not None and RULE_TRANSITIONS.get(status) != target:
            raise state_conflict(f"Invalid lifecycle transition {status} → {target}")

    def delete(self, rule_id: str) -> None:
        rid = require_uuid_or_404(rule_id)

        def work(conn: Executor) -> None:
            rule = repo.load_rule(conn, rid)
            if rule is None:
                raise not_found()
            repo.delete_rule(conn, rid)
            # Same-transaction audit row (design D8): a guarded-delete rejection
            # raises above (before any write) and writes nothing.
            audit.write(
                conn,
                entity_type="decompositionRule",
                entity_id=rid,
                action="deleted",
                actor=audit.current_actor(),
                correlation_id=audit.current_correlation_id(),
                environment=rule.get("environment") or "dev",
                old_values={"lifecycleStatus": rule["lifecycle_status"]},
            )

        self._repo.run(work)

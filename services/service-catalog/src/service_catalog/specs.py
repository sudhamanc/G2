"""SpecService: service specification lifecycle, characteristics and pattern pointer.

Domain rules (design › Service specification rules, spec › service-catalog):

* lifecycle ``draft → test → active → retired`` only; any other transition
  (same-state, backward, skip) is ``409 StateConflict`` naming ``current → target``;
* ``serviceRole``, ids and versions are immutable; content (name, description,
  characteristics) is editable only in ``draft``/``test``;
* all pure validation (allow-lists, characteristic definitions) happens **before**
  any state read or write (rc-1/rc-2), and responses are built inside the
  transaction;
* ``fulfillable`` is derived solely from the pattern pointer (D10); attach/detach
  is a pointer update allowed on ``active`` specs and publishes no event.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from datetime import datetime
from decimal import Decimal
from typing import Any

from galaxy_common.db import Executor
from galaxy_fulfillment_dsl.conditions import is_number, to_decimal

from service_catalog import audit
from service_catalog import repository as repo
from service_catalog.common import (
    Doc,
    TransitionSink,
    canonical_uuid,
    invalid_input,
    not_found,
    not_yet_effective,
    reject_unknown_keys,
    require_uuid_or_404,
    slugify,
    state_conflict,
    unknown_reference,
)

__all__ = [
    "SPEC_TRANSITIONS",
    "SpecService",
    "parse_characteristics",
    "spec_resource",
]

SPEC_STATES = ("draft", "test", "active", "retired")
SPEC_ROLES = ("CFS", "RFS")
#: The only allowed transitions.
SPEC_TRANSITIONS: dict[str, str] = {
    "draft": "test",
    "test": "active",
    "active": "retired",
}

_CREATE_KEYS = (
    "name",
    "description",
    "serviceRole",
    "familyName",
    "version",
    "characteristics",
    "environment",
    "validFrom",
    "validTo",
)
_PATCH_KEYS = (
    "name",
    "description",
    "characteristics",
    "lifecycleStatus",
    "validFrom",
    "validTo",
)
_CHAR_KEYS = ("name", "valueType", "required", "constraints")
_CONSTRAINT_KEYS = ("allowedValues", "minValue", "maxValue")
_VALUE_TYPES = ("string", "integer", "decimal", "boolean")
#: The environments (the create payload's ``environment``; direct authoring is
#: dev-only — the Cedar forbid rejects test/prod).
_ENVIRONMENTS = ("dev", "test", "prod")
_CHAR_NAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_.-]{0,63}$")
_MAX_CHARACTERISTICS = 100
_MAX_ALLOWED_VALUES = 100


# --------------------------------------------------------------------------
# Characteristics
# --------------------------------------------------------------------------


def _fits(value_type: str, value: object) -> bool:
    if value_type == "string":
        return isinstance(value, str) and len(value) <= 256
    if value_type == "boolean":
        return isinstance(value, bool)
    if value_type == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    return is_number(value)


def parse_characteristics(raw: object) -> list[Doc]:
    """Validate API-shaped characteristics; return the repository shape.

    Violations are ``400 InvalidInput`` naming the characteristic.
    """
    if not isinstance(raw, list) or len(raw) > _MAX_CHARACTERISTICS:
        raise invalid_input(
            f"characteristics must be an array of at most {_MAX_CHARACTERISTICS}"
        )
    out: list[Doc] = []
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, dict):
            raise invalid_input("A characteristic must be an object")
        reject_unknown_keys(item, _CHAR_KEYS, "characteristic")
        name = item.get("name")
        if not isinstance(name, str) or not _CHAR_NAME_RE.match(name):
            raise invalid_input(
                "A characteristic name must match ^[A-Za-z][A-Za-z0-9_.-]{0,63}$"
            )
        if name in seen:
            raise invalid_input(f"Characteristic '{name}' is declared more than once")
        seen.add(name)
        value_type = item.get("valueType")
        if value_type not in _VALUE_TYPES:
            raise invalid_input(
                f"Characteristic '{name}': valueType must be one of {_VALUE_TYPES}"
            )
        required = item.get("required", False)
        if not isinstance(required, bool):
            raise invalid_input(f"Characteristic '{name}': required must be a boolean")
        constraints = item.get("constraints") or {}
        if not isinstance(constraints, dict):
            raise invalid_input(
                f"Characteristic '{name}': constraints must be an object"
            )
        reject_unknown_keys(
            constraints, _CONSTRAINT_KEYS, f"characteristic '{name}' constraints"
        )
        out.append(_parse_constraints(name, value_type, bool(required), constraints))
    return out


def _parse_constraints(
    name: str, value_type: str, required: bool, constraints: Doc
) -> Doc:
    low, high = constraints.get("minValue"), constraints.get("maxValue")
    for label, bound in (("minValue", low), ("maxValue", high)):
        if bound is None:
            continue
        if value_type not in ("integer", "decimal"):
            raise invalid_input(
                f"Characteristic '{name}': {label} applies to numeric types only"
            )
        if not is_number(bound):
            raise invalid_input(f"Characteristic '{name}': {label} must be a number")
    if low is not None and high is not None and to_decimal(low) > to_decimal(high):
        raise invalid_input(
            f"Characteristic '{name}': minValue must not exceed maxValue"
        )
    allowed = constraints.get("allowedValues")
    if allowed is not None:
        if (
            not isinstance(allowed, list)
            or not 1 <= len(allowed) <= _MAX_ALLOWED_VALUES
        ):
            raise invalid_input(
                f"Characteristic '{name}': allowedValues needs 1..{_MAX_ALLOWED_VALUES} entries"
            )
        if not all(_fits(value_type, v) for v in allowed):
            raise invalid_input(
                f"Characteristic '{name}': allowedValues must all be of type {value_type}"
            )
    return {
        "name": name,
        "value_type": value_type,
        "required": required,
        "min_value": low,
        "max_value": high,
        "allowed_values": allowed,
    }


def _number_out(value: Any) -> int | float:
    if isinstance(value, Decimal):
        return int(value) if value == value.to_integral_value() else float(value)
    return value  # type: ignore[no-any-return]


def _characteristic_resource(char: Doc) -> Doc:
    out: Doc = {
        "name": char["name"],
        "valueType": char["value_type"],
        "required": char["required"],
    }
    constraints: Doc = {}
    if char.get("allowed_values") is not None:
        constraints["allowedValues"] = char["allowed_values"]
    if char.get("min_value") is not None:
        constraints["minValue"] = _number_out(char["min_value"])
    if char.get("max_value") is not None:
        constraints["maxValue"] = _number_out(char["max_value"])
    if constraints:
        out["constraints"] = constraints
    return out


def spec_resource(spec: Doc) -> Doc:
    """The API-shaped resource body (handlers add ``href``/``@type``)."""
    out: Doc = {
        "id": spec["id"],
        "name": spec["name"],
        "lifecycleStatus": spec["lifecycle_status"],
        "serviceRole": spec["service_role"],
        "version": spec["version_number"],
        "familyName": spec["family_name"],
        # environment is always present (defaults dev; immutable after creation).
        "environment": spec.get("environment") or "dev",
        "fulfillable": spec["fulfillment_pattern_id"] is not None,
        "createdAt": spec["created_at"],
        "updatedAt": spec["updated_at"],
    }
    if spec.get("description") is not None:
        out["description"] = spec["description"]
    # Effective dates: absent = unbounded (omitted from the body when unset).
    valid_from = _iso(spec.get("valid_from"))
    valid_to = _iso(spec.get("valid_to"))
    if valid_from is not None:
        out["validFrom"] = valid_from
    if valid_to is not None:
        out["validTo"] = valid_to
    if spec["fulfillment_pattern_id"] is not None:
        out["fulfillmentPatternRef"] = {"id": spec["fulfillment_pattern_id"]}
    if "characteristics" in spec:
        out["characteristics"] = [
            _characteristic_resource(c) for c in spec["characteristics"]
        ]
    return out


def _iso(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)


# --------------------------------------------------------------------------
# Body validation
# --------------------------------------------------------------------------


def _text(
    body: Mapping[str, Any], key: str, *, required: bool, max_len: int
) -> str | None:
    if key not in body:
        if required:
            raise invalid_input(f"{key} is required")
        return None
    value = body[key]
    if not isinstance(value, str) or (key != "description" and not value.strip()):
        raise invalid_input(f"{key} must be a non-empty string")
    if len(value) > max_len:
        raise invalid_input(f"{key} must be at most {max_len} characters")
    return value


def _body(raw: object, what: str) -> Mapping[str, Any]:
    if not isinstance(raw, dict):
        raise invalid_input(f"{what} must be a JSON object")
    return raw


def _parse_datetime(value: object, key: str) -> datetime | None:
    """Parse an optional ISO 8601 date-time (a malformed value is a 400)."""
    if value is None:
        return None
    if not isinstance(value, str):
        raise invalid_input(f"{key} must be an ISO 8601 date-time string")
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        raise invalid_input(f"{key} must be an ISO 8601 date-time string") from None


def _validate_effective_window(
    valid_from: datetime | None, valid_to: datetime | None
) -> None:
    """Raise a 400 ``InvalidInput`` when ``valid_to <= valid_from`` (both set).

    The window check runs on the **effective** window (the patch values over the
    stored ones) at the boundary, so nothing is stored on the failure path. An
    absent bound means unbounded (``None``)."""
    if valid_from is not None and valid_to is not None and valid_to <= valid_from:
        raise invalid_input(
            f"validTo {_iso(valid_to)} must be after validFrom {_iso(valid_from)}"
        )


# --------------------------------------------------------------------------
# Service
# --------------------------------------------------------------------------


class SpecService:
    """Service specification commands and queries (one unit of work each)."""

    def __init__(
        self, repository: repo.Repository, *, sink: TransitionSink | None = None
    ) -> None:
        self._repo = repository
        self._sink = sink

    # -- queries ------------------------------------------------------------

    def list(
        self,
        *,
        offset: int,
        limit: int,
        lifecycle_status: str | None = None,
        service_role: str | None = None,
        name: str | None = None,
        family_name: str | None = None,
        environment: str | None = None,
    ) -> tuple[int, list[Doc]]:
        if lifecycle_status is not None and lifecycle_status not in SPEC_STATES:
            raise invalid_input("lifecycleStatus filter is invalid")
        if service_role is not None and service_role not in SPEC_ROLES:
            raise invalid_input("serviceRole filter is invalid")
        if environment is not None and environment not in _ENVIRONMENTS:
            raise invalid_input("environment filter is invalid")
        family_key = slugify(family_name) if family_name is not None else None

        def work(conn: Executor) -> tuple[int, list[Doc]]:
            total, specs = repo.list_specs(
                conn,
                lifecycle_status=lifecycle_status,
                service_role=service_role,
                family_key=family_key,
                name=name,
                environment=environment,
                offset=offset,
                limit=limit,
            )
            return total, [
                spec_resource(
                    {**s, "characteristics": repo.load_characteristics(conn, s["id"])}
                )
                for s in specs
            ]

        return self._repo.run(work)

    def get(self, spec_id: str) -> Doc:
        sid = require_uuid_or_404(spec_id)

        def work(conn: Executor) -> Doc:
            spec = repo.load_spec(conn, sid)
            if spec is None:
                raise not_found()
            return spec_resource(spec)

        return self._repo.run(work)

    # -- commands -----------------------------------------------------------

    def create(self, raw: object) -> Doc:
        """Create a draft version (a new family, or the next version of one)."""
        body = _body(raw, "The request body")
        if "lifecycleStatus" in body:
            raise invalid_input(
                "lifecycleStatus is server-assigned and must not be supplied"
            )
        reject_unknown_keys(body, _CREATE_KEYS, "serviceSpecification")
        name = _text(body, "name", required=True, max_len=200)
        description = _text(body, "description", required=False, max_len=2000)
        family_name = _text(body, "familyName", required=False, max_len=200)
        role = body.get("serviceRole")
        if role not in SPEC_ROLES:
            raise invalid_input("serviceRole must be CFS or RFS")
        version = body.get("version")
        if "version" in body and (
            not isinstance(version, int) or isinstance(version, bool) or version < 1
        ):
            raise invalid_input("version must be an integer >= 1")
        characteristics = (
            parse_characteristics(body["characteristics"])
            if "characteristics" in body
            else []
        )
        # environment (default dev; direct authoring is dev-only — the Cedar
        # forbid rejects test/prod at the handler) + effective dates.
        environment = body.get("environment", "dev")
        if environment not in _ENVIRONMENTS:
            raise invalid_input(f"environment must be one of {_ENVIRONMENTS}")
        valid_from = _parse_datetime(body.get("validFrom"), "validFrom")
        valid_to = _parse_datetime(body.get("validTo"), "validTo")
        _validate_effective_window(valid_from, valid_to)
        assert name is not None
        family = family_name or name
        family_key = slugify(family)
        if not family_key:
            raise invalid_input("familyName must contain letters or digits")

        def work(conn: Executor) -> Doc:
            spec = repo.create_spec(
                conn,
                family_key=family_key,
                family_name=family,
                version=version,
                name=name,
                description=description,
                service_role=str(role),
                characteristics=characteristics,
                environment=str(environment),
                valid_from=valid_from,
                valid_to=valid_to,
            )
            # Same-transaction audit row (design D8): a rejected/failed create
            # raises above (before any write) and writes nothing — this runs
            # only on the committing path.
            audit.write(
                conn,
                entity_type="serviceSpecification",
                entity_id=spec["id"],
                action="created",
                actor=audit.current_actor(),
                correlation_id=audit.current_correlation_id(),
                environment=spec["environment"],
                new_values={
                    "name": spec["name"],
                    "version": spec["version_number"],
                    "serviceRole": spec["service_role"],
                    "environment": spec["environment"],
                    "lifecycleStatus": spec["lifecycle_status"],
                },
            )
            return spec_resource(spec)

        return self._repo.run(work)

    def update(self, spec_id: str, raw: object) -> Doc:
        """Merge-patch: closed allow-list, then content/date edit and/or transition."""
        sid = require_uuid_or_404(spec_id)
        patch = _body(raw, "The patch body")
        reject_unknown_keys(patch, _PATCH_KEYS, "serviceSpecification")
        if any(value is None for value in patch.values()):
            raise invalid_input("null is not allowed in a merge-patch")
        name = _text(patch, "name", required=False, max_len=200)
        description = _text(patch, "description", required=False, max_len=2000)
        characteristics = (
            parse_characteristics(patch["characteristics"])
            if "characteristics" in patch
            else None
        )
        target = patch.get("lifecycleStatus")
        if "lifecycleStatus" in patch and target not in SPEC_STATES:
            raise invalid_input(f"lifecycleStatus must be one of {SPEC_STATES}")
        # Effective dates (absent = no change; a present value is a non-null
        # ISO 8601 string — nulls were rejected above).
        valid_from_patch = (
            _parse_datetime(patch["validFrom"], "validFrom")
            if "validFrom" in patch
            else None
        )
        valid_to_patch = (
            _parse_datetime(patch["validTo"], "validTo") if "validTo" in patch else None
        )
        dates_present = "validFrom" in patch or "validTo" in patch
        has_content = (
            name is not None or description is not None or characteristics is not None
        )

        def work(conn: Executor) -> Doc:
            spec = repo.load_spec(conn, sid, with_characteristics=False)
            if spec is None:
                raise not_found()
            current = spec["lifecycle_status"]
            # Content AND the effective dates are editable only on draft/test;
            # on active/retired the version is immutable.
            if (has_content or dates_present) and current not in ("draft", "test"):
                raise state_conflict(
                    f"A {current} version cannot be edited; create a new draft version"
                )
            # Effective-window check (400, stores nothing): the patch values over
            # the stored ones (an absent bound means unbounded).
            if dates_present:
                effective_from = (
                    valid_from_patch if "validFrom" in patch else spec.get("valid_from")
                )
                effective_to = (
                    valid_to_patch if "validTo" in patch else spec.get("valid_to")
                )
                _validate_effective_window(effective_from, effective_to)
            if target is not None:
                self._check_transition(conn, sid, current, str(target))
            # Audit diff (design D8): the merge-patch diff computed from the
            # loaded (pre-change) snapshot — top-level keys diffed, arrays
            # compared wholesale. A lifecycle transition records
            # {lifecycleStatus: old/new}; the action reflects it.
            audit_action = "lifecycleTransition" if target is not None else "updated"
            old_values: dict[str, Any] = {}
            new_values: dict[str, Any] = {}
            if "name" in patch:
                old_values["name"] = spec["name"]
                new_values["name"] = name
            if "description" in patch:
                old_values["description"] = spec.get("description")
                new_values["description"] = description
            if "validFrom" in patch:
                old_values["validFrom"] = _iso(spec.get("valid_from"))
                new_values["validFrom"] = _iso(valid_from_patch)
            if "validTo" in patch:
                old_values["validTo"] = _iso(spec.get("valid_to"))
                new_values["validTo"] = _iso(valid_to_patch)
            if "characteristics" in patch:
                old_values["characteristics"] = repo.load_characteristics(conn, sid)
                new_values["characteristics"] = characteristics
            if target is not None:
                old_values["lifecycleStatus"] = current
                new_values["lifecycleStatus"] = str(target)
            if has_content:
                repo.update_spec_content(
                    conn,
                    sid,
                    name=name,
                    description=description,
                    characteristics=characteristics,
                )
            if dates_present:
                repo.update_spec_effective_dates(
                    conn, sid, effective_from, effective_to
                )
            if target is not None:
                repo.set_spec_lifecycle(conn, sid, current=current, new=str(target))
            # Same-transaction audit row (design D8): a rejected transition
            # raises above (before any write) and writes nothing — this runs
            # only on the committing path.
            audit.write(
                conn,
                entity_type="serviceSpecification",
                entity_id=sid,
                action=audit_action,
                actor=audit.current_actor(),
                correlation_id=audit.current_correlation_id(),
                environment=spec["environment"],
                old_values=old_values,
                new_values=new_values,
            )
            updated = repo.load_spec(conn, sid) or {}
            if target is not None and self._sink is not None:
                self._sink.spec_transition(conn, updated, current)
            return spec_resource(updated)

        return self._repo.run(work)

    @staticmethod
    def _check_transition(
        conn: Executor, spec_id: str, current: str, target: str
    ) -> None:
        if SPEC_TRANSITIONS.get(current) != target:
            raise state_conflict(f"Invalid lifecycle transition {current} → {target}")
        if target == "active":
            # The activation gate (design D6): the test → active transition
            # re-checks valid_from (now() from the database). A future
            # valid_from → 409 NotYetEffective naming the date; state unchanged,
            # NO event (the raise aborts the transaction before any write).
            blocking = repo.check_activation_gate(conn, spec_id)
            if blocking is not None:
                raise not_yet_effective(
                    f"Cannot activate: validFrom {_iso(blocking)} has not passed yet"
                )
        if target == "retired":
            rule = repo.rule_referrer_of_spec(conn, spec_id, states=("active",))
            if rule is not None:
                raise state_conflict(
                    f"Cannot retire: active decomposition rule {rule['id']} "
                    f"(product specification {rule['product_spec_id']} v{rule['version_number']}) "
                    "targets this specification"
                )

    def delete(self, spec_id: str) -> None:
        sid = require_uuid_or_404(spec_id)

        def work(conn: Executor) -> None:
            spec = repo.load_spec(conn, sid, with_characteristics=False)
            if spec is None:
                raise not_found()
            repo.delete_spec(conn, sid)
            # Same-transaction audit row (design D8): a guarded-delete rejection
            # raises above (before any write) and writes nothing.
            audit.write(
                conn,
                entity_type="serviceSpecification",
                entity_id=sid,
                action="deleted",
                actor=audit.current_actor(),
                correlation_id=audit.current_correlation_id(),
                environment=spec["environment"],
                old_values={"lifecycleStatus": spec["lifecycle_status"]},
            )

        self._repo.run(work)

    def attach_pattern(self, spec_id: str, pattern_id: object) -> Doc:
        """Point an ``active`` spec at a ``published`` pattern of the same version."""
        sid = require_uuid_or_404(spec_id)
        pid = _pattern_id(pattern_id)

        def work(conn: Executor) -> Doc:
            spec = repo.load_spec(conn, sid, with_characteristics=False)
            if spec is None:
                raise not_found()
            old_pattern = spec.get("fulfillment_pattern_id")
            repo.attach_pattern(conn, sid, pid)
            # Same-transaction audit row (design D8): a guarded attach raises
            # above (before any write) and writes nothing.
            audit.write(
                conn,
                entity_type="serviceSpecification",
                entity_id=sid,
                action="updated",
                actor=audit.current_actor(),
                correlation_id=audit.current_correlation_id(),
                environment=spec["environment"],
                old_values={"fulfillmentPatternId": old_pattern},
                new_values={"fulfillmentPatternId": pid},
            )
            return spec_resource(repo.load_spec(conn, sid) or {})

        return self._repo.run(work)

    def detach_pattern(self, spec_id: str) -> Doc:
        sid = require_uuid_or_404(spec_id)

        def work(conn: Executor) -> Doc:
            spec = repo.load_spec(conn, sid, with_characteristics=False)
            if spec is None:
                raise not_found()
            old_pattern = spec.get("fulfillment_pattern_id")
            repo.detach_pattern(conn, sid)
            # Same-transaction audit row (design D8).
            audit.write(
                conn,
                entity_type="serviceSpecification",
                entity_id=sid,
                action="updated",
                actor=audit.current_actor(),
                correlation_id=audit.current_correlation_id(),
                environment=spec["environment"],
                old_values={"fulfillmentPatternId": old_pattern},
                new_values={"fulfillmentPatternId": None},
            )
            return spec_resource(repo.load_spec(conn, sid) or {})

        return self._repo.run(work)


def _pattern_id(value: object) -> str:
    pid = canonical_uuid(value)
    if pid is None:
        raise unknown_reference(
            "fulfillmentPatternRef.id must be the id of a fulfillment pattern"
        )
    return pid

"""Unit tests for the umbrella roll-up (task 3.1).

Covers the roll-up matrix (pure ``map_rollup`` and the transactional
``apply_rollup``), the two internal-only roll-up transition exceptions, the
own-flow / final-state guards, the zero-child rule, the handler hooks
(fulfillment status report, unhold, cancellation and child acceptance), the
exactly-one-event behaviour (nothing for a non-changing roll-up, a redelivered
child change or a rejected command) and the bounded OCC retry.

The pure mapping and state-machine tests need no I/O; the transactional and
handler tests run through the in-memory DSQL fake and the delivered router.
"""

from __future__ import annotations

import json
import uuid
from typing import Any

import pytest
from conftest import ACTIVE_VERSION_ID
from galaxy_common.testing import make_api_event
from galaxy_common.tmf import TmfApiError, TmfErrorKind
from product_ordering_fakedb import FakeDSQL, FakeDSQLProvider
from product_ordering_principals import CPQ_M2M, ORDER_OPERATIONS

from product_ordering import deps, domain, project_client, rollup, router, validation

#: Outcomes that close an umbrella's roll-up (the zero-child rule must never
#: produce one of these).
COMPLETION_OUTCOMES = frozenset({"completed", "failed", "partial", "cancelled"})

BASE = "/tmf-api/productOrderingManagement/v5"
COLLECTION = f"{BASE}/productOrder"
CANCEL = f"{BASE}/cancelProductOrder"


@pytest.fixture(autouse=True)
def _idempotency_table(moto_table: Any) -> Any:
    """Every command in these suites is idempotency-wrapped."""
    return moto_table


class _FakeProjectClient:
    """A minimal release-view client for the child-acceptance roll-up tests.

    The project carries the released site ``site-a`` that the child-acceptance
    fixtures name in ``place`` (the released-site gate of task 3.4).
    """

    def get_release_view(
        self, project_id: str, *, correlation_id: str = ""
    ) -> project_client.ProjectReleaseView:
        return project_client.ProjectReleaseView.model_validate(
            {
                "customerProjectId": project_id,
                "customerExternalId": "cust-1",
                "state": "active",
                "sites": [
                    {
                        "siteCode": "site-a",
                        "releaseState": "released",
                        "changePath": "inFlightChange",
                    }
                ],
            }
        )


@pytest.fixture(autouse=True)
def _project_management_stub(monkeypatch: pytest.MonkeyPatch) -> Any:
    client = _FakeProjectClient()
    monkeypatch.setattr(
        validation, "get_project_management_client", lambda: client, raising=False
    )
    return client


@pytest.fixture(autouse=True)
def _agreement_stub(agreement_client: Any) -> Any:
    agreement_client.agreements["agr-1"] = {
        "id": "agr-1",
        "status": "active",
        "agreementPeriod": {
            "startDateTime": "2026-01-01T00:00:00Z",
            "endDateTime": "2027-06-30T00:00:00Z",
        },
        "engagedParty": [{"id": "cust-1"}],
        "agreementItem": [
            {
                "id": "ai-1",
                "productSpecification": {"id": ACTIVE_VERSION_ID},
                "quantity": 5,
            }
        ],
    }
    return agreement_client


def _body(result: dict[str, Any]) -> Any:
    return json.loads(result["body"]) if result["body"] else None


def _order_seed_row(
    order_id: str,
    *,
    state: str,
    classification: str | None = None,
    parent_order_id: str | None = None,
    external_id: str | None = None,
) -> dict[str, Any]:
    return {
        "id": order_id,
        "external_id": external_id,
        "state": state,
        "category": None,
        "description": None,
        "priority": None,
        "requested_start_date": None,
        "requested_completion_date": None,
        "order_payload": {
            "@type": "ProductOrder",
            "relatedParty": [
                {"role": "customer", "partyOrPartyRole": {"id": "cust-1"}}
            ],
            "agreementReference": {"id": "agr-1"},
        },
        "agreement_reference_id": "agr-1",
        "agreement_reference_href": None,
        "intake_path": None,
        "contracted_value_validation": None,
        "order_classification": classification,
        "parent_order_id": parent_order_id,
        "created_at": "2026-12-06T18:00:00+00:00",
        "updated_at": "2026-12-06T18:00:00+00:00",
    }


def _seed_order(
    dsql: Any,
    *,
    state: str,
    classification: str | None = None,
    parent_order_id: str | None = None,
    external_id: str | None = None,
) -> str:
    order_id = str(uuid.uuid4())
    dsql.seed(
        "product_order",
        [
            _order_seed_row(
                order_id,
                state=state,
                classification=classification,
                parent_order_id=parent_order_id,
                external_id=external_id,
            )
        ],
    )
    return order_id


def _seed_umbrella(dsql: Any, *, state: str) -> str:
    return _seed_order(dsql, state=state, classification="umbrella")


def _seed_child(
    dsql: Any,
    parent_id: str,
    *,
    state: str,
    classification: str = "child",
) -> str:
    return _seed_order(
        dsql,
        state=state,
        classification=classification,
        parent_order_id=parent_id,
    )


def _order_row(dsql: Any, order_id: str) -> dict[str, Any]:
    for row in dsql.tables.get("product_order", []):
        if str(row["id"]) == order_id:
            return row
    raise AssertionError(f"order {order_id} not found")


def _outbox_rows(dsql: Any) -> list[dict[str, Any]]:
    return list(dsql.tables.get("product_ordering_outbox", []))


AUDIT_TABLE = "audit_record"


def _audit_rows(dsql: Any) -> list[dict[str, Any]]:
    return list(dsql.tables.get(AUDIT_TABLE, []))


def _report(
    order_id: str,
    payload: dict[str, Any],
    *,
    key: str = "key-r",
    correlation: str | None = None,
) -> dict[str, Any]:
    headers = {"Idempotency-Key": key}
    if correlation is not None:
        headers["X-Correlation-Id"] = correlation
    return router.handler(
        make_api_event(
            method="POST",
            path=f"{COLLECTION}/{order_id}/fulfillmentStatusReport",
            headers=headers,
            body=payload,
        ),
        None,
    )


def _action(order_id: str, action: str) -> dict[str, Any]:
    return router.handler(
        make_api_event(method="POST", path=f"{COLLECTION}/{order_id}/{action}"), None
    )


def _cancel(order_id: str, *, key: str = "key-c") -> dict[str, Any]:
    return router.handler(
        make_api_event(
            method="POST",
            path=CANCEL,
            headers={"Idempotency-Key": key},
            body={
                "@type": "CancelProductOrder",
                "productOrder": {"@type": "ProductOrderRef", "id": order_id},
                "cancellationReason": "Customer withdrew the request",
            },
        ),
        None,
    )


def _child_create_event(
    parent_id: str,
    *,
    key: str = "key-child",
    external_id: str = "ext-child-1",
) -> dict[str, Any]:
    return make_api_event(
        method="POST",
        path=COLLECTION,
        headers={"Idempotency-Key": key},
        body={
            "@type": "ProductOrder",
            "externalId": [
                {
                    "@type": "ExternalIdentifier",
                    "owner": "cpq-simulator",
                    "externalIdentifierType": "ProductOrder",
                    "id": external_id,
                }
            ],
            "productOrderItem": [
                {
                    "id": "1",
                    "action": "add",
                    "product": {
                        "@type": "Product",
                        "productSpecification": {
                            "id": ACTIVE_VERSION_ID,
                            "version": "1",
                            "@type": "ProductSpecificationRef",
                        },
                        "productCharacteristic": [
                            {
                                "name": "bandwidthMbps",
                                "valueType": "integer",
                                "value": 100,
                            }
                        ],
                    },
                }
            ],
            "relatedParty": [
                {"role": "customer", "partyOrPartyRole": {"id": "cust-1"}}
            ],
            "place": [{"@type": "GeographicSite", "name": "Site A", "code": "site-a"}],
            "agreementReference": {
                "id": "agr-1",
                "href": "/tmf-api/agreementManagement/v5/agreement/agr-1",
                "@type": "AgreementRef",
            },
            "parentOrderReference": {
                "id": parent_id,
                "href": f"{COLLECTION}/{parent_id}",
                "@type": "ProductOrderRef",
            },
            "projectReference": {
                "id": "proj-1",
                "href": ("/tmf-api/projectManagement/v5/customerProject/proj-1"),
                "@type": "CustomerProjectRef",
            },
        },
    )


def _transactional_create_event(
    *, key: str = "key-t", external_id: str = "ext-t-1"
) -> dict[str, Any]:
    return make_api_event(
        method="POST",
        path=COLLECTION,
        headers={"Idempotency-Key": key},
        body={
            "@type": "ProductOrder",
            "externalId": [
                {
                    "@type": "ExternalIdentifier",
                    "owner": "cpq-simulator",
                    "externalIdentifierType": "ProductOrder",
                    "id": external_id,
                }
            ],
            "productOrderItem": [
                {
                    "id": "1",
                    "action": "add",
                    "product": {
                        "@type": "Product",
                        "productSpecification": {
                            "id": ACTIVE_VERSION_ID,
                            "version": "1",
                            "@type": "ProductSpecificationRef",
                        },
                        "productCharacteristic": [
                            {
                                "name": "bandwidthMbps",
                                "valueType": "integer",
                                "value": 100,
                            }
                        ],
                    },
                }
            ],
        },
    )


class _SerializationConflict(Exception):
    """A fabricated DSQL OCC conflict (SQLSTATE 40001)."""

    sqlstate = "40001"


class _FlakyUmbrellaUpdateDSQL(FakeDSQL):
    """Raise a retryable OCC conflict on the umbrella update ``fail_times``
    times, then behave normally."""

    def __init__(self, *, umbrella_id: str, fail_times: int) -> None:
        super().__init__()
        self.umbrella_id = umbrella_id
        self.fail_times = fail_times
        self.umbrella_update_attempts = 0

    def execute(self, sql: str, params: tuple[Any, ...] | None = None) -> Any:
        if (
            "UPDATE product_order SET state" in sql
            and params is not None
            and len(params) >= 2
            and str(params[1]) == self.umbrella_id
        ):
            self.umbrella_update_attempts += 1
            if self.umbrella_update_attempts <= self.fail_times:
                raise _SerializationConflict()
        return super().execute(sql, params)


# ==========================================================================
# State machine — the two internal-only roll-up transitions
# ==========================================================================


def test_allowed_rollup_transitions_add_the_two_exceptions() -> None:
    """The roll-up set is the command set plus exactly the two exceptions."""
    assert "failed" not in domain.ALLOWED_TRANSITIONS["acknowledged"]
    assert "cancelled" not in domain.ALLOWED_TRANSITIONS["inProgress"]
    assert domain.ALLOWED_ROLLUP_TRANSITIONS["acknowledged"] == (
        domain.ALLOWED_TRANSITIONS["acknowledged"] | {"failed"}
    )
    assert domain.ALLOWED_ROLLUP_TRANSITIONS["inProgress"] == (
        domain.ALLOWED_TRANSITIONS["inProgress"] | {"cancelled"}
    )
    for state in domain.STATES - {"acknowledged", "inProgress"}:
        assert (
            domain.ALLOWED_ROLLUP_TRANSITIONS[state]
            == (domain.ALLOWED_TRANSITIONS[state])
        )
    assert set(domain.ALLOWED_ROLLUP_TRANSITIONS) == set(domain.ALLOWED_TRANSITIONS)


@pytest.mark.parametrize(
    ("current", "target"),
    [
        ("acknowledged", "failed"),
        ("inProgress", "cancelled"),
    ],
)
def test_validate_transition_still_rejects_command_driven_exception_targets(
    current: str, target: str
) -> None:
    """A command/report path still 409s on either internal-only target."""
    with pytest.raises(TmfApiError) as excinfo:
        domain.validate_transition(current, target)
    assert excinfo.value.kind is TmfErrorKind.STATE_CONFLICT
    assert excinfo.value.reason == "StateConflict"
    assert f"{current} -> {target}" in str(excinfo.value.message)


@pytest.mark.parametrize(
    ("current", "target"),
    [
        ("acknowledged", "failed"),
        ("inProgress", "cancelled"),
    ],
)
def test_validate_rollup_transition_allows_the_two_exceptions(
    current: str, target: str
) -> None:
    """The internal roll-up transition set allows both exceptions."""
    domain.validate_rollup_transition(current, target)


@pytest.mark.parametrize(
    ("current", "target"),
    [
        ("inProgress", "acknowledged"),  # never backwards
        ("acknowledged", "completed"),  # must progress through inProgress
        ("completed", "partial"),  # final state
    ],
)
def test_validate_rollup_transition_rejects_disallowed_edges(
    current: str, target: str
) -> None:
    with pytest.raises(TmfApiError) as excinfo:
        domain.validate_rollup_transition(current, target)
    assert excinfo.value.kind is TmfErrorKind.STATE_CONFLICT
    assert excinfo.value.reason == "StateConflict"


# ==========================================================================
# Pure roll-up mapping — every child combination
# ==========================================================================


@pytest.mark.parametrize(
    ("children", "expected"),
    [
        # zero / still-acknowledged children
        ([], "acknowledged"),
        (["acknowledged"], "acknowledged"),
        (["acknowledged", "acknowledged"], "acknowledged"),
        # any non-final child → inProgress
        (["pending"], "inProgress"),
        (["held"], "inProgress"),
        (["inProgress"], "inProgress"),
        (["assessingCancellation"], "inProgress"),
        (["pendingCancellation"], "inProgress"),
        (["acknowledged", "inProgress"], "inProgress"),
        (["acknowledged", "completed"], "inProgress"),
        (["inProgress", "completed"], "inProgress"),
        # all completed
        (["completed"], "completed"),
        (["completed", "completed"], "completed"),
        # all cancelled
        (["cancelled"], "cancelled"),
        (["cancelled", "cancelled"], "cancelled"),
        # failed: no completed/partial, at least one failed/rejected
        (["failed"], "failed"),
        (["failed", "failed"], "failed"),
        (["rejected"], "failed"),
        (["rejected", "rejected"], "failed"),
        (["failed", "rejected"], "failed"),
        (["cancelled", "failed"], "failed"),
        (["cancelled", "rejected"], "failed"),
        # partial: everything else (at least one completed/partial or mixed)
        (["partial"], "partial"),
        (["partial", "partial"], "partial"),
        (["completed", "failed"], "partial"),
        (["completed", "partial"], "partial"),
        (["completed", "cancelled"], "partial"),
        (["completed", "rejected"], "partial"),
        (["partial", "failed"], "partial"),
        (["partial", "rejected"], "partial"),
        (["partial", "cancelled"], "partial"),
        (["cancelled", "completed"], "partial"),
    ],
)
def test_map_rollup(children: list[str], expected: str) -> None:
    assert domain.map_rollup(children) == expected


def test_zero_children_never_maps_to_a_completion_outcome() -> None:
    mapped = domain.map_rollup([])
    assert mapped not in COMPLETION_OUTCOMES
    assert mapped == "acknowledged"


# ==========================================================================
# Transactional roll-up applier — the full matrix
# ==========================================================================


@pytest.mark.parametrize(
    ("child_states", "expected"),
    [
        (["completed"], "completed"),
        (["completed", "completed"], "completed"),
        (["failed"], "failed"),
        (["failed", "failed"], "failed"),
        (["rejected"], "failed"),
        (["rejected", "rejected"], "failed"),
        (["failed", "rejected"], "failed"),
        (["cancelled"], "cancelled"),
        (["cancelled", "cancelled"], "cancelled"),
        (["partial"], "partial"),
        (["partial", "partial"], "partial"),
        (["completed", "partial"], "partial"),
        (["completed", "failed"], "partial"),
        (["completed", "cancelled"], "partial"),
        (["completed", "rejected"], "partial"),
        (["partial", "failed"], "partial"),
        (["cancelled", "completed"], "partial"),
        (["cancelled", "failed"], "failed"),
    ],
)
def test_apply_rollup_final_child_matrix(
    dsql: Any, child_states: list[str], expected: str
) -> None:
    """Every final-child combination applies and publishes one parent event."""
    umbrella = _seed_umbrella(dsql, state="inProgress")
    for child_state in child_states:
        _seed_child(dsql, umbrella, state=child_state)
    row = rollup.apply_rollup(dsql, umbrella, correlation_id="corr-rollup")
    assert row is not None
    assert _order_row(dsql, umbrella)["state"] == expected
    envelope = row.envelope
    assert envelope["type"] == ("galaxy.product-ordering.ProductOrderStateChangeEvent")
    assert envelope["subject"] == umbrella
    assert envelope["orderid"] == umbrella
    assert envelope["correlationid"] == "corr-rollup"
    assert envelope["data"]["event"]["productOrder"] == {
        "id": umbrella,
        "state": expected,
    }
    assert len(_outbox_rows(dsql)) == 1


def test_apply_rollup_acknowledged_to_failed_exception_applies(dsql: Any) -> None:
    """``acknowledged → failed`` applies through the roll-up set, no 409."""
    umbrella = _seed_umbrella(dsql, state="acknowledged")
    _seed_child(dsql, umbrella, state="rejected")
    row = rollup.apply_rollup(dsql, umbrella, correlation_id="corr-exc-1")
    assert row is not None
    assert _order_row(dsql, umbrella)["state"] == "failed"
    assert row.envelope["data"]["event"]["productOrder"]["state"] == "failed"


def test_apply_rollup_in_progress_to_cancelled_exception_applies(
    dsql: Any,
) -> None:
    """``inProgress → cancelled`` applies through the roll-up set, no 409."""
    umbrella = _seed_umbrella(dsql, state="inProgress")
    _seed_child(dsql, umbrella, state="cancelled")
    _seed_child(dsql, umbrella, state="cancelled")
    row = rollup.apply_rollup(dsql, umbrella, correlation_id="corr-exc-2")
    assert row is not None
    assert _order_row(dsql, umbrella)["state"] == "cancelled"
    assert row.envelope["data"]["event"]["productOrder"]["state"] == "cancelled"


@pytest.mark.parametrize(
    "state",
    [
        "pending",
        "held",
        "assessingCancellation",
        "pendingCancellation",
        "cancelled",
        "rejected",
        "completed",
        "failed",
        "partial",
    ],
)
def test_apply_rollup_never_overwrites_own_flow_or_final_state(
    dsql: Any, state: str
) -> None:
    """Own-flow states (and final roll-up states) are never overwritten."""
    umbrella = _seed_umbrella(dsql, state=state)
    _seed_child(dsql, umbrella, state="completed")
    row = rollup.apply_rollup(dsql, umbrella, correlation_id="corr-guard")
    assert row is None
    assert _order_row(dsql, umbrella)["state"] == state
    assert _outbox_rows(dsql) == []


def test_apply_rollup_never_moves_in_progress_back_to_acknowledged(
    dsql: Any,
) -> None:
    umbrella = _seed_umbrella(dsql, state="inProgress")
    _seed_child(dsql, umbrella, state="acknowledged")
    row = rollup.apply_rollup(dsql, umbrella, correlation_id="corr-back")
    assert row is None
    assert _order_row(dsql, umbrella)["state"] == "inProgress"
    assert _outbox_rows(dsql) == []


def test_apply_rollup_no_change_returns_none_and_publishes_nothing(
    dsql: Any,
) -> None:
    umbrella = _seed_umbrella(dsql, state="inProgress")
    _seed_child(dsql, umbrella, state="acknowledged")
    _seed_child(dsql, umbrella, state="inProgress")
    row = rollup.apply_rollup(dsql, umbrella, correlation_id="corr-same")
    assert row is None
    assert _order_row(dsql, umbrella)["state"] == "inProgress"
    assert _outbox_rows(dsql) == []


def test_apply_rollup_zero_children_never_moves_to_a_completion_outcome(
    dsql: Any,
) -> None:
    acknowledged = _seed_umbrella(dsql, state="acknowledged")
    in_progress = _seed_umbrella(dsql, state="inProgress")
    for umbrella in (acknowledged, in_progress):
        row = rollup.apply_rollup(dsql, umbrella, correlation_id="corr-zero")
        assert row is None
    assert _order_row(dsql, acknowledged)["state"] == "acknowledged"
    assert _order_row(dsql, in_progress)["state"] == "inProgress"
    assert _outbox_rows(dsql) == []


def test_apply_rollup_ignores_child_revisions_and_non_umbrella_rows(
    dsql: Any,
) -> None:
    """Only ``order_classification = 'child'`` rows count in the roll-up."""
    umbrella = _seed_umbrella(dsql, state="inProgress")
    _seed_child(dsql, umbrella, state="completed")
    # A revision of a child is not a counting child (would map partial if
    # counted alongside the completed child).
    _seed_child(dsql, umbrella, state="failed", classification="childRevision")
    _seed_child(dsql, umbrella, state="failed", classification="transactional")
    row = rollup.apply_rollup(dsql, umbrella, correlation_id="corr-rev")
    assert row is not None
    assert _order_row(dsql, umbrella)["state"] == "completed"
    # A non-umbrella row never rolls up its own children.
    child = _seed_order(dsql, state="inProgress", classification="child")
    assert rollup.apply_rollup(dsql, child, correlation_id="corr-child") is None


def test_apply_rollup_unknown_umbrella_is_none(dsql: Any) -> None:
    assert rollup.apply_rollup(dsql, str(uuid.uuid4()), correlation_id="corr-x") is None


# ==========================================================================
# Audit trail — every roll-up transition is a state transition (F-04)
# ==========================================================================


def test_apply_rollup_writes_one_state_change_audit_entry(dsql: Any) -> None:
    """A roll-up transition writes exactly one ``stateChange`` audit entry for
    the umbrella in the same transaction (old/new state, correlation id, order
    id, system actor when no caller is in context)."""
    umbrella = _seed_umbrella(dsql, state="acknowledged")
    _seed_child(dsql, umbrella, state="rejected")
    row = rollup.apply_rollup(dsql, umbrella, correlation_id="corr-audit")
    assert row is not None
    entries = [r for r in _audit_rows(dsql) if r["entity_type"] == "productOrder"]
    assert len(entries) == 1
    entry = entries[0]
    assert entry["action"] == "stateChange"
    assert entry["entity_id"] == umbrella  # no externalId → the umbrella uuid
    assert entry["order_id"] == umbrella
    assert entry["old_values"] == {"state": "acknowledged"}
    assert entry["new_values"] == {"state": "failed"}
    assert entry["correlation_id"] == "corr-audit"
    assert entry["actor_type"] == "system"


def test_apply_rollup_audit_uses_the_umbrella_external_id_when_present(
    dsql: Any,
) -> None:
    umbrella = _seed_order(
        dsql,
        state="inProgress",
        classification="umbrella",
        external_id="ext-umbrella-audit",
    )
    _seed_child(dsql, umbrella, state="completed")
    assert rollup.apply_rollup(dsql, umbrella, correlation_id="corr-ext") is not None
    entries = _audit_rows(dsql)
    assert len(entries) == 1
    assert entries[0]["entity_id"] == "ext-umbrella-audit"
    assert entries[0]["order_id"] == umbrella


def test_apply_rollup_audit_uses_the_triggering_actor_from_the_handler(
    as_caller: Any, dsql: Any, vp: Any, publisher: Any
) -> None:
    as_caller(ORDER_OPERATIONS)
    umbrella = _seed_umbrella(dsql, state="acknowledged")
    child = _seed_child(dsql, umbrella, state="acknowledged")
    result = _report(
        child, {"signal": "orderRejected"}, correlation="corr-rollup-actor"
    )
    assert result["statusCode"] == 200
    umbrella_entries = [
        r
        for r in _audit_rows(dsql)
        if r["action"] == "stateChange" and r["entity_id"] == umbrella
    ]
    assert len(umbrella_entries) == 1
    entry = umbrella_entries[0]
    assert entry["order_id"] == umbrella
    assert entry["old_values"] == {"state": "acknowledged"}
    assert entry["new_values"] == {"state": "failed"}
    assert entry["actor_id"] == ORDER_OPERATIONS.subject
    assert entry["actor_type"] == "human"
    assert entry["correlation_id"] == "corr-rollup-actor"


def test_apply_rollup_no_change_and_guards_write_no_audit_entry(dsql: Any) -> None:
    unchanged = _seed_umbrella(dsql, state="inProgress")
    _seed_child(dsql, unchanged, state="inProgress")
    assert rollup.apply_rollup(dsql, unchanged, correlation_id="corr-noop") is None
    guarded = _seed_umbrella(dsql, state="held")
    _seed_child(dsql, guarded, state="completed")
    assert rollup.apply_rollup(dsql, guarded, correlation_id="corr-guard") is None
    assert rollup.apply_rollup(dsql, str(uuid.uuid4()), correlation_id="corr-x") is None
    assert _audit_rows(dsql) == []


def test_redelivered_and_rejected_child_changes_write_no_extra_audit_entry(
    as_caller: Any, dsql: Any, vp: Any, publisher: Any
) -> None:
    as_caller(ORDER_OPERATIONS)
    # A rejected child transition never reaches the roll-up: no audit entry.
    rejected_umbrella = _seed_umbrella(dsql, state="acknowledged")
    rejected_child = _seed_child(dsql, rejected_umbrella, state="acknowledged")
    rejected = _report(rejected_child, {"signal": "workComplete"}, key="key-bad")
    assert rejected["statusCode"] == 409
    assert _audit_rows(dsql) == []
    # A redelivered child completion replays: the umbrella transition is audited
    # once, not twice.
    umbrella = _seed_umbrella(dsql, state="inProgress")
    child = _seed_child(dsql, umbrella, state="inProgress")
    first = _report(child, {"signal": "workComplete"}, key="key-done")
    assert first["statusCode"] == 200
    second = _report(
        child, {"signal": "workComplete"}, key="key-done", correlation="corr-2"
    )
    assert second["statusCode"] == 200
    umbrella_audit = [
        r
        for r in _audit_rows(dsql)
        if r["entity_id"] == umbrella and r["action"] == "stateChange"
    ]
    assert len(umbrella_audit) == 1
    assert umbrella_audit[0]["old_values"] == {"state": "inProgress"}
    assert umbrella_audit[0]["new_values"] == {"state": "completed"}


# ==========================================================================
# Handler hooks — child state changes roll up to the parent
# ==========================================================================


def test_child_state_change_publishes_for_child_and_parent(
    as_caller: Any, dsql: Any, vp: Any, publisher: Any
) -> None:
    as_caller(ORDER_OPERATIONS)
    umbrella = _seed_umbrella(dsql, state="acknowledged")
    child = _seed_child(dsql, umbrella, state="acknowledged")
    result = _report(child, {"signal": "firstActivity"}, correlation="corr-1")
    assert result["statusCode"] == 200
    assert _body(result)["state"] == "inProgress"
    assert _order_row(dsql, child)["state"] == "inProgress"
    assert _order_row(dsql, umbrella)["state"] == "inProgress"
    assert len(publisher.published) == 2
    child_env, parent_env = publisher.published
    assert child_env["subject"] == child
    assert child_env["orderid"] == child
    assert child_env["correlationid"] == "corr-1"
    assert child_env["data"]["event"]["productOrder"] == {
        "id": child,
        "state": "inProgress",
    }
    assert parent_env["type"] == (
        "galaxy.product-ordering.ProductOrderStateChangeEvent"
    )
    assert parent_env["subject"] == umbrella
    assert parent_env["orderid"] == umbrella
    assert parent_env["correlationid"] == "corr-1"
    assert parent_env["data"]["event"]["productOrder"] == {
        "id": umbrella,
        "state": "inProgress",
    }


def test_child_completion_publishes_for_both_orders(
    as_caller: Any, dsql: Any, vp: Any, publisher: Any
) -> None:
    as_caller(ORDER_OPERATIONS)
    umbrella = _seed_umbrella(dsql, state="inProgress")
    child = _seed_child(dsql, umbrella, state="inProgress")
    result = _report(child, {"signal": "workComplete"}, correlation="corr-done")
    assert result["statusCode"] == 200
    assert _order_row(dsql, child)["state"] == "completed"
    assert _order_row(dsql, umbrella)["state"] == "completed"
    assert len(publisher.published) == 2
    assert [env["subject"] for env in publisher.published] == [child, umbrella]
    assert [
        env["data"]["event"]["productOrder"]["state"] for env in publisher.published
    ] == ["completed", "completed"]


def test_order_rejected_on_child_moves_acknowledged_umbrella_to_failed(
    as_caller: Any, dsql: Any, vp: Any, publisher: Any
) -> None:
    """Single child rejected from acknowledged → umbrella failed (exception)."""
    as_caller(ORDER_OPERATIONS)
    umbrella = _seed_umbrella(dsql, state="acknowledged")
    child = _seed_child(dsql, umbrella, state="acknowledged")
    result = _report(child, {"signal": "orderRejected"}, correlation="corr-rej")
    assert result["statusCode"] == 200
    assert _order_row(dsql, child)["state"] == "rejected"
    assert _order_row(dsql, umbrella)["state"] == "failed"
    parent_events = [env for env in publisher.published if env["subject"] == umbrella]
    assert len(parent_events) == 1
    assert parent_events[0]["data"]["event"]["productOrder"] == {
        "id": umbrella,
        "state": "failed",
    }


def test_accepting_child_order_keeps_acknowledged_umbrella_acknowledged(
    as_caller: Any,
    dsql: Any,
    vp: Any,
    catalog: Any,
    publisher: Any,
) -> None:
    as_caller(CPQ_M2M)
    umbrella = _seed_umbrella(dsql, state="acknowledged")
    result = router.handler(
        _child_create_event(umbrella, key="key-child-1", external_id="ext-c-1"),
        None,
    )
    assert result["statusCode"] == 201
    body = _body(result)
    child_id = body["id"]
    assert body["state"] == "acknowledged"
    assert body["parentOrderReference"]["id"] == umbrella
    assert body["projectReference"]["id"] == "proj-1"
    assert _order_row(dsql, umbrella)["state"] == "acknowledged"
    child_row = _order_row(dsql, child_id)
    assert child_row["order_classification"] == "child"
    assert child_row["parent_order_id"] == umbrella
    assert [env["type"] for env in publisher.published] == [
        "galaxy.product-ordering.ProductOrderCreateEvent"
    ]
    assert publisher.published[0]["subject"] == child_id
    assert not any(env["subject"] == umbrella for env in publisher.published)


@pytest.mark.parametrize("umbrella_state", ["held", "pending", "inProgress"])
def test_accepting_child_while_umbrella_is_own_flow_or_in_progress_moves_nothing(
    as_caller: Any,
    dsql: Any,
    vp: Any,
    catalog: Any,
    publisher: Any,
    umbrella_state: str,
) -> None:
    """A child acceptance never moves a held/pending umbrella and publishes
    no parent event; it never moves an inProgress umbrella back either."""
    as_caller(CPQ_M2M)
    umbrella = _seed_umbrella(dsql, state=umbrella_state)
    result = router.handler(
        _child_create_event(umbrella, key="key-child-2", external_id="ext-c-2"),
        None,
    )
    assert result["statusCode"] == 201
    child_id = _body(result)["id"]
    assert _order_row(dsql, umbrella)["state"] == umbrella_state
    assert [env["type"] for env in publisher.published] == [
        "galaxy.product-ordering.ProductOrderCreateEvent"
    ]
    assert publisher.published[0]["subject"] == child_id
    assert not any(env["subject"] == umbrella for env in publisher.published)


def test_held_umbrella_is_not_overwritten_by_child_completion(
    as_caller: Any, dsql: Any, vp: Any, publisher: Any
) -> None:
    as_caller(ORDER_OPERATIONS)
    umbrella = _seed_umbrella(dsql, state="held")
    child = _seed_child(dsql, umbrella, state="inProgress")
    result = _report(child, {"signal": "workComplete"}, key="key-held")
    assert result["statusCode"] == 200
    assert _order_row(dsql, child)["state"] == "completed"
    assert _order_row(dsql, umbrella)["state"] == "held"
    assert len(publisher.published) == 1
    assert publisher.published[0]["subject"] == child
    assert not any(env["subject"] == umbrella for env in publisher.published)


def test_pending_umbrella_is_not_overwritten_by_child_completion(
    as_caller: Any, dsql: Any, vp: Any, publisher: Any
) -> None:
    as_caller(ORDER_OPERATIONS)
    umbrella = _seed_umbrella(dsql, state="pending")
    child = _seed_child(dsql, umbrella, state="inProgress")
    result = _report(child, {"signal": "workComplete"}, key="key-pending")
    assert result["statusCode"] == 200
    assert _order_row(dsql, child)["state"] == "completed"
    assert _order_row(dsql, umbrella)["state"] == "pending"
    assert len(publisher.published) == 1
    assert publisher.published[0]["subject"] == child
    assert not any(env["subject"] == umbrella for env in publisher.published)


def test_cancelling_acknowledged_child_rolls_up_umbrella(
    as_caller: Any, dsql: Any, vp: Any, publisher: Any
) -> None:
    as_caller(ORDER_OPERATIONS)
    umbrella = _seed_umbrella(dsql, state="acknowledged")
    child = _seed_child(dsql, umbrella, state="acknowledged")
    result = _cancel(child, key="key-cancel-child")
    assert result["statusCode"] == 201
    assert _order_row(dsql, child)["state"] == "cancelled"
    assert _order_row(dsql, umbrella)["state"] == "cancelled"
    assert [env["subject"] for env in publisher.published] == [
        child,
        child,
        child,
        umbrella,
    ]
    assert publisher.published[-1]["data"]["event"]["productOrder"] == {
        "id": umbrella,
        "state": "cancelled",
    }


def test_all_children_cancelled_moves_in_progress_umbrella_to_cancelled(
    as_caller: Any, dsql: Any, vp: Any, publisher: Any
) -> None:
    as_caller(ORDER_OPERATIONS)
    umbrella = _seed_umbrella(dsql, state="inProgress")
    child1 = _seed_child(dsql, umbrella, state="inProgress")
    child2 = _seed_child(dsql, umbrella, state="inProgress")
    _cancel(child1, key="key-c1")
    _report(child1, {"signal": "cancellationConfirmed"}, key="key-conf-1")
    _cancel(child2, key="key-c2")
    assert _order_row(dsql, umbrella)["state"] == "inProgress"
    publisher.published.clear()
    last = _report(child2, {"signal": "cancellationConfirmed"}, key="key-conf-2")
    assert last["statusCode"] == 200
    assert _order_row(dsql, child1)["state"] == "cancelled"
    assert _order_row(dsql, child2)["state"] == "cancelled"
    assert _order_row(dsql, umbrella)["state"] == "cancelled"
    parent_events = [env for env in publisher.published if env["subject"] == umbrella]
    assert len(parent_events) == 1
    assert parent_events[0]["data"]["event"]["productOrder"]["state"] == ("cancelled")


# ==========================================================================
# Leaving an own-flow state (unhold / informationProvided)
# ==========================================================================


def test_resumed_held_umbrella_with_final_child_completes(
    as_caller: Any, dsql: Any, vp: Any, publisher: Any
) -> None:
    as_caller(ORDER_OPERATIONS)
    umbrella = _seed_umbrella(dsql, state="held")
    _seed_child(dsql, umbrella, state="completed")
    result = _action(umbrella, "unhold")
    assert result["statusCode"] == 200
    assert _body(result)["state"] == "completed"
    assert _order_row(dsql, umbrella)["state"] == "completed"
    assert len(publisher.published) == 2
    assert [env["subject"] for env in publisher.published] == [umbrella, umbrella]
    assert [
        env["data"]["event"]["productOrder"]["state"] for env in publisher.published
    ] == ["inProgress", "completed"]


def test_resumed_held_umbrella_with_child_in_progress_stays_in_progress(
    as_caller: Any, dsql: Any, vp: Any, publisher: Any
) -> None:
    as_caller(ORDER_OPERATIONS)
    umbrella = _seed_umbrella(dsql, state="held")
    _seed_child(dsql, umbrella, state="inProgress")
    result = _action(umbrella, "unhold")
    assert result["statusCode"] == 200
    assert _body(result)["state"] == "inProgress"
    assert len(publisher.published) == 1
    assert publisher.published[0]["data"]["event"]["productOrder"] == {
        "id": umbrella,
        "state": "inProgress",
    }


def test_resumed_held_umbrella_with_no_children_stays_in_progress(
    as_caller: Any, dsql: Any, vp: Any, publisher: Any
) -> None:
    as_caller(ORDER_OPERATIONS)
    umbrella = _seed_umbrella(dsql, state="held")
    result = _action(umbrella, "unhold")
    assert result["statusCode"] == 200
    assert _body(result)["state"] == "inProgress"
    assert _order_row(dsql, umbrella)["state"] == "inProgress"
    assert len(publisher.published) == 1
    assert publisher.published[0]["data"]["event"]["productOrder"]["state"] == (
        "inProgress"
    )


def test_resumed_pending_umbrella_with_final_child_completes(
    as_caller: Any, dsql: Any, vp: Any, publisher: Any
) -> None:
    as_caller(ORDER_OPERATIONS)
    umbrella = _seed_umbrella(dsql, state="pending")
    _seed_child(dsql, umbrella, state="completed")
    result = _report(umbrella, {"signal": "informationProvided"}, key="key-inf-1")
    assert result["statusCode"] == 200
    assert _body(result)["state"] == "completed"
    assert _order_row(dsql, umbrella)["state"] == "completed"
    assert len(publisher.published) == 2
    assert [env["subject"] for env in publisher.published] == [umbrella, umbrella]
    assert [
        env["data"]["event"]["productOrder"]["state"] for env in publisher.published
    ] == ["inProgress", "completed"]


def test_resumed_pending_umbrella_with_child_in_progress_stays_in_progress(
    as_caller: Any, dsql: Any, vp: Any, publisher: Any
) -> None:
    as_caller(ORDER_OPERATIONS)
    umbrella = _seed_umbrella(dsql, state="pending")
    _seed_child(dsql, umbrella, state="inProgress")
    result = _report(umbrella, {"signal": "informationProvided"}, key="key-inf-2")
    assert result["statusCode"] == 200
    assert _body(result)["state"] == "inProgress"
    assert len(publisher.published) == 1
    assert publisher.published[0]["data"]["event"]["productOrder"] == {
        "id": umbrella,
        "state": "inProgress",
    }


def test_resumed_pending_umbrella_with_no_children_stays_in_progress(
    as_caller: Any, dsql: Any, vp: Any, publisher: Any
) -> None:
    as_caller(ORDER_OPERATIONS)
    umbrella = _seed_umbrella(dsql, state="pending")
    result = _report(umbrella, {"signal": "informationProvided"}, key="key-inf-3")
    assert result["statusCode"] == 200
    assert _body(result)["state"] == "inProgress"
    assert _order_row(dsql, umbrella)["state"] == "inProgress"
    assert len(publisher.published) == 1


# ==========================================================================
# Exactly-one-event behaviour and guards
# ==========================================================================


def test_non_changing_rollup_publishes_no_parent_event(
    as_caller: Any, dsql: Any, vp: Any, publisher: Any
) -> None:
    as_caller(ORDER_OPERATIONS)
    umbrella = _seed_umbrella(dsql, state="inProgress")
    child1 = _seed_child(dsql, umbrella, state="acknowledged")
    _seed_child(dsql, umbrella, state="inProgress")
    result = _report(child1, {"signal": "firstActivity"}, key="key-nc")
    assert result["statusCode"] == 200
    assert _order_row(dsql, child1)["state"] == "inProgress"
    assert _order_row(dsql, umbrella)["state"] == "inProgress"
    assert len(publisher.published) == 1
    assert publisher.published[0]["subject"] == child1
    assert not any(env["subject"] == umbrella for env in publisher.published)


def test_redelivered_child_change_publishes_nothing_more(
    as_caller: Any, dsql: Any, vp: Any, publisher: Any
) -> None:
    as_caller(ORDER_OPERATIONS)
    umbrella = _seed_umbrella(dsql, state="inProgress")
    child = _seed_child(dsql, umbrella, state="inProgress")
    first = _report(child, {"signal": "workComplete"}, key="key-done")
    assert first["statusCode"] == 200
    assert len(publisher.published) == 2
    # The same report redelivered under the same Idempotency-Key replays.
    second = _report(
        child, {"signal": "workComplete"}, key="key-done", correlation="corr-2"
    )
    assert second["statusCode"] == 200
    assert _body(second)["state"] == "completed"
    assert len(publisher.published) == 2
    assert _order_row(dsql, umbrella)["state"] == "completed"


def test_rejected_child_transition_publishes_nothing_for_child_or_parent(
    as_caller: Any, dsql: Any, vp: Any, publisher: Any
) -> None:
    as_caller(ORDER_OPERATIONS)
    umbrella = _seed_umbrella(dsql, state="acknowledged")
    child = _seed_child(dsql, umbrella, state="acknowledged")
    result = _report(child, {"signal": "workComplete"}, key="key-bad")
    assert result["statusCode"] == 409
    assert _order_row(dsql, child)["state"] == "acknowledged"
    assert _order_row(dsql, umbrella)["state"] == "acknowledged"
    assert publisher.published == []


def test_command_driven_report_to_failed_from_acknowledged_is_409(
    as_caller: Any, dsql: Any, vp: Any, publisher: Any
) -> None:
    """The command/report path still rejects the internal-only target."""
    as_caller(ORDER_OPERATIONS)
    umbrella = _seed_umbrella(dsql, state="acknowledged")
    result = _report(umbrella, {"signal": "workFailed"}, key="key-fail")
    assert result["statusCode"] == 409
    assert _order_row(dsql, umbrella)["state"] == "acknowledged"
    assert publisher.published == []


def test_child_revision_is_not_a_rollup_child(
    as_caller: Any, dsql: Any, vp: Any, publisher: Any
) -> None:
    as_caller(ORDER_OPERATIONS)
    umbrella = _seed_umbrella(dsql, state="inProgress")
    child = _seed_child(dsql, umbrella, state="inProgress")
    # A failed revision of the child must not turn the roll-up to partial.
    _seed_child(dsql, umbrella, state="failed", classification="childRevision")
    result = _report(child, {"signal": "workComplete"}, key="key-rev")
    assert result["statusCode"] == 200
    assert _order_row(dsql, umbrella)["state"] == "completed"
    parent_events = [env for env in publisher.published if env["subject"] == umbrella]
    assert len(parent_events) == 1
    assert parent_events[0]["data"]["event"]["productOrder"]["state"] == ("completed")


# ==========================================================================
# Acceptance classification (the roll-up's key and counting filter)
# ==========================================================================


def test_accepting_transactional_order_stamps_transactional_classification(
    as_caller: Any,
    dsql: Any,
    vp: Any,
    catalog: Any,
    publisher: Any,
) -> None:
    as_caller(CPQ_M2M)
    result = router.handler(
        _transactional_create_event(key="key-t", external_id="ext-t-1"), None
    )
    assert result["statusCode"] == 201
    order_id = _body(result)["id"]
    row = _order_row(dsql, order_id)
    assert row["order_classification"] == "transactional"
    assert row.get("parent_order_id") is None


def test_accepting_umbrella_order_stamps_umbrella_classification(
    as_caller: Any,
    dsql: Any,
    vp: Any,
    catalog: Any,
    publisher: Any,
    agreement_client: Any,
) -> None:
    as_caller(CPQ_M2M)
    agreement_client.agreements["agr-1"] = {
        "id": "agr-1",
        "status": "active",
        "agreementPeriod": {
            "startDateTime": "2026-01-01T00:00:00Z",
            "endDateTime": "2027-06-30T00:00:00Z",
        },
        "engagedParty": [{"id": "cust-1"}],
        "agreementItem": [
            {
                "id": "ai-1",
                "productSpecification": {"id": ACTIVE_VERSION_ID},
                "quantity": 5,
            }
        ],
    }
    event = make_api_event(
        method="POST",
        path=COLLECTION,
        headers={"Idempotency-Key": "key-u"},
        body={
            "@type": "ProductOrder",
            "externalId": [
                {
                    "@type": "ExternalIdentifier",
                    "owner": "cpq-simulator",
                    "externalIdentifierType": "ProductOrder",
                    "id": "ext-u-1",
                }
            ],
            "relatedParty": [
                {"role": "customer", "partyOrPartyRole": {"id": "cust-1"}}
            ],
            "requestedCompletionDate": "2027-03-01T00:00:00Z",
            "agreementReference": {
                "id": "agr-1",
                "href": "/tmf-api/agreementManagement/v5/agreement/agr-1",
                "@type": "AgreementRef",
            },
            "productOrderItem": [
                {
                    "id": "1",
                    "action": "add",
                    "product": {
                        "@type": "Product",
                        "productSpecification": {
                            "id": ACTIVE_VERSION_ID,
                            "version": "1",
                            "@type": "ProductSpecificationRef",
                        },
                        "productCharacteristic": [
                            {
                                "name": "bandwidthMbps",
                                "valueType": "integer",
                                "value": 100,
                            }
                        ],
                    },
                }
            ],
        },
    )
    result = router.handler(event, None)
    assert result["statusCode"] == 201
    body = _body(result)
    assert body["intakePath"] == "agreement"
    assert _order_row(dsql, body["id"])["order_classification"] == "umbrella"


# ==========================================================================
# Bounded OCC retry on the umbrella row (≤ 5 attempts)
# ==========================================================================


def test_occ_conflict_on_umbrella_row_retries_and_succeeds(
    as_caller: Any,
    vp: Any,
    publisher: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    as_caller(ORDER_OPERATIONS)
    monkeypatch.setenv("GALAXY_OCC_BASE_DELAY_MS", "0")
    monkeypatch.setenv("GALAXY_OCC_MAX_DELAY_MS", "0")
    umbrella = str(uuid.uuid4())
    child = str(uuid.uuid4())
    conn = _FlakyUmbrellaUpdateDSQL(umbrella_id=umbrella, fail_times=1)
    conn.seed(
        "product_order",
        [
            _order_seed_row(umbrella, state="inProgress", classification="umbrella"),
            _order_seed_row(
                child,
                state="inProgress",
                classification="child",
                parent_order_id=umbrella,
            ),
        ],
    )
    deps.set_provider(FakeDSQLProvider(conn))
    result = _report(child, {"signal": "workComplete"}, key="key-occ-1")
    assert result["statusCode"] == 200
    assert conn.umbrella_update_attempts == 2
    assert conn.umbrella_update_attempts <= 5
    assert _order_row(conn, child)["state"] == "completed"
    assert _order_row(conn, umbrella)["state"] == "completed"
    # The failed attempt rolled back; exactly one child + one parent event.
    assert len(publisher.published) == 2


def test_occ_conflict_exhaustion_stops_within_five_attempts(
    as_caller: Any,
    vp: Any,
    publisher: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    as_caller(ORDER_OPERATIONS)
    monkeypatch.setenv("GALAXY_OCC_BASE_DELAY_MS", "0")
    monkeypatch.setenv("GALAXY_OCC_MAX_DELAY_MS", "0")
    umbrella = str(uuid.uuid4())
    child = str(uuid.uuid4())
    conn = _FlakyUmbrellaUpdateDSQL(umbrella_id=umbrella, fail_times=99)
    conn.seed(
        "product_order",
        [
            _order_seed_row(umbrella, state="inProgress", classification="umbrella"),
            _order_seed_row(
                child,
                state="inProgress",
                classification="child",
                parent_order_id=umbrella,
            ),
        ],
    )
    deps.set_provider(FakeDSQLProvider(conn))
    result = _report(child, {"signal": "workComplete"}, key="key-occ-2")
    assert result["statusCode"] == 503
    assert conn.umbrella_update_attempts == 5
    assert _order_row(conn, child)["state"] == "inProgress"
    assert _order_row(conn, umbrella)["state"] == "inProgress"
    assert publisher.published == []

"""Unit tests for child-order classification and reference validation
(task 3.3; design › Workflows › child-order intake; threat-model S1/TM-01).

Covers the sync REST entry and the async SQS entry through the shared accept
handler with the in-memory DSQL fake, a fake project-management release-view
client and the delivered fake agreement/catalog/publisher doubles:

- classification: a revision is classified by the supplemented order; a
  parent/project reference makes a child; an agreement-path order is an
  umbrella; everything else is transactional;
- child reference validation: the three references, the parent's umbrella
  status/customer/roll-up state/agreement, the project's existence, customer
  and `active` state, and the incomplete-child case (a project reference
  without a parent reference);
- observability: the accepted child resource and its `ProductOrderCreateEvent`
  carry the references and classification; rejected commands create no order,
  publish nothing and consume no idempotency key on a 503;
- both entries: the async entry applies the same validation and classifies
  rejections the same way;
- authorization: 403 for an unassigned caller, 401 without a token.
"""

from __future__ import annotations

import json
import uuid
from typing import Any

import pytest
from conftest import ACTIVE_VERSION_ID
from galaxy_common.testing import make_api_event
from galaxy_common.tmf import TmfApiError, TmfErrorKind, tmf_error_response
from product_ordering_principals import CPQ_M2M, PM

from product_ordering import accept, consumer, project_client, router, validation

BASE = "/tmf-api/productOrderingManagement/v5"
COLLECTION = f"{BASE}/productOrder"

CUSTOMER_A = "cust-1"
CUSTOMER_B = "cust-2"
AGREEMENT_ID = "agr-1"
PROJECT_ID = "b1c2d3e4-0000-4000-8000-000000000001"
PROJECT_OTHER = "b1c2d3e4-0000-4000-8000-000000000002"


@pytest.fixture(autouse=True)
def _idempotency_table(moto_table: Any) -> Any:
    return moto_table


def _body(result: dict[str, Any]) -> Any:
    return json.loads(result["body"]) if result["body"] else None


class FakeProjectClient:
    """Records release-view reads; returns scripted views or raises."""

    def __init__(self) -> None:
        self.views: dict[str, dict[str, Any]] = {}
        self.raises: Exception | None = None
        self.calls: list[dict[str, Any]] = []

    def get_release_view(
        self, project_id: str, *, correlation_id: str = ""
    ) -> project_client.ProjectReleaseView:
        self.calls.append({"project_id": project_id, "correlation_id": correlation_id})
        if self.raises is not None:
            raise self.raises
        payload = self.views.get(project_id)
        if payload is None:
            raise TmfApiError(
                TmfErrorKind.VALIDATION,
                reason="InvalidReference",
                message=f"project reference '{project_id}' does not exist",
            )
        return project_client.ProjectReleaseView.model_validate(payload)


def _project_view(
    *,
    project_id: str = PROJECT_ID,
    customer: str = CUSTOMER_A,
    state: str = "active",
    sites: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    return {
        "customerProjectId": project_id,
        "customerExternalId": customer,
        "state": state,
        "sites": sites
        if sites is not None
        else [
            {
                "siteCode": "site-a",
                "releaseState": "released",
                "changePath": "inFlightChange",
            }
        ],
    }


@pytest.fixture
def pm_client(monkeypatch: pytest.MonkeyPatch) -> FakeProjectClient:
    """Inject the fake project-management client on the validation seam."""
    client = FakeProjectClient()
    client.views[PROJECT_ID] = _project_view()
    monkeypatch.setattr(
        validation, "get_project_management_client", lambda: client, raising=False
    )
    return client


def _agreement_payload(*, customer: str = CUSTOMER_A) -> dict[str, Any]:
    return {
        "id": AGREEMENT_ID,
        "status": "active",
        "agreementPeriod": {
            "startDateTime": "2026-01-01T00:00:00Z",
            "endDateTime": "2027-06-30T00:00:00Z",
        },
        "engagedParty": [{"id": customer}],
        "agreementItem": [
            {
                "id": "ai-1",
                "productSpecification": {"id": ACTIVE_VERSION_ID},
                "quantity": 5,
            }
        ],
    }


def _order_seed_row(
    order_id: str,
    *,
    state: str = "acknowledged",
    classification: str | None = None,
    parent_order_id: str | None = None,
    project_external_id: str | None = None,
    customer: str = CUSTOMER_A,
    agreement_id: str | None = AGREEMENT_ID,
    intake_path: str | None = "agreement",
    external_id: str | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "@type": "ProductOrder",
        "relatedParty": [{"role": "customer", "partyOrPartyRole": {"id": customer}}],
    }
    if agreement_id is not None:
        payload["agreementReference"] = {"id": agreement_id}
    return {
        "id": order_id,
        "external_id": external_id,
        "state": state,
        "category": None,
        "description": None,
        "priority": None,
        "requested_start_date": None,
        "requested_completion_date": None,
        "order_payload": payload,
        "agreement_reference_id": agreement_id,
        "agreement_reference_href": None,
        "intake_path": intake_path,
        "contracted_value_validation": None,
        "order_classification": classification,
        "parent_order_id": parent_order_id,
        "project_external_id": project_external_id,
        "created_at": "2026-12-06T18:00:00+00:00",
        "updated_at": "2026-12-06T18:00:00+00:00",
    }


def _seed_order(
    dsql: Any,
    *,
    state: str = "acknowledged",
    classification: str | None = "umbrella",
    customer: str = CUSTOMER_A,
    agreement_id: str | None = AGREEMENT_ID,
    intake_path: str | None = "agreement",
    parent_order_id: str | None = None,
    project_external_id: str | None = None,
    external_id: str | None = None,
    order_id: str | None = None,
) -> str:
    resolved_id = order_id or str(uuid.uuid4())
    dsql.seed(
        "product_order",
        [
            _order_seed_row(
                resolved_id,
                state=state,
                classification=classification,
                parent_order_id=parent_order_id,
                project_external_id=project_external_id,
                customer=customer,
                agreement_id=agreement_id,
                intake_path=intake_path,
                external_id=external_id,
            )
        ],
    )
    return resolved_id


def _child_body(
    parent_id: str,
    *,
    customer: str = CUSTOMER_A,
    project_id: str = PROJECT_ID,
    agreement_id: str = AGREEMENT_ID,
    external_id: str = "ext-child-1",
) -> dict[str, Any]:
    return {
        "@type": "ProductOrder",
        "externalId": [
            {
                "@type": "ExternalIdentifier",
                "owner": "cpq-simulator",
                "externalIdentifierType": "ProductOrder",
                "id": external_id,
            }
        ],
        "relatedParty": [{"role": "customer", "partyOrPartyRole": {"id": customer}}],
        "place": [{"code": "site-a"}],
        "agreementReference": {
            "id": agreement_id,
            "href": f"/tmf-api/agreementManagement/v5/agreement/{agreement_id}",
            "@type": "AgreementRef",
        },
        "parentOrderReference": {
            "id": parent_id,
            "href": f"{COLLECTION}/{parent_id}",
            "@type": "ProductOrderRef",
        },
        "projectReference": {
            "id": project_id,
            "href": (f"/tmf-api/projectManagement/v5/customerProject/{project_id}"),
            "@type": "CustomerProjectRef",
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
    }


def _create_event(
    body: dict[str, Any],
    *,
    key: str = "key-child-1",
    correlation: str | None = None,
) -> dict[str, Any]:
    headers: dict[str, str] = {"Idempotency-Key": key}
    if correlation is not None:
        headers["X-Correlation-Id"] = correlation
    return make_api_event(method="POST", path=COLLECTION, headers=headers, body=body)


def _post(
    body: dict[str, Any],
    *,
    key: str = "key-child-1",
    correlation: str | None = None,
) -> dict[str, Any]:
    return router.handler(_create_event(body, key=key, correlation=correlation), None)


def _external_id(body: dict[str, Any]) -> str:
    entries = body.get("externalId") or []
    return str(entries[0]["id"])


def _async_accept(body: dict[str, Any]) -> accept.AcceptResult:
    return accept.accept_async(
        body,
        external_id_attribute=_external_id(body),
        correlation_id="corr-async",
    )


def _async_rejection(body: dict[str, Any]) -> TmfApiError:
    with pytest.raises(TmfApiError) as excinfo:
        _async_accept(body)
    return excinfo.value


def _sqs_message(
    body: dict[str, Any],
    *,
    message_id: str = "m-child-1",
    external_id: str | None = None,
    correlation: str = "corr-sqs",
) -> dict[str, Any]:
    attributes: dict[str, Any] = {
        "externalId": {
            "stringValue": external_id or _external_id(body),
            "dataType": "String",
        },
        "X-Correlation-Id": {"stringValue": correlation, "dataType": "String"},
    }
    return {
        "messageId": message_id,
        "body": json.dumps(body),
        "messageAttributes": attributes,
        "attributes": {"approximateReceiveCount": "1"},
    }


def _order_rows(dsql: Any) -> list[dict[str, Any]]:
    return list(dsql.tables.get("product_order", []))


def _order_row(dsql: Any, order_id: str) -> dict[str, Any]:
    for row in _order_rows(dsql):
        if str(row["id"]) == order_id:
            return row
    raise AssertionError(f"order {order_id} not found")


def _outbox_rows(dsql: Any) -> list[dict[str, Any]]:
    return list(dsql.tables.get("product_ordering_outbox", []))


# ==========================================================================
# Happy paths — sync and async, references retrievable and on the event
# ==========================================================================


def test_valid_child_with_three_references_is_accepted(
    as_caller: Any,
    dsql: Any,
    vp: Any,
    catalog: Any,
    publisher: Any,
    agreement_client: Any,
    pm_client: FakeProjectClient,
) -> None:
    as_caller(CPQ_M2M)
    agreement_client.agreements[AGREEMENT_ID] = _agreement_payload()
    parent = _seed_order(dsql, state="acknowledged", classification="umbrella")
    body = _child_body(parent, external_id="ext-child-1")
    result = _post(body, key="key-child-1", correlation="corr-child-1")
    assert result["statusCode"] == 201
    resource = _body(result)
    child_id = resource["id"]
    assert resource["state"] == "acknowledged"
    assert resource["orderClassification"] == "child"
    assert resource["parentOrderReference"]["id"] == parent
    assert resource["projectReference"]["id"] == PROJECT_ID
    assert resource["agreementReference"]["id"] == AGREEMENT_ID
    assert resource["intakePath"] == "agreement"
    # Stored classification + roll-up key + project reference id.
    row = _order_row(dsql, child_id)
    assert row["order_classification"] == "child"
    assert row["parent_order_id"] == parent
    assert row["project_external_id"] == PROJECT_ID
    # Exactly one bounded project-management read with the request correlation.
    assert len(pm_client.calls) == 1
    assert pm_client.calls[0]["project_id"] == PROJECT_ID
    assert pm_client.calls[0]["correlation_id"] == "corr-child-1"
    # The create event carries the references and classification.
    assert len(publisher.published) == 1
    envelope = publisher.published[0]
    assert envelope["type"] == "galaxy.product-ordering.ProductOrderCreateEvent"
    assert envelope["subject"] == child_id
    event_order = envelope["data"]["event"]["productOrder"]
    assert event_order["orderClassification"] == "child"
    assert event_order["parentOrderReference"]["id"] == parent
    assert event_order["projectReference"]["id"] == PROJECT_ID
    assert event_order["agreementReference"]["id"] == AGREEMENT_ID
    # An acknowledged child does not move the umbrella.
    assert _order_row(dsql, parent)["state"] == "acknowledged"


def test_child_accepted_on_async_entry_carries_references(
    dsql: Any,
    catalog: Any,
    publisher: Any,
    agreement_client: Any,
    pm_client: FakeProjectClient,
) -> None:
    agreement_client.agreements[AGREEMENT_ID] = _agreement_payload()
    parent = _seed_order(dsql, state="acknowledged", classification="umbrella")
    body = _child_body(parent, external_id="ext-child-async-1")
    result = _async_accept(body)
    assert result.response.status == 201
    resource = result.response.body
    child_id = resource["id"]
    assert resource["orderClassification"] == "child"
    assert resource["parentOrderReference"]["id"] == parent
    assert resource["projectReference"]["id"] == PROJECT_ID
    row = _order_row(dsql, child_id)
    assert row["order_classification"] == "child"
    assert row["parent_order_id"] == parent
    assert len(pm_client.calls) == 1
    assert pm_client.calls[0]["correlation_id"] == "corr-async"
    assert len(publisher.published) == 1
    event_order = publisher.published[0]["data"]["event"]["productOrder"]
    assert event_order["orderClassification"] == "child"
    assert event_order["parentOrderReference"]["id"] == parent
    assert event_order["projectReference"]["id"] == PROJECT_ID


# ==========================================================================
# Missing / incomplete references
# ==========================================================================


@pytest.mark.parametrize(
    ("missing", "reference_field", "reason"),
    [
        ("projectReference", "projectReference", "missing the project"),
        ("agreementReference", "agreementReference", "missing the agreement"),
        (
            "parentOrderReference",
            "parentOrderReference",
            "incomplete child order",
        ),
    ],
)
def test_missing_child_reference_is_400_naming_it(
    as_caller: Any,
    dsql: Any,
    vp: Any,
    catalog: Any,
    publisher: Any,
    pm_client: FakeProjectClient,
    missing: str,
    reference_field: str,
    reason: str,
) -> None:
    as_caller(CPQ_M2M)
    parent = _seed_order(dsql, state="acknowledged", classification="umbrella")
    body = _child_body(parent, external_id="ext-child-1")
    del body[missing]
    result = _post(body)
    assert result["statusCode"] == 400
    error = _body(result)
    assert error["reason"] == "InvalidReference"
    assert reference_field in error["message"]
    assert reason in error["message"]
    # Nothing created (only the seeded parent), no event, no PM read.
    assert len(_order_rows(dsql)) == 1
    assert publisher.published == []
    assert pm_client.calls == []


def test_project_reference_without_parent_is_incomplete_child_not_umbrella(
    as_caller: Any,
    dsql: Any,
    vp: Any,
    catalog: Any,
    publisher: Any,
    pm_client: FakeProjectClient,
) -> None:
    as_caller(CPQ_M2M)
    body = _child_body(str(uuid.uuid4()), external_id="ext-incomplete-1")
    del body["parentOrderReference"]
    result = _post(body)
    assert result["statusCode"] == 400
    error = _body(result)
    assert error["reason"] == "InvalidReference"
    assert "parentOrderReference" in error["message"]
    assert "incomplete child" in error["message"]
    # Evaluated as an incomplete child, never accepted as an umbrella.
    assert _order_rows(dsql) == []
    assert publisher.published == []
    assert pm_client.calls == []


def test_unknown_parent_is_400_invalid_reference(
    as_caller: Any,
    dsql: Any,
    vp: Any,
    catalog: Any,
    publisher: Any,
    pm_client: FakeProjectClient,
) -> None:
    as_caller(CPQ_M2M)
    missing_parent = str(uuid.uuid4())
    body = _child_body(missing_parent, external_id="ext-unknown-parent")
    result = _post(body)
    assert result["statusCode"] == 400
    error = _body(result)
    assert error["reason"] == "InvalidReference"
    assert missing_parent in error["message"]
    assert "does not exist" in error["message"]
    assert _order_rows(dsql) == []
    assert publisher.published == []
    assert pm_client.calls == []


def test_a_child_order_cannot_be_a_parent(
    as_caller: Any,
    dsql: Any,
    vp: Any,
    catalog: Any,
    publisher: Any,
    pm_client: FakeProjectClient,
) -> None:
    as_caller(CPQ_M2M)
    child_parent = _seed_order(dsql, state="inProgress", classification="child")
    body = _child_body(child_parent, external_id="ext-child-of-child")
    result = _post(body)
    assert result["statusCode"] == 400
    error = _body(result)
    assert error["reason"] == "InvalidReference"
    assert child_parent in error["message"]
    assert "only an umbrella order may be a parent" in error["message"]
    assert len(_order_rows(dsql)) == 1
    assert publisher.published == []
    assert pm_client.calls == []


def test_a_revision_cannot_be_a_parent(
    as_caller: Any,
    dsql: Any,
    vp: Any,
    catalog: Any,
    publisher: Any,
    pm_client: FakeProjectClient,
) -> None:
    as_caller(CPQ_M2M)
    revision = _seed_order(dsql, state="inProgress", classification="umbrellaRevision")
    body = _child_body(revision, external_id="ext-child-of-revision")
    result = _post(body)
    assert result["statusCode"] == 400
    error = _body(result)
    assert error["reason"] == "InvalidReference"
    assert revision in error["message"]
    assert "revision" in error["message"]
    assert "only an umbrella order may be a parent" in error["message"]
    assert len(_order_rows(dsql)) == 1
    assert publisher.published == []
    assert pm_client.calls == []


def test_agreement_mismatch_is_400_invalid_reference(
    as_caller: Any,
    dsql: Any,
    vp: Any,
    catalog: Any,
    publisher: Any,
    agreement_client: Any,
    pm_client: FakeProjectClient,
) -> None:
    as_caller(CPQ_M2M)
    parent = _seed_order(dsql, state="acknowledged", classification="umbrella")
    body = _child_body(
        parent,
        agreement_id="agr-2",
        external_id="ext-agreement-mismatch",
    )
    result = _post(body)
    assert result["statusCode"] == 400
    error = _body(result)
    assert error["reason"] == "InvalidReference"
    assert "agr-2" in error["message"]
    assert "agr-1" in error["message"]
    assert "agreement" in error["message"]
    assert len(_order_rows(dsql)) == 1
    assert publisher.published == []
    # Rejected locally before any agreement read or PM read.
    assert agreement_client.calls == []
    assert pm_client.calls == []


# ==========================================================================
# Project reference validation (the one bounded PM read)
# ==========================================================================


def test_project_of_another_customer_is_400(
    as_caller: Any,
    dsql: Any,
    vp: Any,
    catalog: Any,
    publisher: Any,
    pm_client: FakeProjectClient,
) -> None:
    as_caller(CPQ_M2M)
    parent = _seed_order(dsql, state="acknowledged", classification="umbrella")
    pm_client.views[PROJECT_ID] = _project_view(customer=CUSTOMER_B)
    body = _child_body(parent, external_id="ext-project-other-customer")
    result = _post(body)
    assert result["statusCode"] == 400
    error = _body(result)
    assert error["reason"] == "InvalidReference"
    assert PROJECT_ID in error["message"]
    assert CUSTOMER_B in error["message"]
    assert "project" in error["message"]
    assert len(_order_rows(dsql)) == 1
    assert publisher.published == []
    assert len(pm_client.calls) == 1


def test_closed_project_is_400(
    as_caller: Any,
    dsql: Any,
    vp: Any,
    catalog: Any,
    publisher: Any,
    pm_client: FakeProjectClient,
) -> None:
    as_caller(CPQ_M2M)
    parent = _seed_order(dsql, state="acknowledged", classification="umbrella")
    pm_client.views[PROJECT_ID] = _project_view(state="closed")
    body = _child_body(parent, external_id="ext-project-closed")
    result = _post(body)
    assert result["statusCode"] == 400
    error = _body(result)
    assert error["reason"] == "InvalidReference"
    assert PROJECT_ID in error["message"]
    assert "closed" in error["message"]
    assert len(_order_rows(dsql)) == 1
    assert publisher.published == []
    assert len(pm_client.calls) == 1


def test_unknown_project_is_400_invalid_reference(
    as_caller: Any,
    dsql: Any,
    vp: Any,
    catalog: Any,
    publisher: Any,
    pm_client: FakeProjectClient,
) -> None:
    as_caller(CPQ_M2M)
    parent = _seed_order(dsql, state="acknowledged", classification="umbrella")
    body = _child_body(
        parent, project_id=PROJECT_OTHER, external_id="ext-project-unknown"
    )
    result = _post(body)
    assert result["statusCode"] == 400
    error = _body(result)
    assert error["reason"] == "InvalidReference"
    assert PROJECT_OTHER in error["message"]
    assert len(_order_rows(dsql)) == 1
    assert publisher.published == []
    assert len(pm_client.calls) == 1


# ==========================================================================
# Final-roll-up umbrella (409 ParentRollupFinal) — sync and async
# ==========================================================================


@pytest.mark.parametrize("umbrella_state", ["completed", "failed", "partial"])
def test_child_naming_final_rollup_umbrella_is_409_parent_rollup_final_sync(
    as_caller: Any,
    dsql: Any,
    vp: Any,
    catalog: Any,
    publisher: Any,
    pm_client: FakeProjectClient,
    umbrella_state: str,
) -> None:
    as_caller(CPQ_M2M)
    parent = _seed_order(dsql, state=umbrella_state, classification="umbrella")
    body = _child_body(parent, external_id="ext-final-sync")
    result = _post(body, key="key-final-sync")
    assert result["statusCode"] == 409
    error = _body(result)
    assert error["reason"] == "ParentRollupFinal"
    assert parent in error["message"]
    assert umbrella_state in error["message"]
    # Local read: no PM call, no order, no event, parent unchanged.
    assert len(_order_rows(dsql)) == 1
    assert _order_row(dsql, parent)["state"] == umbrella_state
    assert publisher.published == []
    assert _outbox_rows(dsql) == []
    assert pm_client.calls == []


@pytest.mark.parametrize("umbrella_state", ["completed", "failed", "partial"])
def test_child_naming_final_rollup_umbrella_is_409_parent_rollup_final_async(
    dsql: Any,
    catalog: Any,
    publisher: Any,
    pm_client: FakeProjectClient,
    umbrella_state: str,
) -> None:
    parent = _seed_order(dsql, state=umbrella_state, classification="umbrella")
    body = _child_body(parent, external_id="ext-final-async")
    error = _async_rejection(body)
    assert error.kind is TmfErrorKind.STATE_CONFLICT
    assert error.reason == "ParentRollupFinal"
    assert parent in (error.message or "")
    assert umbrella_state in (error.message or "")
    status, error_body = tmf_error_response(error)
    assert status == 409
    assert error_body["reason"] == "ParentRollupFinal"
    assert len(_order_rows(dsql)) == 1
    assert _order_row(dsql, parent)["state"] == umbrella_state
    assert publisher.published == []
    assert _outbox_rows(dsql) == []
    assert pm_client.calls == []


# ==========================================================================
# Cross-customer parent (TM-01) — both entries + same-customer companion
# ==========================================================================


def test_cross_customer_parent_rejected_both_entries_and_same_customer_accepted(
    as_caller: Any,
    dsql: Any,
    vp: Any,
    catalog: Any,
    publisher: Any,
    agreement_client: Any,
    pm_client: FakeProjectClient,
) -> None:
    as_caller(CPQ_M2M)
    agreement_client.agreements[AGREEMENT_ID] = _agreement_payload()
    parent = _seed_order(
        dsql, state="acknowledged", classification="umbrella", customer=CUSTOMER_A
    )
    pm_client.views[PROJECT_OTHER] = _project_view(
        project_id=PROJECT_OTHER, customer=CUSTOMER_B
    )
    pm_client.views[PROJECT_ID] = _project_view(
        project_id=PROJECT_ID, customer=CUSTOMER_A
    )
    # Customer B's child carrying customer A's umbrella, the parent's
    # agreement, and B's own active project.
    body_b = _child_body(
        parent,
        customer=CUSTOMER_B,
        project_id=PROJECT_OTHER,
        agreement_id=AGREEMENT_ID,
        external_id="ext-cross-b",
    )
    # Sync entry: 400 InvalidReference naming the parent; nothing stored;
    # no roll-up event for A.
    first = _post(body_b, key="key-cross-b")
    assert first["statusCode"] == 400
    error = _body(first)
    assert error["reason"] == "InvalidReference"
    assert parent in error["message"]
    assert CUSTOMER_A in error["message"]
    assert CUSTOMER_B in error["message"]
    assert len(_order_rows(dsql)) == 1
    assert _order_row(dsql, parent)["state"] == "acknowledged"
    assert publisher.published == []
    assert _outbox_rows(dsql) == []
    assert pm_client.calls == []
    # Same-key resubmission returns the original rejection.
    second = _post(body_b, key="key-cross-b")
    assert second["statusCode"] == 400
    assert _body(second) == error
    assert len(_order_rows(dsql)) == 1
    assert publisher.published == []
    # Async entry applies the same rejection and is deterministic on re-send.
    async_error_1 = _async_rejection(body_b)
    async_error_2 = _async_rejection(body_b)
    assert async_error_1.kind is TmfErrorKind.VALIDATION
    assert async_error_1.reason == "InvalidReference"
    assert parent in (async_error_1.message or "")
    assert (tmf_error_response(async_error_1)) == (tmf_error_response(async_error_2))
    assert len(_order_rows(dsql)) == 1
    assert publisher.published == []
    assert _outbox_rows(dsql) == []
    assert pm_client.calls == []
    # Same-customer companion: the child for customer A with A's project and
    # the same parent umbrella is accepted.
    body_a = _child_body(
        parent,
        customer=CUSTOMER_A,
        project_id=PROJECT_ID,
        agreement_id=AGREEMENT_ID,
        external_id="ext-cross-a",
    )
    accepted = _post(body_a, key="key-cross-a")
    assert accepted["statusCode"] == 201
    resource = _body(accepted)
    child_id = resource["id"]
    assert resource["orderClassification"] == "child"
    row = _order_row(dsql, child_id)
    assert row["order_classification"] == "child"
    assert row["parent_order_id"] == parent
    assert row["project_external_id"] == PROJECT_ID
    # No roll-up event for A: only the child's create event.
    assert len(publisher.published) == 1
    assert publisher.published[0]["subject"] == child_id
    assert _order_row(dsql, parent)["state"] == "acknowledged"
    assert len(pm_client.calls) == 1
    assert pm_client.calls[0]["project_id"] == PROJECT_ID


# ==========================================================================
# Reference lookup outage (503) and same-key retry
# ==========================================================================


def test_reference_lookup_outage_returns_503_and_same_key_retry_creates_one_order(
    as_caller: Any,
    dsql: Any,
    vp: Any,
    catalog: Any,
    publisher: Any,
    agreement_client: Any,
    pm_client: FakeProjectClient,
) -> None:
    as_caller(CPQ_M2M)
    agreement_client.agreements[AGREEMENT_ID] = _agreement_payload()
    parent = _seed_order(dsql, state="acknowledged", classification="umbrella")
    body = _child_body(parent, external_id="ext-outage-1")
    pm_client.raises = TmfApiError(
        TmfErrorKind.DOWNSTREAM_UNAVAILABLE,
        reason="ProjectManagementUnavailable",
        message="Project-management is unavailable; retry with the same key",
    )
    first = _post(body, key="key-outage")
    assert first["statusCode"] == 503
    assert _body(first)["reason"] == "ProjectManagementUnavailable"
    assert len(_order_rows(dsql)) == 1
    assert publisher.published == []
    assert _outbox_rows(dsql) == []
    # The PM service recovers; the same key retries and creates one order.
    pm_client.raises = None
    second = _post(body, key="key-outage")
    assert second["statusCode"] == 201
    resource = _body(second)
    assert len(_order_rows(dsql)) == 2
    assert resource["orderClassification"] == "child"
    assert resource["parentOrderReference"]["id"] == parent
    assert len(publisher.published) == 1
    assert publisher.published[0]["subject"] == resource["id"]
    assert len(pm_client.calls) == 2


def test_async_reference_lookup_outage_is_transient(
    dsql: Any,
    catalog: Any,
    publisher: Any,
    agreement_client: Any,
    pm_client: FakeProjectClient,
    caplog: Any,
) -> None:
    agreement_client.agreements[AGREEMENT_ID] = _agreement_payload()
    parent = _seed_order(dsql, state="acknowledged", classification="umbrella")
    body = _child_body(parent, external_id="ext-outage-async")
    pm_client.raises = TmfApiError(
        TmfErrorKind.DOWNSTREAM_UNAVAILABLE,
        reason="ProjectManagementUnavailable",
        message="Project-management is unavailable",
    )
    record = _sqs_message(body, message_id="m-outage", external_id="ext-outage-async")
    result = consumer.handler({"Records": [record]}, None)
    assert result == {"batchItemFailures": [{"itemIdentifier": "m-outage"}]}
    assert len(_order_rows(dsql)) == 1
    assert publisher.published == []
    assert _outbox_rows(dsql) == []


# ==========================================================================
# Duplicate child submission, authorization and async missing-reference leg
# ==========================================================================


def test_duplicate_child_submission_is_idempotent(
    as_caller: Any,
    dsql: Any,
    vp: Any,
    catalog: Any,
    publisher: Any,
    agreement_client: Any,
    pm_client: FakeProjectClient,
) -> None:
    as_caller(CPQ_M2M)
    agreement_client.agreements[AGREEMENT_ID] = _agreement_payload()
    parent = _seed_order(dsql, state="acknowledged", classification="umbrella")
    body = _child_body(parent, external_id="ext-child-dup")
    first = _post(body, key="key-child-dup")
    assert first["statusCode"] == 201
    original = _body(first)
    second = _post(body, key="key-child-dup")
    assert second["statusCode"] == 201
    assert _body(second) == original
    # One child order only (plus the seeded parent), one create event, one PM
    # read (the replay never re-enters the accept core).
    assert len(_order_rows(dsql)) == 2
    assert len(publisher.published) == 1
    assert len(pm_client.calls) == 1


def test_async_entry_rejects_missing_project_reference_and_acks(
    dsql: Any,
    catalog: Any,
    publisher: Any,
    pm_client: FakeProjectClient,
    caplog: Any,
) -> None:
    parent = _seed_order(dsql, state="acknowledged", classification="umbrella")
    body = _child_body(parent, external_id="ext-async-missing")
    del body["projectReference"]
    # The shared accept core raises the TMF-shaped InvalidReference naming the
    # missing reference.
    error = _async_rejection(body)
    assert error.kind is TmfErrorKind.VALIDATION
    assert error.reason == "InvalidReference"
    assert "projectReference" in (error.message or "")
    # Over SQS the rejection is permanent: logged + acked, no order created;
    # a re-sent identical submission rejects the same way.
    record = _sqs_message(body, message_id="m-missing", external_id="ext-async-missing")
    first = consumer.handler({"Records": [record]}, None)
    second = consumer.handler({"Records": [record]}, None)
    assert first == {"batchItemFailures": []}
    assert second == {"batchItemFailures": []}
    assert len(_order_rows(dsql)) == 1
    assert publisher.published == []
    assert pm_client.calls == []
    outcomes = [getattr(record_log, "outcome", None) for record_log in caplog.records]
    assert outcomes.count("rejected-permanent") == 2


def test_child_submission_without_authorization_is_403(
    as_caller: Any,
    dsql: Any,
    vp: Any,
    catalog: Any,
    publisher: Any,
    pm_client: FakeProjectClient,
) -> None:
    as_caller(PM)
    vp.decision = "IMPLICIT_DENY"
    parent = _seed_order(dsql, state="acknowledged", classification="umbrella")
    body = _child_body(parent, external_id="ext-unauthorized")
    result = _post(body)
    assert result["statusCode"] == 403
    assert len(_order_rows(dsql)) == 1
    assert publisher.published == []
    assert pm_client.calls == []


def test_child_submission_without_token_is_401(
    dsql: Any, publisher: Any, pm_client: FakeProjectClient
) -> None:
    parent = _seed_order(dsql, state="acknowledged", classification="umbrella")
    body = _child_body(parent, external_id="ext-no-token")
    result = router.handler(_create_event(body), None)
    assert result["statusCode"] == 401
    error = _body(result)
    assert error["code"] and error["reason"]
    assert len(_order_rows(dsql)) == 1
    assert publisher.published == []
    assert pm_client.calls == []


# ==========================================================================
# Classification — revisions keep the classification of the supplemented order
# ==========================================================================


def _minimal_revision_body(original_id: str, external_id: str) -> dict[str, Any]:
    return {
        "@type": "ProductOrder",
        "externalId": [
            {
                "@type": "ExternalIdentifier",
                "owner": "cpq-simulator",
                "externalIdentifierType": "ProductOrder",
                "id": external_id,
            }
        ],
        "orderRelationship": [{"id": original_id, "relationshipType": "supplements"}],
        "relatedParty": [{"role": "customer", "partyOrPartyRole": {"id": CUSTOMER_A}}],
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
    }


@pytest.mark.parametrize(
    ("original_classification", "expected_classification"),
    [
        ("umbrella", "umbrellaRevision"),
        ("child", "childRevision"),
        ("transactional", "transactionalRevision"),
    ],
)
def test_revision_is_classified_by_the_supplemented_order(
    as_caller: Any,
    dsql: Any,
    vp: Any,
    catalog: Any,
    publisher: Any,
    agreement_client: Any,
    original_classification: str,
    expected_classification: str,
) -> None:
    as_caller(CPQ_M2M)
    # A child-order revision inherits the original child's agreement and is
    # agreement-path, so the delivered agreement read/verification runs (F-03).
    agreement_client.agreements[AGREEMENT_ID] = _agreement_payload()
    original = _seed_order(
        dsql,
        state="inProgress",
        classification=original_classification,
        external_id="ext-original-class",
    )
    body = _minimal_revision_body(original, "ext-revision-class")
    result = _post(body, key="key-revision-class")
    assert result["statusCode"] == 201
    resource = _body(result)
    revision_id = resource["id"]
    assert resource["orderClassification"] == expected_classification
    row = _order_row(dsql, revision_id)
    assert row["order_classification"] == expected_classification
    assert len(publisher.published) == 1
    event_order = publisher.published[0]["data"]["event"]["productOrder"]
    assert event_order["orderClassification"] == expected_classification

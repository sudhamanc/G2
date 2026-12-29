"""Unit tests for the released-site gate of child-order intake (task 3.4;
product-ordering › Child orders target released sites of their project;
design › Workflows › child-order intake step 4; ADR-0045).

The gate runs in the shared accept core after the child reference validation
and reuses the single bounded project-management release-view read (no second
call):

- a child order for a released site of its project is accepted 201, linked to
  its project and place, and creates no new site;
- a child order for an unreleased site is rejected 409 ``SiteNotReleased``
  naming the site and its release state ``unreleased``;
- a place that is not a site of the referenced project is rejected 400
  ``InvalidReference`` naming the site;
- a child order carrying no place is rejected 400 naming the missing site;
- every place is checked (not only the first), and a place without a site
  code cannot match a site;
- the async SQS entry applies the same gate (permanent rejection, no order,
  no event) and the PM outage path keeps the fail-closed 503 with a same-key
  retry creating exactly one order.
"""

from __future__ import annotations

import json
import uuid
from typing import Any

import pytest
from conftest import ACTIVE_VERSION_ID
from galaxy_common.testing import make_api_event
from galaxy_common.tmf import TmfApiError, TmfErrorKind, tmf_error_response
from product_ordering_principals import CPQ_M2M

from product_ordering import accept, consumer, project_client, router, validation

BASE = "/tmf-api/productOrderingManagement/v5"
COLLECTION = f"{BASE}/productOrder"

CUSTOMER_A = "cust-1"
AGREEMENT_ID = "agr-1"
PROJECT_ID = "b1c2d3e4-0000-4000-8000-000000000001"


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


def _site(
    code: str, *, release_state: str = "released", change_path: str | None = None
) -> dict[str, Any]:
    return {
        "siteCode": code,
        "releaseState": release_state,
        "changePath": change_path
        or ("inFlightChange" if release_state == "released" else "inPlace"),
    }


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
        "sites": sites if sites is not None else [_site("site-a")],
    }


def _place(code: str, *, name: str = "Site") -> dict[str, Any]:
    return {"@type": "GeographicSite", "name": name, "code": code}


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
    places: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    body: dict[str, Any] = {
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
        "place": places if places is not None else [_place("site-a", name="Site A")],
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
            "href": f"/tmf-api/projectManagement/v5/customerProject/{project_id}",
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
    return body


def _external_id(body: dict[str, Any]) -> str:
    entries = body.get("externalId") or []
    return str(entries[0]["id"])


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
    message_id: str = "m-site-gate",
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
# Happy path — a released site of the referenced project
# ==========================================================================


def test_child_for_released_site_is_accepted_and_linked_with_no_new_site(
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
    body = _child_body(parent, external_id="ext-site-ok")
    result = _post(body, key="key-site-ok", correlation="corr-site-ok")
    assert result["statusCode"] == 201
    resource = _body(result)
    child_id = resource["id"]
    assert resource["state"] == "acknowledged"
    assert resource["orderClassification"] == "child"
    assert resource["projectReference"]["id"] == PROJECT_ID
    assert [entry["code"] for entry in resource["place"]] == ["site-a"]
    row = _order_row(dsql, child_id)
    assert row["order_classification"] == "child"
    assert row["parent_order_id"] == parent
    assert row["project_external_id"] == PROJECT_ID
    # One bounded release-view read (reused by the gate); the child joins the
    # existing released site — no site is created or written by the gate.
    assert len(pm_client.calls) == 1
    assert pm_client.calls[0]["project_id"] == PROJECT_ID
    assert pm_client.calls[0]["correlation_id"] == "corr-site-ok"
    assert len(_order_rows(dsql)) == 2
    assert len(publisher.published) == 1
    assert publisher.published[0]["subject"] == child_id


# ==========================================================================
# Unreleased site — 409 SiteNotReleased naming the site and its state
# ==========================================================================


def test_child_for_unreleased_site_is_409_site_not_released(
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
    pm_client.views[PROJECT_ID] = _project_view(
        sites=[_site("site-a", release_state="unreleased")]
    )
    body = _child_body(parent, external_id="ext-site-unreleased")
    result = _post(body, key="key-site-unreleased")
    assert result["statusCode"] == 409
    error = _body(result)
    assert error["code"] == "409"
    assert error["reason"] == "SiteNotReleased"
    assert "site-a" in error["message"]
    assert "unreleased" in error["message"]
    assert PROJECT_ID in error["message"]
    assert len(_order_rows(dsql)) == 1
    assert publisher.published == []
    assert _outbox_rows(dsql) == []
    assert len(pm_client.calls) == 1


def test_a_later_unreleased_place_is_409_naming_only_that_site(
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
    pm_client.views[PROJECT_ID] = _project_view(
        sites=[_site("site-a"), _site("site-b", release_state="unreleased")]
    )
    body = _child_body(
        parent,
        external_id="ext-second-unreleased",
        places=[_place("site-a"), _place("site-b", name="Site B")],
    )
    result = _post(body, key="key-second-unreleased")
    assert result["statusCode"] == 409
    error = _body(result)
    assert error["reason"] == "SiteNotReleased"
    assert "site-b" in error["message"]
    assert "unreleased" in error["message"]
    assert "site-a" not in error["message"]
    assert len(_order_rows(dsql)) == 1
    assert publisher.published == []
    assert _outbox_rows(dsql) == []
    assert len(pm_client.calls) == 1


# ==========================================================================
# Place that is not a site of the project — 400 naming the site
# ==========================================================================


def test_place_not_a_site_of_the_project_is_400_naming_the_site(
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
    body = _child_body(
        parent,
        external_id="ext-place-other",
        places=[_place("site-x", name="Site X")],
    )
    result = _post(body, key="key-place-other")
    assert result["statusCode"] == 400
    error = _body(result)
    assert error["reason"] == "InvalidReference"
    assert "site-x" in error["message"]
    assert PROJECT_ID in error["message"]
    assert "not a site" in error["message"]
    assert len(_order_rows(dsql)) == 1
    assert publisher.published == []
    assert _outbox_rows(dsql) == []
    assert len(pm_client.calls) == 1


def test_a_later_place_that_is_not_a_site_of_the_project_is_400(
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
    body = _child_body(
        parent,
        external_id="ext-second-other",
        places=[_place("site-a"), _place("site-x", name="Site X")],
    )
    result = _post(body, key="key-second-other")
    assert result["statusCode"] == 400
    error = _body(result)
    assert error["reason"] == "InvalidReference"
    assert "site-x" in error["message"]
    assert "not a site" in error["message"]
    assert len(_order_rows(dsql)) == 1
    assert publisher.published == []
    assert _outbox_rows(dsql) == []
    assert len(pm_client.calls) == 1


def test_place_without_a_site_code_is_400_naming_the_place(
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
    body = _child_body(
        parent,
        external_id="ext-place-no-code",
        places=[{"@type": "GeographicSite", "name": "Site X"}],
    )
    result = _post(body, key="key-place-no-code")
    assert result["statusCode"] == 400
    error = _body(result)
    assert error["reason"] == "InvalidReference"
    assert "Site X" in error["message"]
    assert "code" in error["message"]
    assert len(_order_rows(dsql)) == 1
    assert publisher.published == []
    assert _outbox_rows(dsql) == []
    assert len(pm_client.calls) == 1


# ==========================================================================
# Child order with no place — 400 naming the missing site
# ==========================================================================


@pytest.mark.parametrize("no_place", ["absent", "empty"])
def test_child_without_place_is_400_naming_the_missing_site(
    as_caller: Any,
    dsql: Any,
    vp: Any,
    catalog: Any,
    publisher: Any,
    agreement_client: Any,
    pm_client: FakeProjectClient,
    no_place: str,
) -> None:
    as_caller(CPQ_M2M)
    agreement_client.agreements[AGREEMENT_ID] = _agreement_payload()
    parent = _seed_order(dsql, state="acknowledged", classification="umbrella")
    body = _child_body(parent, external_id=f"ext-no-place-{no_place}")
    if no_place == "absent":
        del body["place"]
    else:
        body["place"] = []
    result = _post(body, key=f"key-no-place-{no_place}")
    assert result["statusCode"] == 400
    error = _body(result)
    assert error["reason"] == "InvalidReference"
    assert "place" in error["message"]
    assert "site" in error["message"].lower()
    assert len(_order_rows(dsql)) == 1
    assert publisher.published == []
    assert _outbox_rows(dsql) == []
    assert len(pm_client.calls) == 1


# ==========================================================================
# Rejected submission creates no order and publishes nothing
# ==========================================================================


def test_rejected_site_gate_submission_creates_no_order_and_publishes_nothing(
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
    pm_client.views[PROJECT_ID] = _project_view(
        sites=[_site("site-a", release_state="unreleased")]
    )
    rejected_unreleased = _post(
        _child_body(parent, external_id="ext-reject-1"),
        key="key-reject-1",
    )
    rejected_non_project = _post(
        _child_body(
            parent,
            external_id="ext-reject-2",
            places=[_place("site-x", name="Site X")],
        ),
        key="key-reject-2",
    )
    rejected_no_place = _post(
        _child_body(parent, external_id="ext-reject-3", places=[]),
        key="key-reject-3",
    )
    assert rejected_unreleased["statusCode"] == 409
    assert rejected_non_project["statusCode"] == 400
    assert rejected_no_place["statusCode"] == 400
    assert len(_order_rows(dsql)) == 1
    assert _order_row(dsql, parent)["state"] == "acknowledged"
    assert publisher.published == []
    assert _outbox_rows(dsql) == []


# ==========================================================================
# Async entry — the same site gate
# ==========================================================================


def test_async_entry_applies_the_site_gate(
    dsql: Any,
    catalog: Any,
    publisher: Any,
    agreement_client: Any,
    pm_client: FakeProjectClient,
    caplog: Any,
) -> None:
    agreement_client.agreements[AGREEMENT_ID] = _agreement_payload()
    parent = _seed_order(dsql, state="acknowledged", classification="umbrella")
    pm_client.views[PROJECT_ID] = _project_view(
        sites=[_site("site-a", release_state="unreleased")]
    )
    body = _child_body(parent, external_id="ext-async-site")
    error = _async_rejection(body)
    assert error.kind is TmfErrorKind.STATE_CONFLICT
    assert error.reason == "SiteNotReleased"
    assert "site-a" in (error.message or "")
    assert "unreleased" in (error.message or "")
    status, error_body = tmf_error_response(error)
    assert status == 409
    assert error_body["reason"] == "SiteNotReleased"
    assert len(_order_rows(dsql)) == 1
    assert publisher.published == []
    assert _outbox_rows(dsql) == []
    assert len(pm_client.calls) == 1
    # Over SQS the rejection is permanent: logged + acked, no order created,
    # and a re-sent identical submission rejects the same way.
    record = _sqs_message(body, message_id="m-site-gate", external_id="ext-async-site")
    first = consumer.handler({"Records": [record]}, None)
    second = consumer.handler({"Records": [record]}, None)
    assert first == {"batchItemFailures": []}
    assert second == {"batchItemFailures": []}
    assert len(_order_rows(dsql)) == 1
    assert publisher.published == []
    assert _outbox_rows(dsql) == []
    outcomes = [getattr(record_log, "outcome", None) for record_log in caplog.records]
    assert outcomes.count("rejected-permanent") == 2


def test_async_entry_rejects_a_non_project_place_400(
    dsql: Any,
    catalog: Any,
    publisher: Any,
    agreement_client: Any,
    pm_client: FakeProjectClient,
) -> None:
    agreement_client.agreements[AGREEMENT_ID] = _agreement_payload()
    parent = _seed_order(dsql, state="acknowledged", classification="umbrella")
    body = _child_body(
        parent,
        external_id="ext-async-other",
        places=[_place("site-x", name="Site X")],
    )
    error = _async_rejection(body)
    assert error.kind is TmfErrorKind.VALIDATION
    assert error.reason == "InvalidReference"
    assert "site-x" in (error.message or "")
    status, error_body = tmf_error_response(error)
    assert status == 400
    assert error_body["reason"] == "InvalidReference"
    assert len(_order_rows(dsql)) == 1
    assert publisher.published == []
    assert _outbox_rows(dsql) == []
    assert len(pm_client.calls) == 1


# ==========================================================================
# PM unavailability keeps the fail-closed 503 semantics
# ==========================================================================


def test_pm_unavailability_keeps_503_and_same_key_retry_creates_one_order(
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
    body = _child_body(parent, external_id="ext-site-outage")
    pm_client.raises = TmfApiError(
        TmfErrorKind.DOWNSTREAM_UNAVAILABLE,
        reason="ProjectManagementUnavailable",
        message="Project-management is unavailable; retry with the same key",
    )
    first = _post(body, key="key-site-outage")
    assert first["statusCode"] == 503
    assert _body(first)["reason"] == "ProjectManagementUnavailable"
    assert len(_order_rows(dsql)) == 1
    assert publisher.published == []
    assert _outbox_rows(dsql) == []
    pm_client.raises = None
    second = _post(body, key="key-site-outage")
    assert second["statusCode"] == 201
    resource = _body(second)
    assert resource["orderClassification"] == "child"
    assert len(_order_rows(dsql)) == 2
    assert len(publisher.published) == 1
    assert publisher.published[0]["subject"] == resource["id"]
    assert len(pm_client.calls) == 2

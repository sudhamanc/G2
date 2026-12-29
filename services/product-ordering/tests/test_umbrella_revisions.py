"""Unit tests for revision classification and the umbrella-revision path check
(task 3.5; product-ordering › Revisions keep the classification of the order
they supplement / Revisions follow the site release lifecycle path; design ›
Workflows › umbrella-revision path check; threat-model E3).

The revision layer builds on the task 3.3 classification
(``routing.classify_order``) and the task 3.4 validation chain:

- a revision (a ``supplements`` relationship) is classified by the order it
  supplements and is never a new umbrella;
- a child-order revision inherits the original child's parent-order, agreement
  and project references (a different parent, agreement or project → 400
  naming the reference) and makes no project-management call;
- only umbrella-order revisions read site release state — the order-level item
  digest plus the ``place[].code`` set identify the changed-scope sites; a
  changed-scope site that is ``unreleased`` (or a brand-new place not yet a
  project site) is accepted in place, a ``released`` site requires the
  ``inFlightChange`` path (409 ``SiteChangePathRequired``) and a live site the
  ``changeOrder`` path; the first offending site (sorted by site code) is
  named;
- child and transactional revisions keep the delivered revision rules and make
  no project-management call; a date-only umbrella revision is unaffected and
  reads no release state.
"""

from __future__ import annotations

import copy
import json
import uuid
from typing import Any

import pytest
from conftest import ACTIVE_VERSION_ID
from galaxy_common.testing import make_api_event
from galaxy_common.tmf import TmfApiError, TmfErrorKind, tmf_error_response
from product_ordering_principals import CPQ_M2M, PM

from product_ordering import (
    accept,
    comparison,
    consumer,
    project_client,
    router,
    seed,
    validation,
)

BASE = "/tmf-api/productOrderingManagement/v5"
COLLECTION = f"{BASE}/productOrder"
CUSTOMER_A = "cust-1"
AGREEMENT_ID = "agr-1"
PROJECT_ID = "b1c2d3e4-0000-4000-8000-000000000001"
PROJECT_OTHER = "b1c2d3e4-0000-4000-8000-000000000002"


@pytest.fixture(autouse=True)
def _idempotency_table(moto_table: Any) -> Any:
    return moto_table


def _body(result: dict[str, Any]) -> Any:
    return json.loads(result["body"]) if result["body"] else None


class FakeProjectClient:
    """Records release-view reads; returns scripted views or raises.

    Two reads (design › Integration): the project-scoped ``get_release_view``
    (child-order intake, keyed by the referenced project id) and the
    order-scoped ``get_release_view_for_order`` (umbrella-revision intake,
    keyed by the supplemented umbrella order id — the authoritative
    order-feed link; an unseeded order is an order-scoped 404 mapped to the
    retryable ``503 ProjectManagementUnavailable``).
    """

    def __init__(self) -> None:
        self.views: dict[str, dict[str, Any]] = {}
        self.order_views: dict[str, dict[str, Any]] = {}
        self.raises: Exception | None = None
        self.calls: list[dict[str, Any]] = []

    def get_release_view(
        self, project_id: str, *, correlation_id: str = ""
    ) -> project_client.ProjectReleaseView:
        self.calls.append(
            {
                "kind": "project",
                "project_id": project_id,
                "correlation_id": correlation_id,
            }
        )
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

    def get_release_view_for_order(
        self, order_id: str, *, correlation_id: str = ""
    ) -> project_client.ProjectReleaseView:
        self.calls.append(
            {"kind": "order", "order_id": order_id, "correlation_id": correlation_id}
        )
        if self.raises is not None:
            raise self.raises
        payload = self.order_views.get(order_id)
        if payload is None:
            # An order-scoped 404: the umbrella order is not yet linked to a
            # project (an order-feed projection lag) → retryable 503.
            raise TmfApiError(
                TmfErrorKind.DOWNSTREAM_UNAVAILABLE,
                reason="ProjectManagementUnavailable",
                message=(
                    f"product order '{order_id}' is not linked to a project yet; "
                    "retry with the same idempotency key"
                ),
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
        "sites": sites
        if sites is not None
        else [_site("site-a", release_state="unreleased")],
    }


def _place(code: str, *, name: str | None = None) -> dict[str, Any]:
    return {"@type": "GeographicSite", "name": name or f"Site {code}", "code": code}


def _item(
    *,
    item_id: str = "1",
    action: str = "add",
    quantity: int = 5,
    bandwidth: int = 100,
) -> dict[str, Any]:
    return {
        "id": item_id,
        "action": action,
        "quantity": quantity,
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
                    "value": bandwidth,
                }
            ],
        },
    }


def _external_id_entries(external_id: str) -> list[dict[str, Any]]:
    return [
        {
            "@type": "ExternalIdentifier",
            "owner": "cpq-simulator",
            "externalIdentifierType": "ProductOrder",
            "id": external_id,
        }
    ]


def _agreement_reference(agreement_id: str = AGREEMENT_ID) -> dict[str, Any]:
    return {
        "id": agreement_id,
        "href": f"/tmf-api/agreementManagement/v5/agreement/{agreement_id}",
        "@type": "AgreementRef",
    }


def _parent_reference(parent_id: str) -> dict[str, Any]:
    return {
        "id": parent_id,
        "href": f"{COLLECTION}/{parent_id}",
        "@type": "ProductOrderRef",
    }


def _project_reference(project_id: str = PROJECT_ID) -> dict[str, Any]:
    return {
        "id": project_id,
        "href": f"/tmf-api/projectManagement/v5/customerProject/{project_id}",
        "@type": "CustomerProjectRef",
    }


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


@pytest.fixture
def pm_client(monkeypatch: pytest.MonkeyPatch) -> FakeProjectClient:
    """Inject the fake project-management client on the validation seam."""
    client = FakeProjectClient()
    client.views[PROJECT_ID] = _project_view()
    monkeypatch.setattr(
        validation, "get_project_management_client", lambda: client, raising=False
    )
    return client


@pytest.fixture(autouse=True)
def _agreement_stub(agreement_client: Any) -> Any:
    agreement_client.agreements[AGREEMENT_ID] = _agreement_payload()
    return agreement_client


def _umbrella_body(
    *,
    external_id: str = "ext-umbrella",
    item_value: int = 100,
    item_id: str = "1",
    quantity: int = 5,
    place_codes: list[str] | None = None,
    requested_completion_date: str | None = None,
    customer: str = CUSTOMER_A,
) -> dict[str, Any]:
    """An agreement-path umbrella order: agreement reference only, no parent or
    project reference and not a revision."""
    body: dict[str, Any] = {
        "@type": "ProductOrder",
        "externalId": _external_id_entries(external_id),
        "relatedParty": [{"role": "customer", "partyOrPartyRole": {"id": customer}}],
        "agreementReference": _agreement_reference(),
        "place": [_place(code) for code in (place_codes or ["site-a"])],
        "productOrderItem": [
            _item(item_id=item_id, quantity=quantity, bandwidth=item_value)
        ],
    }
    if requested_completion_date is not None:
        body["requestedCompletionDate"] = requested_completion_date
    return body


def _child_body(
    parent_id: str,
    *,
    external_id: str = "ext-child",
    project_id: str = PROJECT_ID,
    agreement_id: str = AGREEMENT_ID,
    place_codes: list[str] | None = None,
    item_value: int = 100,
    item_id: str = "1",
    quantity: int = 5,
    customer: str = CUSTOMER_A,
) -> dict[str, Any]:
    return {
        "@type": "ProductOrder",
        "externalId": _external_id_entries(external_id),
        "relatedParty": [{"role": "customer", "partyOrPartyRole": {"id": customer}}],
        "place": [_place(code) for code in (place_codes or ["site-a"])],
        "agreementReference": _agreement_reference(agreement_id),
        "parentOrderReference": _parent_reference(parent_id),
        "projectReference": _project_reference(project_id),
        "productOrderItem": [
            _item(item_id=item_id, quantity=quantity, bandwidth=item_value)
        ],
    }


def _transactional_body(
    *,
    external_id: str = "ext-transactional",
    item_value: int = 100,
    item_id: str = "1",
    quantity: int = 5,
) -> dict[str, Any]:
    return {
        "@type": "ProductOrder",
        "externalId": _external_id_entries(external_id),
        "productOrderItem": [
            _item(item_id=item_id, quantity=quantity, bandwidth=item_value)
        ],
    }


def _revision_body(
    original_id: str,
    *,
    external_id: str = "ext-revision",
    item_value: int = 100,
    item_id: str = "1",
    quantity: int = 5,
    action: str = "add",
    agreement_id: str | None = None,
    parent_id: str | None = None,
    project_id: str | None = None,
    place_codes: list[str] | None = None,
    requested_completion_date: str | None = None,
    customer: str = CUSTOMER_A,
) -> dict[str, Any]:
    body: dict[str, Any] = {
        "@type": "ProductOrder",
        "externalId": _external_id_entries(external_id),
        "relatedParty": [{"role": "customer", "partyOrPartyRole": {"id": customer}}],
        "orderRelationship": [{"id": original_id, "relationshipType": "supplements"}],
        "productOrderItem": [
            _item(
                item_id=item_id,
                action=action,
                quantity=quantity,
                bandwidth=item_value,
            )
        ],
    }
    if agreement_id is not None:
        body["agreementReference"] = _agreement_reference(agreement_id)
    if parent_id is not None:
        body["parentOrderReference"] = _parent_reference(parent_id)
    if project_id is not None:
        body["projectReference"] = _project_reference(project_id)
    if place_codes is not None:
        body["place"] = [_place(code) for code in place_codes]
    if requested_completion_date is not None:
        body["requestedCompletionDate"] = requested_completion_date
    return body


def _create_event(
    body: dict[str, Any],
    *,
    key: str = "key-1",
    correlation: str | None = None,
) -> dict[str, Any]:
    headers: dict[str, str] = {"Idempotency-Key": key}
    if correlation is not None:
        headers["X-Correlation-Id"] = correlation
    return make_api_event(method="POST", path=COLLECTION, headers=headers, body=body)


def _post(
    body: dict[str, Any],
    *,
    key: str = "key-1",
    correlation: str | None = None,
) -> dict[str, Any]:
    return router.handler(_create_event(body, key=key, correlation=correlation), None)


def _accept_ok(
    body: dict[str, Any], *, key: str, correlation: str | None = None
) -> Any:
    result = _post(body, key=key, correlation=correlation)
    assert result["statusCode"] == 201
    return _body(result)


def _external_id(body: dict[str, Any]) -> str:
    return str((body.get("externalId") or [])[0]["id"])


def _async_accept(body: dict[str, Any]) -> accept.AcceptResult:
    return accept.accept_async(
        body,
        external_id_attribute=_external_id(body),
        correlation_id="corr-async",
    )


def _sqs_message(
    body: dict[str, Any],
    *,
    message_id: str = "m-revision",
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


def _revision_rows(dsql: Any) -> list[dict[str, Any]]:
    return list(dsql.tables.get("product_order_revision", []))


def _released_view(
    *,
    codes: tuple[str, ...] = ("site-a",),
    change_path: str | None = None,
) -> dict[str, Any]:
    return _project_view(
        sites=[
            _site(code, release_state="released", change_path=change_path)
            for code in codes
        ]
    )


# ==========================================================================
# Pure scope-change primitives (comparison.py)
# ==========================================================================


def test_item_digest_is_stable_across_item_and_characteristic_order() -> None:
    first = {
        "id": "1",
        "action": "add",
        "quantity": 5,
        "product": {
            "productSpecification": {"id": "spec-1", "version": "1"},
            "productCharacteristic": [
                {"name": "bandwidthMbps", "value": 100},
                {"name": "vlanId", "value": 7},
            ],
        },
    }
    second = {
        "id": "2",
        "action": "add",
        "quantity": 1,
        "product": {
            "productSpecification": {"id": "spec-2", "version": "2"},
            "productCharacteristic": [{"name": "bandwidthMbps", "value": 500}],
        },
    }
    swapped_characteristics = copy.deepcopy(first)
    swapped_characteristics["product"]["productCharacteristic"].reverse()
    assert comparison.order_item_digest(
        [first, second]
    ) == comparison.order_item_digest([swapped_characteristics, second])
    assert comparison.order_item_digest(
        [first, second]
    ) == comparison.order_item_digest([second, first])


@pytest.mark.parametrize(
    "mutation",
    [
        {"id": "9"},
        {"action": "modify"},
        {"quantity": 6},
        {"product": {"productSpecification": {"id": "spec-2"}}},
        {"product": {"productSpecification": {"version": "2"}}},
        {"product": {"productCharacteristic": [{"name": "vlanId", "value": 100}]}},
        {
            "product": {
                "productCharacteristic": [{"name": "bandwidthMbps", "value": 200}]
            }
        },
    ],
)
def test_item_digest_changes_on_each_scope_field(mutation: dict[str, Any]) -> None:
    baseline: dict[str, Any] = {
        "id": "1",
        "action": "add",
        "quantity": 5,
        "product": {
            "productSpecification": {"id": "spec-1", "version": "1"},
            "productCharacteristic": [{"name": "bandwidthMbps", "value": 100}],
        },
    }
    changed = copy.deepcopy(baseline)
    if "product" in mutation:
        product_mutation = mutation["product"]
        if "productSpecification" in product_mutation:
            changed["product"]["productSpecification"].update(
                product_mutation["productSpecification"]
            )
        if "productCharacteristic" in product_mutation:
            changed["product"]["productCharacteristic"] = product_mutation[
                "productCharacteristic"
            ]
    else:
        changed.update(mutation)
    assert comparison.order_item_digest([baseline]) != comparison.order_item_digest(
        [changed]
    )


def test_item_digest_ignores_extra_non_scope_fields() -> None:
    baseline: dict[str, Any] = {
        "id": "1",
        "action": "add",
        "quantity": 5,
        "product": {
            "productSpecification": {"id": "spec-1", "version": "1"},
            "productCharacteristic": [{"name": "bandwidthMbps", "value": 100}],
        },
    }
    decorated = copy.deepcopy(baseline)
    decorated["productOrderItemRelationship"] = [
        {"id": "2", "relationshipType": "bundles"}
    ]
    decorated["product"]["name"] = "Renamed product"
    assert comparison.order_item_digest([baseline]) == comparison.order_item_digest(
        [decorated]
    )


def test_place_code_set_extracts_valid_codes_only() -> None:
    places = [
        {"code": "site-b"},
        {"@type": "GeographicSite", "name": "No code"},
        {"code": "site-a"},
        {"code": ""},
        "not-a-mapping",
    ]
    assert comparison.place_code_set(places) == frozenset({"site-a", "site-b"})
    assert comparison.place_code_set(None) == frozenset()
    assert comparison.place_code_set([{"code": "site-a"}, {"code": "site-a"}]) == (
        frozenset({"site-a"})
    )


# ==========================================================================
# Child-order revision — classified by the supplemented child, inherits refs
# ==========================================================================


def _setup_umbrella_and_child(
    *,
    dsql: Any,
    pm_client: FakeProjectClient,
    umbrella_external_id: str = "ext-umbrella",
    child_external_id: str = "ext-child",
    umbrella_value: int = 100,
    child_value: int = 100,
) -> tuple[str, str]:
    pm_client.views[PROJECT_ID] = _released_view()
    umbrella = _accept_ok(
        _umbrella_body(external_id=umbrella_external_id, item_value=umbrella_value),
        key=f"key-{umbrella_external_id}",
    )
    child = _accept_ok(
        _child_body(
            umbrella["id"],
            external_id=child_external_id,
            item_value=child_value,
        ),
        key=f"key-{child_external_id}",
    )
    return str(umbrella["id"]), str(child["id"])


def test_child_order_revision_is_classified_child_revision_and_not_an_umbrella(
    as_caller: Any,
    dsql: Any,
    vp: Any,
    catalog: Any,
    publisher: Any,
    pm_client: FakeProjectClient,
) -> None:
    as_caller(CPQ_M2M)
    umbrella, child = _setup_umbrella_and_child(dsql=dsql, pm_client=pm_client)
    pm_calls_before = len(pm_client.calls)
    orders_before = len(_order_rows(dsql))
    published_before = len(publisher.published)
    body = _revision_body(child, external_id="ext-child-rev", item_value=200)
    result = _post(body, key="key-child-rev", correlation="corr-child-rev")
    assert result["statusCode"] == 201
    resource = _body(result)
    revision_id = resource["id"]
    # Classified by the supplemented child order; never a new umbrella.
    assert resource["orderClassification"] == "childRevision"
    assert resource["state"] == "acknowledged"
    assert resource["parentOrderReference"]["id"] == umbrella
    assert resource["agreementReference"]["id"] == AGREEMENT_ID
    assert resource["projectReference"]["id"] == PROJECT_ID
    # Stored hierarchy columns (the roll-up key + project + agreement).
    row = _order_row(dsql, revision_id)
    assert row["order_classification"] == "childRevision"
    assert row["parent_order_id"] == umbrella
    assert row["project_external_id"] == PROJECT_ID
    assert row["agreement_reference_id"] == AGREEMENT_ID
    # No new project/no project-management call, no new umbrella, one new order.
    assert len(pm_client.calls) == pm_calls_before
    assert len(_order_rows(dsql)) == orders_before + 1
    assert all(
        str(row["id"]) == revision_id
        or row.get("order_classification") != "umbrellaRevision"
        for row in _order_rows(dsql)
    )
    # One create event for the revision; the umbrella is unchanged (no roll-up
    # of its own and no parent event).
    assert len(publisher.published) == published_before + 1
    assert publisher.published[-1]["subject"] == revision_id
    assert _order_row(dsql, umbrella)["state"] == "acknowledged"
    assert len(_revision_rows(dsql)) == 1


def test_child_order_revision_naming_no_references_inherits_them(
    as_caller: Any,
    dsql: Any,
    vp: Any,
    catalog: Any,
    publisher: Any,
    pm_client: FakeProjectClient,
) -> None:
    as_caller(CPQ_M2M)
    umbrella, child = _setup_umbrella_and_child(dsql=dsql, pm_client=pm_client)
    pm_calls_before = len(pm_client.calls)
    # The revision names no parent-order, agreement or project reference.
    body = _revision_body(child, external_id="ext-inherit")
    assert "parentOrderReference" not in body
    assert "agreementReference" not in body
    assert "projectReference" not in body
    result = _post(body, key="key-inherit")
    assert result["statusCode"] == 201
    resource = _body(result)
    assert resource["orderClassification"] == "childRevision"
    assert resource["parentOrderReference"]["id"] == umbrella
    assert resource["agreementReference"]["id"] == AGREEMENT_ID
    assert resource["projectReference"]["id"] == PROJECT_ID
    row = _order_row(dsql, resource["id"])
    assert row["parent_order_id"] == umbrella
    assert row["project_external_id"] == PROJECT_ID
    assert row["agreement_reference_id"] == AGREEMENT_ID
    assert len(pm_client.calls) == pm_calls_before
    event_order = publisher.published[-1]["data"]["event"]["productOrder"]
    assert event_order["parentOrderReference"]["id"] == umbrella
    assert event_order["projectReference"]["id"] == PROJECT_ID


def test_child_order_revision_naming_the_same_references_is_accepted(
    as_caller: Any,
    dsql: Any,
    vp: Any,
    catalog: Any,
    publisher: Any,
    pm_client: FakeProjectClient,
) -> None:
    as_caller(CPQ_M2M)
    umbrella, child = _setup_umbrella_and_child(dsql=dsql, pm_client=pm_client)
    pm_calls_before = len(pm_client.calls)
    body = _revision_body(
        child,
        external_id="ext-same-refs",
        parent_id=umbrella,
        agreement_id=AGREEMENT_ID,
        project_id=PROJECT_ID,
    )
    result = _post(body, key="key-same-refs")
    assert result["statusCode"] == 201
    resource = _body(result)
    assert resource["orderClassification"] == "childRevision"
    assert resource["parentOrderReference"]["id"] == umbrella
    assert resource["agreementReference"]["id"] == AGREEMENT_ID
    assert resource["projectReference"]["id"] == PROJECT_ID
    assert len(pm_client.calls) == pm_calls_before


@pytest.mark.parametrize(
    ("field", "mismatching", "original"),
    [
        ("projectReference", PROJECT_OTHER, PROJECT_ID),
        ("parentOrderReference", None, None),
        ("agreementReference", "agr-2", AGREEMENT_ID),
    ],
)
def test_child_order_revision_naming_a_different_reference_is_400_naming_it(
    as_caller: Any,
    dsql: Any,
    vp: Any,
    catalog: Any,
    publisher: Any,
    pm_client: FakeProjectClient,
    field: str,
    mismatching: str | None,
    original: str | None,
) -> None:
    as_caller(CPQ_M2M)
    umbrella, child = _setup_umbrella_and_child(dsql=dsql, pm_client=pm_client)
    pm_calls_before = len(pm_client.calls)
    orders_before = len(_order_rows(dsql))
    published_before = len(publisher.published)
    if field == "parentOrderReference":
        mismatching = str(uuid.uuid4())
        original = umbrella
    kwargs: dict[str, Any] = {
        "external_id": f"ext-mismatch-{field}",
    }
    if field == "projectReference":
        kwargs["project_id"] = mismatching
    elif field == "parentOrderReference":
        kwargs["parent_id"] = mismatching
    else:
        kwargs["agreement_id"] = mismatching
    body = _revision_body(child, **kwargs)
    result = _post(body, key=f"key-mismatch-{field}")
    assert result["statusCode"] == 400
    error = _body(result)
    assert error["reason"] == "InvalidReference"
    assert field in error["message"]
    assert isinstance(mismatching, str)
    assert mismatching in error["message"]
    assert isinstance(original, str)
    assert original in error["message"]
    # Rejected locally before any project-management or agreement read.
    assert len(pm_client.calls) == pm_calls_before
    assert len(_order_rows(dsql)) == orders_before
    assert len(publisher.published) == published_before
    assert _revision_rows(dsql) == []


def test_child_order_revision_naming_another_customer_is_400_naming_the_supplemented_order(
    as_caller: Any,
    dsql: Any,
    vp: Any,
    catalog: Any,
    publisher: Any,
    agreement_client: Any,
    pm_client: FakeProjectClient,
) -> None:
    """Cross-tenant guard for child-order revisions (SEC-5 / TM-01): the
    revision's customer party ids MUST be present and intersect the
    supplemented child order's customer ids. A revision naming another customer
    is ``400 InvalidReference`` naming the supplemented child order — even
    under a multi-customer agreement where the delivered agreement verification
    passes — and creates nothing and publishes no event."""
    as_caller(CPQ_M2M)
    # The TM-01 premise: the child order's agreement is a multi-customer
    # agreement naming both customers, so agreement verification alone does not
    # stop the revision.
    agreement_client.agreements[AGREEMENT_ID]["engagedParty"].append({"id": "cust-2"})
    umbrella, child = _setup_umbrella_and_child(dsql=dsql, pm_client=pm_client)
    pm_calls_before = len(pm_client.calls)
    orders_before = len(_order_rows(dsql))
    published_before = len(publisher.published)
    body = _revision_body(child, external_id="ext-child-rev-foreign", customer="cust-2")
    result = _post(
        body, key="key-child-rev-foreign", correlation="corr-child-rev-foreign"
    )
    assert result["statusCode"] == 400
    error = _body(result)
    assert error["reason"] == "InvalidReference"
    assert child in error["message"]
    assert "customer" in error["message"]
    assert "cust-2" in error["message"]
    assert CUSTOMER_A in error["message"]
    assert len(pm_client.calls) == pm_calls_before
    assert len(_order_rows(dsql)) == orders_before
    assert len(publisher.published) == published_before
    assert _revision_rows(dsql) == []
    assert _order_row(dsql, child)["state"] == "acknowledged"
    assert _order_row(dsql, umbrella)["state"] == "acknowledged"


def test_child_order_revision_naming_no_customer_is_400_naming_the_supplemented_order(
    as_caller: Any,
    dsql: Any,
    vp: Any,
    catalog: Any,
    publisher: Any,
    agreement_client: Any,
    pm_client: FakeProjectClient,
) -> None:
    """Cross-tenant guard for child-order revisions (SEC-5 / SEC-6): a
    revision that names no customer party is ``400 InvalidReference`` naming
    the supplemented child order — nothing is created and no event is
    published."""
    as_caller(CPQ_M2M)
    umbrella, child = _setup_umbrella_and_child(dsql=dsql, pm_client=pm_client)
    pm_calls_before = len(pm_client.calls)
    orders_before = len(_order_rows(dsql))
    published_before = len(publisher.published)
    body = _revision_body(child, external_id="ext-child-rev-nocust")
    body.pop("relatedParty")
    result = _post(body, key="key-child-rev-nocust")
    assert result["statusCode"] == 400
    error = _body(result)
    assert error["reason"] == "InvalidReference"
    assert child in error["message"]
    assert "customer" in error["message"]
    assert len(pm_client.calls) == pm_calls_before
    assert len(_order_rows(dsql)) == orders_before
    assert len(publisher.published) == published_before
    assert _revision_rows(dsql) == []
    assert _order_row(dsql, child)["state"] == "acknowledged"
    assert _order_row(dsql, umbrella)["state"] == "acknowledged"


# ==========================================================================
# Child-order revision — reference inheritance before routing + agreement
# validation on the inherited agreement (F-03)
# ==========================================================================


def _add_custom_product(body: dict[str, Any]) -> None:
    """Add the customProduct characteristic that fires the shipped custom-product
    routing rule (target agreement)."""
    body["productOrderItem"][0]["product"]["productCharacteristic"].append(
        {"name": "customProduct", "value": True}
    )


def _routed_umbrella_and_child(
    *,
    dsql: Any,
    pm_client: FakeProjectClient,
    umbrella_external_id: str = "ext-umbrella-route",
    child_external_id: str = "ext-child-route",
) -> tuple[str, str]:
    """An umbrella and child on the agreement path with a shipped routing rule
    firing (custom product) — both carry the agreement reference explicitly."""
    pm_client.views[PROJECT_ID] = _released_view()
    umbrella_body = _umbrella_body(
        external_id=umbrella_external_id,
        quantity=3,
        requested_completion_date="2027-03-01T00:00:00Z",
    )
    _add_custom_product(umbrella_body)
    umbrella = _accept_ok(umbrella_body, key=f"key-{umbrella_external_id}")
    child_body = _child_body(
        str(umbrella["id"]),
        external_id=child_external_id,
        quantity=3,
    )
    child_body["requestedCompletionDate"] = "2027-03-01T00:00:00Z"
    _add_custom_product(child_body)
    child = _accept_ok(child_body, key=f"key-{child_external_id}")
    return str(umbrella["id"]), str(child["id"])


def test_child_order_revision_naming_no_references_inherits_them_under_a_routing_rule(
    as_caller: Any,
    dsql: Any,
    vp: Any,
    catalog: Any,
    publisher: Any,
    agreement_client: Any,
    pm_client: FakeProjectClient,
) -> None:
    """A child-order revision naming no references is routed on the **effective**
    payload (after reference inheritance): a shipped agreement-path routing rule
    firing on the revision's items must not reject it, because the inherited
    agreement reference places it on the agreement path. The accepted revision
    is agreement-path, carries the inherited references, and runs the agreement
    read + contracted-value validation on the inherited agreement."""
    as_caller(CPQ_M2M)
    seed.seed(dsql)
    umbrella, child = _routed_umbrella_and_child(dsql=dsql, pm_client=pm_client)
    agreement_calls_before = len(agreement_client.calls)
    pm_calls_before = len(pm_client.calls)
    orders_before = len(_order_rows(dsql))
    publisher.published.clear()
    body = _revision_body(
        child,
        external_id="ext-child-rev-route",
        quantity=3,
        requested_completion_date="2027-03-01T00:00:00Z",
    )
    assert "parentOrderReference" not in body
    assert "agreementReference" not in body
    assert "projectReference" not in body
    _add_custom_product(body)
    result = _post(body, key="key-child-rev-route")
    assert result["statusCode"] == 201
    resource = _body(result)
    assert resource["orderClassification"] == "childRevision"
    assert resource["intakePath"] == "agreement"
    assert resource["parentOrderReference"]["id"] == umbrella
    assert resource["agreementReference"]["id"] == AGREEMENT_ID
    assert resource["projectReference"]["id"] == PROJECT_ID
    assert resource["contractedValueValidation"]["agreementId"] == AGREEMENT_ID
    assert len(agreement_client.calls) == agreement_calls_before + 1
    assert agreement_client.calls[-1]["agreement_id"] == AGREEMENT_ID
    assert len(pm_client.calls) == pm_calls_before
    assert len(_order_rows(dsql)) == orders_before + 1
    assert len(_revision_rows(dsql)) == 1


@pytest.mark.parametrize(
    ("quantity", "completion_date", "expected_fragment"),
    [
        (8, "2027-03-01T00:00:00Z", "8"),
        (3, "2027-07-01T00:00:00Z", "2027-07-01"),
    ],
)
def test_child_order_revision_with_inherited_agreement_validates_contracted_values(
    as_caller: Any,
    dsql: Any,
    vp: Any,
    catalog: Any,
    publisher: Any,
    agreement_client: Any,
    pm_client: FakeProjectClient,
    quantity: int,
    completion_date: str,
    expected_fragment: str,
) -> None:
    """An agreement-path child-order revision that names no agreement inherits
    the original child's agreement and MUST still undergo the delivered
    agreement read/verification and contracted-value validation: an
    out-of-contract quantity or completion date is ``400
    ContractedValueViolation`` and no revision is created."""
    as_caller(CPQ_M2M)
    seed.seed(dsql)
    _umbrella, child = _routed_umbrella_and_child(dsql=dsql, pm_client=pm_client)
    agreement_calls_before = len(agreement_client.calls)
    orders_before = len(_order_rows(dsql))
    publisher.published.clear()
    body = _revision_body(
        child,
        external_id="ext-child-rev-contracted",
        quantity=quantity,
        requested_completion_date=completion_date,
    )
    assert "agreementReference" not in body
    _add_custom_product(body)
    result = _post(body, key="key-child-rev-contracted")
    assert result["statusCode"] == 400
    error = _body(result)
    assert error["reason"] == "ContractedValueViolation"
    assert expected_fragment in error["message"]
    assert len(agreement_client.calls) == agreement_calls_before + 1
    assert len(_order_rows(dsql)) == orders_before
    assert _revision_rows(dsql) == []
    assert publisher.published == []


# ==========================================================================
# Transactional revision — stays transactional, no project-management call
# ==========================================================================


def test_transactional_revision_stays_transactional(
    as_caller: Any,
    dsql: Any,
    vp: Any,
    catalog: Any,
    publisher: Any,
    pm_client: FakeProjectClient,
) -> None:
    as_caller(CPQ_M2M)
    original = _accept_ok(_transactional_body(external_id="ext-tx"), key="key-tx")
    assert original["orderClassification"] == "transactional"
    orders_before = len(_order_rows(dsql))
    published_before = len(publisher.published)
    body = _revision_body(str(original["id"]), external_id="ext-tx-rev")
    assert "agreementReference" not in body
    assert "parentOrderReference" not in body
    assert "projectReference" not in body
    result = _post(body, key="key-tx-rev")
    assert result["statusCode"] == 201
    resource = _body(result)
    assert resource["orderClassification"] == "transactionalRevision"
    assert "parentOrderReference" not in resource
    assert "projectReference" not in resource
    assert "agreementReference" not in resource
    row = _order_row(dsql, resource["id"])
    assert row["order_classification"] == "transactionalRevision"
    assert len(pm_client.calls) == 0
    assert len(_order_rows(dsql)) == orders_before + 1
    assert len(publisher.published) == published_before + 1
    assert publisher.published[-1]["subject"] == resource["id"]


# ==========================================================================
# Umbrella revision — remains umbrellaRevision; cannot be a parent
# ==========================================================================


def test_umbrella_revision_remains_umbrella_revision_and_cannot_be_a_parent(
    as_caller: Any,
    dsql: Any,
    vp: Any,
    catalog: Any,
    publisher: Any,
    pm_client: FakeProjectClient,
) -> None:
    as_caller(CPQ_M2M)
    # The umbrella's site stays unreleased in the project.
    pm_client.views[PROJECT_ID] = _project_view(
        sites=[_site("site-a", release_state="unreleased")]
    )
    umbrella = _accept_ok(
        _umbrella_body(external_id="ext-umbrella-u"), key="key-umbrella-u"
    )
    umbrella_id = str(umbrella["id"])
    # The umbrella's linked project is resolved from its own order-feed link
    # (the order-scoped release view) — never from a caller-supplied reference.
    pm_client.order_views[umbrella_id] = _project_view(
        sites=[_site("site-a", release_state="unreleased")]
    )
    orders_before = len(_order_rows(dsql))
    published_before = len(publisher.published)
    body = _revision_body(
        umbrella_id,
        external_id="ext-umbrella-rev",
        item_value=200,
        agreement_id=AGREEMENT_ID,
    )
    result = _post(body, key="key-umbrella-rev", correlation="corr-umbrella-rev")
    assert result["statusCode"] == 201
    resource = _body(result)
    revision_id = resource["id"]
    assert resource["orderClassification"] == "umbrellaRevision"
    assert resource["agreementReference"]["id"] == AGREEMENT_ID
    assert "projectReference" not in resource
    assert any(
        rel["id"] == umbrella_id and rel["relationshipType"] == "supplements"
        for rel in resource["orderRelationship"]
    )
    row = _order_row(dsql, revision_id)
    assert row["order_classification"] == "umbrellaRevision"
    assert row.get("project_external_id") is None
    # Accepted in place: the order-scoped release-state lookup saw the site
    # unreleased; the umbrella is unchanged and no child order/new project is
    # created.
    assert len(pm_client.calls) == 1
    assert pm_client.calls[0]["kind"] == "order"
    assert pm_client.calls[0]["order_id"] == umbrella_id
    assert pm_client.calls[0]["correlation_id"] == "corr-umbrella-rev"
    assert (
        pm_client.order_views[umbrella_id]["sites"][0]["releaseState"] == "unreleased"
    )
    assert len(_order_rows(dsql)) == orders_before + 1
    assert _order_row(dsql, umbrella_id)["state"] == "acknowledged"
    assert len(publisher.published) == published_before + 1
    assert publisher.published[-1]["subject"] == revision_id
    # The revision exposes no roll-up of its own and cannot be a parent.
    assert all(row.get("order_classification") != "child" for row in _order_rows(dsql))
    child = _child_body(revision_id, external_id="ext-child-of-rev")
    pm_calls_before = len(pm_client.calls)
    rejected = _post(child, key="key-child-of-rev")
    assert rejected["statusCode"] == 400
    error = _body(rejected)
    assert error["reason"] == "InvalidReference"
    assert revision_id in error["message"]
    assert "revision" in error["message"]
    assert "only an umbrella order may be a parent" in error["message"]
    assert len(_order_rows(dsql)) == orders_before + 1
    assert len(pm_client.calls) == pm_calls_before


# ==========================================================================
# Umbrella-revision path check — released / freshly released / live sites
# ==========================================================================


def test_umbrella_revision_changing_released_site_scope_is_409_in_flight(
    as_caller: Any,
    dsql: Any,
    vp: Any,
    catalog: Any,
    publisher: Any,
    pm_client: FakeProjectClient,
) -> None:
    as_caller(CPQ_M2M)
    umbrella, _child = _setup_umbrella_and_child(dsql=dsql, pm_client=pm_client)
    # The umbrella's linked project is resolved from its own order-feed link
    # (no projectReference on the revision, no child's project consulted).
    pm_client.order_views[umbrella] = _released_view()
    pm_calls_before = len(pm_client.calls)
    orders_before = len(_order_rows(dsql))
    outbox_before = len(_outbox_rows(dsql))
    published_before = len(publisher.published)
    body = _revision_body(
        umbrella,
        external_id="ext-rev-released",
        item_value=200,
        agreement_id=AGREEMENT_ID,
    )
    result = _post(body, key="key-rev-released", correlation="corr-rev-released")
    assert result["statusCode"] == 409
    error = _body(result)
    assert error["code"] == "409"
    assert error["reason"] == "SiteChangePathRequired"
    assert "site-a" in error["message"]
    assert "released" in error["message"]
    assert "inFlightChange" in error["message"]
    assert "changeOrder" not in error["message"]
    assert len(pm_client.calls) == pm_calls_before + 1
    assert pm_client.calls[-1]["kind"] == "order"
    assert pm_client.calls[-1]["order_id"] == umbrella
    assert pm_client.calls[-1]["correlation_id"] == "corr-rev-released"
    assert _order_row(dsql, umbrella)["state"] == "acknowledged"
    assert len(_order_rows(dsql)) == orders_before
    assert len(_outbox_rows(dsql)) == outbox_before
    assert len(publisher.published) == published_before
    assert _revision_rows(dsql) == []


def test_umbrella_revision_does_not_fall_back_to_a_stored_project_link(
    as_caller: Any,
    dsql: Any,
    vp: Any,
    catalog: Any,
    publisher: Any,
    pm_client: FakeProjectClient,
) -> None:
    """The umbrella→project linkage is exclusively the order-feed link read
    through ``GET /order/{orderId}/releaseView``: a stored
    ``project_external_id`` on the umbrella is never used as a fallback. With
    no projected order link the read is an order-scoped 404 → retryable 503."""
    as_caller(CPQ_M2M)
    pm_client.views[PROJECT_ID] = _released_view(change_path="inFlightChange")
    umbrella = _accept_ok(
        _umbrella_body(external_id="ext-umbrella-linked"), key="key-umbrella-linked"
    )
    umbrella_id = str(umbrella["id"])
    # A stored project link exists on the umbrella row — it must NOT be used.
    _order_row(dsql, umbrella_id)["project_external_id"] = PROJECT_ID
    orders_before = len(_order_rows(dsql))
    published_before = len(publisher.published)
    body = _revision_body(
        umbrella_id,
        external_id="ext-rev-linked",
        item_value=200,
        agreement_id=AGREEMENT_ID,
    )
    result = _post(body, key="key-rev-linked")
    assert result["statusCode"] == 503
    assert _body(result)["reason"] == "ProjectManagementUnavailable"
    assert len(pm_client.calls) == 1
    assert pm_client.calls[0]["kind"] == "order"
    assert pm_client.calls[0]["order_id"] == umbrella_id
    assert "project_id" not in pm_client.calls[0]
    assert len(_order_rows(dsql)) == orders_before
    assert len(publisher.published) == published_before
    assert _revision_rows(dsql) == []


def test_umbrella_revision_covering_freshly_released_site_names_in_flight_path(
    as_caller: Any,
    dsql: Any,
    vp: Any,
    catalog: Any,
    publisher: Any,
    pm_client: FakeProjectClient,
) -> None:
    as_caller(CPQ_M2M)
    # A fresh umbrella with NO child order and NO projectReference: its project
    # resolves from its own order-feed link (the order-scoped release view). A
    # site released by a release command with no child order or active service
    # created for it yet still exposes inFlightChange (not changeOrder).
    umbrella = _accept_ok(
        _umbrella_body(external_id="ext-umbrella-fresh"), key="key-umbrella-fresh"
    )
    umbrella_id = str(umbrella["id"])
    pm_client.order_views[umbrella_id] = _released_view(change_path="inFlightChange")
    orders_before = len(_order_rows(dsql))
    published_before = len(publisher.published)
    body = _revision_body(
        umbrella_id,
        external_id="ext-rev-fresh",
        item_value=200,
        agreement_id=AGREEMENT_ID,
    )
    assert "projectReference" not in body
    result = _post(body, key="key-rev-fresh")
    assert result["statusCode"] == 409
    error = _body(result)
    assert error["reason"] == "SiteChangePathRequired"
    assert "site-a" in error["message"]
    assert "released" in error["message"]
    assert "inFlightChange" in error["message"]
    assert "changeOrder" not in error["message"]
    assert len(pm_client.calls) == 1
    assert pm_client.calls[0]["kind"] == "order"
    assert pm_client.calls[0]["order_id"] == umbrella_id
    assert len(_order_rows(dsql)) == orders_before
    assert _order_row(dsql, umbrella_id)["state"] == "acknowledged"
    assert len(publisher.published) == published_before
    assert _revision_rows(dsql) == []


def test_umbrella_revision_changing_live_site_scope_is_409_change_order(
    as_caller: Any,
    dsql: Any,
    vp: Any,
    catalog: Any,
    publisher: Any,
    pm_client: FakeProjectClient,
) -> None:
    as_caller(CPQ_M2M)
    umbrella = _accept_ok(
        _umbrella_body(external_id="ext-umbrella-live"), key="key-umbrella-live"
    )
    umbrella_id = str(umbrella["id"])
    pm_client.order_views[umbrella_id] = _released_view(change_path="changeOrder")
    orders_before = len(_order_rows(dsql))
    published_before = len(publisher.published)
    body = _revision_body(
        umbrella_id,
        external_id="ext-rev-live",
        item_value=200,
        agreement_id=AGREEMENT_ID,
    )
    result = _post(body, key="key-rev-live")
    assert result["statusCode"] == 409
    error = _body(result)
    assert error["reason"] == "SiteChangePathRequired"
    assert "site-a" in error["message"]
    assert "released" in error["message"]
    assert "changeOrder" in error["message"]
    assert "inFlightChange" not in error["message"]
    assert len(pm_client.calls) == 1
    assert pm_client.calls[0]["kind"] == "order"
    assert pm_client.calls[0]["order_id"] == umbrella_id
    assert len(_order_rows(dsql)) == orders_before
    assert _order_row(dsql, umbrella_id)["state"] == "acknowledged"
    assert len(publisher.published) == published_before
    assert _revision_rows(dsql) == []


def test_umbrella_revision_changing_only_unreleased_site_scope_is_201_in_place(
    as_caller: Any,
    dsql: Any,
    vp: Any,
    catalog: Any,
    publisher: Any,
    pm_client: FakeProjectClient,
) -> None:
    as_caller(CPQ_M2M)
    umbrella = _accept_ok(
        _umbrella_body(external_id="ext-umbrella-unrel"), key="key-umbrella-unrel"
    )
    umbrella_id = str(umbrella["id"])
    pm_client.order_views[umbrella_id] = _project_view(
        sites=[_site("site-a", release_state="unreleased")]
    )
    orders_before = len(_order_rows(dsql))
    published_before = len(publisher.published)
    body = _revision_body(
        umbrella_id,
        external_id="ext-rev-unrel",
        item_value=200,
        agreement_id=AGREEMENT_ID,
    )
    assert "projectReference" not in body
    result = _post(body, key="key-rev-unrel", correlation="corr-rev-unrel")
    assert result["statusCode"] == 201
    resource = _body(result)
    assert resource["orderClassification"] == "umbrellaRevision"
    assert resource["state"] == "acknowledged"
    assert "projectReference" not in resource
    assert len(pm_client.calls) == 1
    assert pm_client.calls[0]["kind"] == "order"
    assert pm_client.calls[0]["order_id"] == umbrella_id
    assert pm_client.calls[0]["correlation_id"] == "corr-rev-unrel"
    # Applied in place: the site stays unreleased, the umbrella is unchanged
    # and no child order is created.
    assert (
        pm_client.order_views[umbrella_id]["sites"][0]["releaseState"] == "unreleased"
    )
    assert len(_order_rows(dsql)) == orders_before + 1
    assert all(row.get("order_classification") != "child" for row in _order_rows(dsql))
    assert _order_row(dsql, umbrella_id)["state"] == "acknowledged"
    assert len(publisher.published) == published_before + 1
    assert publisher.published[-1]["subject"] == resource["id"]
    assert len(_revision_rows(dsql)) == 1


def test_umbrella_revision_adding_brand_new_place_is_unreleased_scope_201(
    as_caller: Any,
    dsql: Any,
    vp: Any,
    catalog: Any,
    publisher: Any,
    pm_client: FakeProjectClient,
) -> None:
    """Review-focus item 4: a revision adding a place that is not yet a project
    site changes that site's ordered scope (scope introduced), but the site has
    no release state — treated as unreleased and accepted in place, never
    rejected."""
    as_caller(CPQ_M2M)
    umbrella = _accept_ok(
        _umbrella_body(external_id="ext-umbrella-newplace"), key="key-umbrella-newplace"
    )
    umbrella_id = str(umbrella["id"])
    pm_client.order_views[umbrella_id] = _released_view()
    orders_before = len(_order_rows(dsql))
    published_before = len(publisher.published)
    # Item digest unchanged; place membership gains the brand-new site-new.
    body = _revision_body(
        umbrella_id,
        external_id="ext-rev-newplace",
        item_value=100,
        agreement_id=AGREEMENT_ID,
        place_codes=["site-a", "site-new"],
    )
    result = _post(body, key="key-rev-newplace")
    assert result["statusCode"] == 201
    resource = _body(result)
    assert resource["orderClassification"] == "umbrellaRevision"
    assert [entry["code"] for entry in resource["place"]] == ["site-a", "site-new"]
    assert len(pm_client.calls) == 1
    assert len(_order_rows(dsql)) == orders_before + 1
    assert _order_row(dsql, umbrella_id)["state"] == "acknowledged"
    assert len(publisher.published) == published_before + 1


def test_umbrella_revision_removing_a_released_place_is_409(
    as_caller: Any,
    dsql: Any,
    vp: Any,
    catalog: Any,
    publisher: Any,
    pm_client: FakeProjectClient,
) -> None:
    as_caller(CPQ_M2M)
    umbrella = _accept_ok(
        _umbrella_body(
            external_id="ext-umbrella-remove",
            place_codes=["site-a", "site-b"],
        ),
        key="key-umbrella-remove",
    )
    umbrella_id = str(umbrella["id"])
    pm_client.order_views[umbrella_id] = _released_view(
        codes=("site-a", "site-b"), change_path="inFlightChange"
    )
    orders_before = len(_order_rows(dsql))
    published_before = len(publisher.published)
    # Item digest unchanged; place membership removes site-b (scope removed).
    body = _revision_body(
        umbrella_id,
        external_id="ext-rev-remove",
        item_value=100,
        agreement_id=AGREEMENT_ID,
        place_codes=["site-a"],
    )
    result = _post(body, key="key-rev-remove")
    assert result["statusCode"] == 409
    error = _body(result)
    assert error["reason"] == "SiteChangePathRequired"
    assert "site-b" in error["message"]
    assert "released" in error["message"]
    assert "inFlightChange" in error["message"]
    assert "site-a" not in error["message"]
    assert len(pm_client.calls) == 1
    assert len(_order_rows(dsql)) == orders_before
    assert _order_row(dsql, umbrella_id)["state"] == "acknowledged"
    assert len(publisher.published) == published_before
    assert _revision_rows(dsql) == []


def test_umbrella_revision_names_the_first_offending_site_sorted_by_code(
    as_caller: Any,
    dsql: Any,
    vp: Any,
    catalog: Any,
    publisher: Any,
    pm_client: FakeProjectClient,
) -> None:
    as_caller(CPQ_M2M)
    umbrella = _accept_ok(
        _umbrella_body(
            external_id="ext-umbrella-sorted",
            place_codes=["site-b", "site-a"],
        ),
        key="key-umbrella-sorted",
    )
    umbrella_id = str(umbrella["id"])
    pm_client.order_views[umbrella_id] = _released_view(
        codes=("site-b", "site-a"), change_path="inFlightChange"
    )
    body = _revision_body(
        umbrella_id,
        external_id="ext-rev-sorted",
        item_value=200,
        agreement_id=AGREEMENT_ID,
    )
    result = _post(body, key="key-rev-sorted")
    assert result["statusCode"] == 409
    error = _body(result)
    assert error["reason"] == "SiteChangePathRequired"
    assert "site-a" in error["message"]
    assert "site-b" not in error["message"]
    assert len(pm_client.calls) == 1
    assert _revision_rows(dsql) == []


# ==========================================================================
# Date-only revision — accepted, no project-management read
# ==========================================================================


def test_date_only_umbrella_revision_is_201_and_makes_no_pm_call(
    as_caller: Any,
    dsql: Any,
    vp: Any,
    catalog: Any,
    publisher: Any,
    pm_client: FakeProjectClient,
) -> None:
    as_caller(CPQ_M2M)
    pm_client.views[PROJECT_ID] = _released_view(change_path="changeOrder")
    umbrella = _accept_ok(
        _umbrella_body(external_id="ext-umbrella-date"), key="key-umbrella-date"
    )
    umbrella_id = str(umbrella["id"])
    orders_before = len(_order_rows(dsql))
    published_before = len(publisher.published)
    # Only the requested completion date changes: identical items, place
    # omitted (inherited from the original), no project reference.
    body = _revision_body(
        umbrella_id,
        external_id="ext-rev-date",
        item_value=100,
        agreement_id=AGREEMENT_ID,
        requested_completion_date="2027-03-01T00:00:00Z",
    )
    assert "place" not in body
    result = _post(body, key="key-rev-date")
    assert result["statusCode"] == 201
    resource = _body(result)
    assert resource["orderClassification"] == "umbrellaRevision"
    assert resource["requestedCompletionDate"].startswith("2027-03-01")
    # No scope changed: the release state was never read.
    assert pm_client.calls == []
    assert len(_order_rows(dsql)) == orders_before + 1
    assert _order_row(dsql, umbrella_id)["state"] == "acknowledged"
    assert len(publisher.published) == published_before + 1
    assert publisher.published[-1]["subject"] == resource["id"]


def test_umbrella_revision_with_unlinked_umbrella_order_is_503_and_same_key_retry_creates_one(
    as_caller: Any,
    dsql: Any,
    vp: Any,
    catalog: Any,
    publisher: Any,
    pm_client: FakeProjectClient,
) -> None:
    """An order-scoped 404 (the umbrella order is not yet linked to a project —
    an order-feed projection lag) maps to the retryable ``503
    ProjectManagementUnavailable``: nothing is stored and a same-key retry
    creates exactly one revision once the link is present."""
    as_caller(CPQ_M2M)
    umbrella = _accept_ok(
        _umbrella_body(external_id="ext-umbrella-unlinked"),
        key="key-umbrella-unlinked",
    )
    umbrella_id = str(umbrella["id"])
    orders_before = len(_order_rows(dsql))
    published_before = len(publisher.published)
    body = _revision_body(
        umbrella_id,
        external_id="ext-rev-unlinked",
        item_value=200,
        agreement_id=AGREEMENT_ID,
    )
    first = _post(body, key="key-rev-unlinked")
    assert first["statusCode"] == 503
    assert _body(first)["reason"] == "ProjectManagementUnavailable"
    assert len(_order_rows(dsql)) == orders_before
    assert len(publisher.published) == published_before
    assert _revision_rows(dsql) == []
    assert len(pm_client.calls) == 1
    assert pm_client.calls[0]["kind"] == "order"
    assert pm_client.calls[0]["order_id"] == umbrella_id
    # The order feed catches up: the umbrella's linked project is readable. The
    # same idempotency key retries and creates exactly one revision.
    pm_client.order_views[umbrella_id] = _project_view(
        sites=[_site("site-a", release_state="unreleased")]
    )
    second = _post(body, key="key-rev-unlinked")
    assert second["statusCode"] == 201
    resource = _body(second)
    assert resource["orderClassification"] == "umbrellaRevision"
    assert len(_order_rows(dsql)) == orders_before + 1
    assert len(_revision_rows(dsql)) == 1
    assert len(publisher.published) == published_before + 1
    assert publisher.published[-1]["subject"] == resource["id"]
    assert len(pm_client.calls) == 2
    assert all(call["kind"] == "order" for call in pm_client.calls)


# ==========================================================================
# Supplied projectReference — consistency check only (never selects/echoes)
# ==========================================================================


def test_umbrella_revision_with_matching_project_reference_is_accepted_and_not_echoed(
    as_caller: Any,
    dsql: Any,
    vp: Any,
    catalog: Any,
    publisher: Any,
    pm_client: FakeProjectClient,
) -> None:
    """A supplied ``projectReference`` equal to the umbrella's linked project is
    validated and accepted: it is never stored and never echoed on the revision,
    and the order-scoped read (not the project-scoped read) resolves the
    project."""
    as_caller(CPQ_M2M)
    umbrella = _accept_ok(
        _umbrella_body(external_id="ext-umbrella-match"), key="key-umbrella-match"
    )
    umbrella_id = str(umbrella["id"])
    pm_client.order_views[umbrella_id] = _project_view(
        sites=[_site("site-a", release_state="unreleased")]
    )
    orders_before = len(_order_rows(dsql))
    published_before = len(publisher.published)
    body = _revision_body(
        umbrella_id,
        external_id="ext-rev-match",
        item_value=200,
        agreement_id=AGREEMENT_ID,
        project_id=PROJECT_ID,
    )
    result = _post(body, key="key-rev-match")
    assert result["statusCode"] == 201
    resource = _body(result)
    assert resource["orderClassification"] == "umbrellaRevision"
    assert "projectReference" not in resource
    row = _order_row(dsql, resource["id"])
    assert row.get("project_external_id") is None
    assert len(pm_client.calls) == 1
    assert pm_client.calls[0]["kind"] == "order"
    assert pm_client.calls[0]["order_id"] == umbrella_id
    assert len(_order_rows(dsql)) == orders_before + 1
    assert len(publisher.published) == published_before + 1
    assert len(_revision_rows(dsql)) == 1


def test_umbrella_revision_with_another_project_reference_is_400_invalid_reference(
    as_caller: Any,
    dsql: Any,
    vp: Any,
    catalog: Any,
    publisher: Any,
    pm_client: FakeProjectClient,
) -> None:
    """A supplied ``projectReference`` naming another project is rejected ``400
    InvalidReference`` naming the reference, the supplied id and the
    supplemented umbrella order: it never selects the project or bypasses the
    released-site change-path gate, and nothing is created."""
    as_caller(CPQ_M2M)
    umbrella = _accept_ok(
        _umbrella_body(external_id="ext-umbrella-foreign"), key="key-umbrella-foreign"
    )
    umbrella_id = str(umbrella["id"])
    # The linked project has a released site: a caller-supplied foreign project
    # in no way releases the gate.
    pm_client.order_views[umbrella_id] = _released_view(change_path="inFlightChange")
    orders_before = len(_order_rows(dsql))
    published_before = len(publisher.published)
    body = _revision_body(
        umbrella_id,
        external_id="ext-rev-foreign",
        item_value=200,
        agreement_id=AGREEMENT_ID,
        project_id=PROJECT_OTHER,
    )
    result = _post(body, key="key-rev-foreign")
    assert result["statusCode"] == 400
    error = _body(result)
    assert error["reason"] == "InvalidReference"
    assert "projectReference" in error["message"]
    assert PROJECT_OTHER in error["message"]
    assert umbrella_id in error["message"]
    assert "not the project of umbrella order" in error["message"]
    assert PROJECT_ID in error["message"]  # the linked project is named
    assert len(pm_client.calls) == 1
    assert pm_client.calls[0]["kind"] == "order"
    assert pm_client.calls[0]["order_id"] == umbrella_id
    assert len(_order_rows(dsql)) == orders_before
    assert _order_row(dsql, umbrella_id)["state"] == "acknowledged"
    assert len(publisher.published) == published_before
    assert _revision_rows(dsql) == []


@pytest.mark.parametrize(
    ("view_customer", "revision_customer", "supplied_project"),
    [
        # The linked project belongs to another customer.
        ("cust-2", CUSTOMER_A, None),
        # The revision names a different customer than the umbrella.
        (CUSTOMER_A, "cust-2", None),
        # Linked project of another customer with a supplied projectReference.
        ("cust-2", CUSTOMER_A, PROJECT_ID),
    ],
)
def test_umbrella_revision_linkage_mismatch_is_400_naming_the_umbrella_order(
    as_caller: Any,
    dsql: Any,
    vp: Any,
    catalog: Any,
    publisher: Any,
    pm_client: FakeProjectClient,
    view_customer: str,
    revision_customer: str,
    supplied_project: str | None,
) -> None:
    """The linked project's customer MUST belong to the umbrella order's
    customer and the revision's customer ids MUST intersect the umbrella's
    (cross-tenant guard); a mismatch is ``400 InvalidReference`` naming the
    supplemented umbrella order, nothing is stored."""
    as_caller(CPQ_M2M)
    umbrella = _accept_ok(
        _umbrella_body(external_id="ext-umbrella-linkage"),
        key="key-umbrella-linkage",
    )
    umbrella_id = str(umbrella["id"])
    pm_client.order_views[umbrella_id] = _project_view(
        customer=view_customer,
        sites=[_site("site-a", release_state="released")],
    )
    orders_before = len(_order_rows(dsql))
    published_before = len(publisher.published)
    body = _revision_body(
        umbrella_id,
        external_id="ext-rev-linkage",
        item_value=200,
        agreement_id=AGREEMENT_ID,
        customer=revision_customer,
        project_id=supplied_project,
    )
    result = _post(body, key="key-rev-linkage")
    assert result["statusCode"] == 400
    error = _body(result)
    assert error["reason"] == "InvalidReference"
    assert umbrella_id in error["message"]
    assert "customer" in error["message"]
    if supplied_project is not None:
        assert "projectReference" in error["message"]
    assert len(pm_client.calls) == 1
    assert pm_client.calls[0]["kind"] == "order"
    assert pm_client.calls[0]["order_id"] == umbrella_id
    assert len(_order_rows(dsql)) == orders_before
    assert _order_row(dsql, umbrella_id)["state"] == "acknowledged"
    assert len(publisher.published) == published_before
    assert _revision_rows(dsql) == []


def test_umbrella_revision_naming_no_customer_is_400_naming_the_supplemented_order(
    as_caller: Any,
    dsql: Any,
    vp: Any,
    catalog: Any,
    publisher: Any,
    pm_client: FakeProjectClient,
) -> None:
    """Cross-tenant guard (SEC-6): an umbrella revision MUST name a customer
    party of the supplemented umbrella order. A revision omitting
    ``relatedParty`` and ``agreementReference`` is ``400 InvalidReference``
    naming the supplemented umbrella order rather than being accepted in place
    — nothing is created and no event is published."""
    as_caller(CPQ_M2M)
    umbrella = _accept_ok(
        _umbrella_body(external_id="ext-umbrella-nocust"), key="key-umbrella-nocust"
    )
    umbrella_id = str(umbrella["id"])
    pm_client.order_views[umbrella_id] = _project_view(
        sites=[_site("site-a", release_state="unreleased")]
    )
    orders_before = len(_order_rows(dsql))
    published_before = len(publisher.published)
    body = _revision_body(umbrella_id, external_id="ext-rev-nocust", item_value=200)
    assert "agreementReference" not in body
    body.pop("relatedParty")
    result = _post(body, key="key-rev-nocust")
    assert result["statusCode"] == 400
    error = _body(result)
    assert error["reason"] == "InvalidReference"
    assert umbrella_id in error["message"]
    assert "customer" in error["message"]
    assert len(_order_rows(dsql)) == orders_before
    assert _order_row(dsql, umbrella_id)["state"] == "acknowledged"
    assert len(publisher.published) == published_before
    assert _revision_rows(dsql) == []
    assert len(pm_client.calls) == 1
    assert pm_client.calls[0]["kind"] == "order"
    assert pm_client.calls[0]["order_id"] == umbrella_id


def test_date_only_umbrella_revision_naming_no_customer_is_400_naming_the_supplemented_order(
    as_caller: Any,
    dsql: Any,
    vp: Any,
    catalog: Any,
    publisher: Any,
    pm_client: FakeProjectClient,
) -> None:
    """Cross-tenant guard (SEC-6): the customer-party rule applies to every
    umbrella revision, including one with no ordered-scope change (a date-only
    revision makes no project-management call): a revision naming no customer
    is ``400 InvalidReference`` naming the supplemented umbrella order."""
    as_caller(CPQ_M2M)
    umbrella = _accept_ok(
        _umbrella_body(external_id="ext-umbrella-nocust-date"),
        key="key-umbrella-nocust-date",
    )
    umbrella_id = str(umbrella["id"])
    orders_before = len(_order_rows(dsql))
    published_before = len(publisher.published)
    body = _revision_body(
        umbrella_id,
        external_id="ext-rev-nocust-date",
        item_value=100,
        requested_completion_date="2027-03-01T00:00:00Z",
    )
    assert "agreementReference" not in body
    body.pop("relatedParty")
    result = _post(body, key="key-rev-nocust-date")
    assert result["statusCode"] == 400
    error = _body(result)
    assert error["reason"] == "InvalidReference"
    assert umbrella_id in error["message"]
    assert "customer" in error["message"]
    assert pm_client.calls == []
    assert len(_order_rows(dsql)) == orders_before
    assert _order_row(dsql, umbrella_id)["state"] == "acknowledged"
    assert len(publisher.published) == published_before
    assert _revision_rows(dsql) == []


# ==========================================================================
# Release-state lookup unavailable — 503 and same-key retry
# ==========================================================================


def test_umbrella_revision_release_state_lookup_unavailable_then_same_key_retry(
    as_caller: Any,
    dsql: Any,
    vp: Any,
    catalog: Any,
    publisher: Any,
    pm_client: FakeProjectClient,
) -> None:
    as_caller(CPQ_M2M)
    umbrella = _accept_ok(
        _umbrella_body(external_id="ext-umbrella-outage"), key="key-umbrella-outage"
    )
    umbrella_id = str(umbrella["id"])
    pm_client.order_views[umbrella_id] = _project_view(
        sites=[_site("site-a", release_state="unreleased")]
    )
    orders_before = len(_order_rows(dsql))
    published_before = len(publisher.published)
    body = _revision_body(
        umbrella_id,
        external_id="ext-rev-outage",
        item_value=200,
        agreement_id=AGREEMENT_ID,
    )
    pm_client.raises = TmfApiError(
        TmfErrorKind.DOWNSTREAM_UNAVAILABLE,
        reason="ProjectManagementUnavailable",
        message="Project-management is unavailable; retry with the same key",
    )
    first = _post(body, key="key-rev-outage")
    assert first["statusCode"] == 503
    assert _body(first)["reason"] == "ProjectManagementUnavailable"
    assert len(_order_rows(dsql)) == orders_before
    assert publisher.published[-1]["subject"] == umbrella_id
    assert len(publisher.published) == published_before
    assert _revision_rows(dsql) == []
    # The service recovers; the same key retries and creates exactly one
    # revision.
    pm_client.raises = None
    second = _post(body, key="key-rev-outage")
    assert second["statusCode"] == 201
    resource = _body(second)
    assert resource["orderClassification"] == "umbrellaRevision"
    assert len(_order_rows(dsql)) == orders_before + 1
    assert len(_revision_rows(dsql)) == 1
    assert len(publisher.published) == published_before + 1
    assert publisher.published[-1]["subject"] == resource["id"]
    assert len(pm_client.calls) == 2
    assert all(call["kind"] == "order" for call in pm_client.calls)


# ==========================================================================
# Re-submission returns the original rejection
# ==========================================================================


def test_umbrella_revision_resubmission_returns_the_original_rejection(
    as_caller: Any,
    dsql: Any,
    vp: Any,
    catalog: Any,
    publisher: Any,
    pm_client: FakeProjectClient,
) -> None:
    as_caller(CPQ_M2M)
    umbrella = _accept_ok(
        _umbrella_body(external_id="ext-umbrella-resub"), key="key-umbrella-resub"
    )
    umbrella_id = str(umbrella["id"])
    pm_client.order_views[umbrella_id] = _released_view(change_path="inFlightChange")
    orders_before = len(_order_rows(dsql))
    published_before = len(publisher.published)
    body = _revision_body(
        umbrella_id,
        external_id="ext-rev-resub",
        item_value=200,
        agreement_id=AGREEMENT_ID,
    )
    first = _post(body, key="key-rev-resub")
    assert first["statusCode"] == 409
    error = _body(first)
    assert error["reason"] == "SiteChangePathRequired"
    assert "site-a" in error["message"]
    second = _post(body, key="key-rev-resub")
    assert second["statusCode"] == 409
    assert _body(second) == error
    assert len(_order_rows(dsql)) == orders_before
    assert _order_row(dsql, umbrella_id)["state"] == "acknowledged"
    assert _revision_rows(dsql) == []
    assert len(publisher.published) == published_before


# ==========================================================================
# Async entry applies the same path rule
# ==========================================================================


def test_async_entry_applies_the_umbrella_revision_path_rule(
    dsql: Any,
    catalog: Any,
    publisher: Any,
    pm_client: FakeProjectClient,
    caplog: Any,
) -> None:
    # Seed the umbrella via the async entry too (no JWT).
    umbrella_body = _umbrella_body(external_id="ext-umbrella-async")
    umbrella_result = accept.accept_async(
        umbrella_body,
        external_id_attribute=_external_id(umbrella_body),
        correlation_id="corr-async-umbrella",
    )
    assert umbrella_result.response.status == 201
    umbrella_id = str(umbrella_result.response.body["id"])
    pm_client.order_views[umbrella_id] = _released_view(change_path="inFlightChange")
    orders_before = len(_order_rows(dsql))
    published_before = len(publisher.published)
    body = _revision_body(
        umbrella_id,
        external_id="ext-rev-async",
        item_value=200,
        agreement_id=AGREEMENT_ID,
    )
    with pytest.raises(TmfApiError) as excinfo:
        _async_accept(body)
    error = excinfo.value
    assert error.kind is TmfErrorKind.STATE_CONFLICT
    assert error.reason == "SiteChangePathRequired"
    assert "site-a" in (error.message or "")
    assert "inFlightChange" in (error.message or "")
    status, error_body = tmf_error_response(error)
    assert status == 409
    assert error_body["reason"] == "SiteChangePathRequired"
    assert len(_order_rows(dsql)) == orders_before
    assert _revision_rows(dsql) == []
    assert len(publisher.published) == published_before
    assert len(pm_client.calls) == 1
    assert pm_client.calls[0]["kind"] == "order"
    assert pm_client.calls[0]["order_id"] == umbrella_id
    # Over SQS the rejection is permanent: logged + acked, no revision created,
    # and a re-sent identical submission rejects the same way.
    record = _sqs_message(body, message_id="m-rev-async", external_id="ext-rev-async")
    first = consumer.handler({"Records": [record]}, None)
    second = consumer.handler({"Records": [record]}, None)
    assert first == {"batchItemFailures": []}
    assert second == {"batchItemFailures": []}
    assert len(_order_rows(dsql)) == orders_before
    assert _revision_rows(dsql) == []
    assert len(publisher.published) == published_before
    outcomes = [getattr(record_log, "outcome", None) for record_log in caplog.records]
    assert outcomes.count("rejected-permanent") == 2


def test_async_entry_rejects_a_foreign_project_reference_on_an_umbrella_revision(
    dsql: Any,
    catalog: Any,
    publisher: Any,
    pm_client: FakeProjectClient,
) -> None:
    """The async entry applies the same linkage validation: a supplied
    ``projectReference`` naming another project is a permanent ``400
    InvalidReference`` naming the reference and the umbrella order."""
    umbrella_body = _umbrella_body(external_id="ext-umbrella-async-foreign")
    umbrella_result = accept.accept_async(
        umbrella_body,
        external_id_attribute=_external_id(umbrella_body),
        correlation_id="corr-async-foreign",
    )
    assert umbrella_result.response.status == 201
    umbrella_id = str(umbrella_result.response.body["id"])
    pm_client.order_views[umbrella_id] = _released_view(change_path="inFlightChange")
    orders_before = len(_order_rows(dsql))
    body = _revision_body(
        umbrella_id,
        external_id="ext-rev-async-foreign",
        item_value=200,
        agreement_id=AGREEMENT_ID,
        project_id=PROJECT_OTHER,
    )
    with pytest.raises(TmfApiError) as excinfo:
        _async_accept(body)
    error = excinfo.value
    assert error.kind is TmfErrorKind.VALIDATION
    assert error.reason == "InvalidReference"
    assert "projectReference" in (error.message or "")
    assert PROJECT_OTHER in (error.message or "")
    assert umbrella_id in (error.message or "")
    assert len(_order_rows(dsql)) == orders_before
    assert _revision_rows(dsql) == []
    assert len(pm_client.calls) == 1
    assert pm_client.calls[0]["kind"] == "order"
    assert pm_client.calls[0]["order_id"] == umbrella_id


# ==========================================================================
# Authorization — an unauthorized revision is 403
# ==========================================================================


def test_unauthorized_revision_is_403(
    as_caller: Any,
    dsql: Any,
    vp: Any,
    catalog: Any,
    publisher: Any,
    pm_client: FakeProjectClient,
) -> None:
    as_caller(CPQ_M2M)
    umbrella = _accept_ok(
        _umbrella_body(external_id="ext-umbrella-unauth"), key="key-umbrella-unauth"
    )
    umbrella_id = str(umbrella["id"])
    orders_before = len(_order_rows(dsql))
    published_before = len(publisher.published)
    # A caller without order-intake authorization (Cedar deny).
    as_caller(PM)
    vp.decision = "IMPLICIT_DENY"
    body = _revision_body(
        umbrella_id,
        external_id="ext-rev-unauth",
        item_value=200,
        agreement_id=AGREEMENT_ID,
        project_id=PROJECT_ID,
    )
    result = _post(body, key="key-rev-unauth")
    assert result["statusCode"] == 403
    error = _body(result)
    assert error["code"] == "403"
    assert error["reason"]
    assert len(_order_rows(dsql)) == orders_before
    assert _revision_rows(dsql) == []
    assert len(publisher.published) == published_before
    assert pm_client.calls == []

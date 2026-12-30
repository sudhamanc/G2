"""Unit tests for hierarchy retrieval and the project-management client seam
(task 3.6; design › Handlers and modules; product-ordering › Child orders
reference the agreement, parent order and project — "references are
retrievable on the order"; board m-4154).

Covers the retrieval surface task 3.3 left out of scope:

- ``GET /productOrder/{id}`` maps the typed ``order_classification``,
  ``parent_order_id`` and ``project_external_id`` columns to
  ``orderClassification``, ``parentOrderReference`` and ``projectReference``;
- ``fields=`` selection admits the three names and an unknown attribute is
  still a TMF 400;
- the async duplicate-natural-key response carries the same fields (it is
  rebuilt through the read mapping from the stored original order);
- ``deps.get_project_management_client`` / ``deps.set_project_management_client``
  are wired and consulted by ``validation.get_project_management_client``.
"""

from __future__ import annotations

import json
import uuid
from typing import Any

import pytest
from conftest import ACTIVE_VERSION_ID
from galaxy_common.testing import make_api_event
from galaxy_common.tmf import TmfApiError, TmfErrorKind
from product_ordering_principals import CPQ_M2M, ORDER_OPERATIONS

from product_ordering import accept, deps, project_client, router, validation

BASE = "/tmf-api/productOrderingManagement/v5"
COLLECTION = f"{BASE}/productOrder"
PROJECT_PATH = "/tmf-api/projectManagement/v5"

CUSTOMER_A = "cust-1"
AGREEMENT_ID = "agr-1"
PARENT_ID = "aaaaaaaa-0000-4000-8000-000000000001"
PROJECT_ID = "b1c2d3e4-0000-4000-8000-000000000001"


@pytest.fixture(autouse=True)
def _idempotency_table(moto_table: Any) -> Any:
    return moto_table


def _body(result: dict[str, Any]) -> Any:
    return json.loads(result["body"]) if result["body"] else None


def _seed_order(
    dsql: Any,
    *,
    state: str = "acknowledged",
    classification: str | None = None,
    parent_order_id: str | None = None,
    project_external_id: str | None = None,
    external_id: str | None = None,
    customer: str = CUSTOMER_A,
    agreement_id: str | None = AGREEMENT_ID,
    intake_path: str | None = "agreement",
) -> str:
    order_id = str(uuid.uuid4())
    payload: dict[str, Any] = {
        "@type": "ProductOrder",
        "relatedParty": [{"role": "customer", "partyOrPartyRole": {"id": customer}}],
    }
    if agreement_id is not None:
        payload["agreementReference"] = {"id": agreement_id}
    dsql.seed(
        "product_order",
        [
            {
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
        ],
    )
    return order_id


def _get(order_id: str, **query: Any) -> dict[str, Any]:
    query_string = "&".join(f"{key}={value}" for key, value in query.items())
    return router.handler(
        make_api_event(
            method="GET",
            path=f"{COLLECTION}/{order_id}",
            query_string=query_string,
        ),
        None,
    )


# ==========================================================================
# GET /productOrder/{id} — the hierarchy columns map to the resource
# ==========================================================================


def test_get_by_id_returns_hierarchy_fields(as_caller: Any, dsql: Any, vp: Any) -> None:
    as_caller(ORDER_OPERATIONS)
    order_id = _seed_order(
        dsql,
        classification="child",
        parent_order_id=PARENT_ID,
        project_external_id=PROJECT_ID,
    )
    result = _get(order_id)
    assert result["statusCode"] == 200
    body = _body(result)
    assert body["orderClassification"] == "child"
    assert body["parentOrderReference"] == {
        "id": PARENT_ID,
        "href": f"{COLLECTION}/{PARENT_ID}",
        "@type": "ProductOrderRef",
    }
    assert body["projectReference"] == {
        "id": PROJECT_ID,
        "href": f"{PROJECT_PATH}/customerProject/{PROJECT_ID}",
        "@type": "CustomerProjectRef",
    }


# ==========================================================================
# Async duplicate-natural-key response carries the hierarchy fields
# ==========================================================================


def _transactional_body(external_id: str) -> dict[str, Any]:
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


def test_async_duplicate_natural_key_response_carries_hierarchy_fields(
    dsql: Any, catalog: Any
) -> None:
    original_id = _seed_order(
        dsql,
        classification="child",
        parent_order_id=PARENT_ID,
        project_external_id=PROJECT_ID,
        external_id="ext-dup",
    )
    dsql._unique_violation_on = "INSERT INTO product_order "
    try:
        result = accept.accept_async(
            _transactional_body("ext-dup"),
            external_id_attribute="ext-dup",
            correlation_id="corr-dup",
        )
    finally:
        dsql._unique_violation_on = None
    assert result.outcome == "duplicate-natural-key"
    assert result.order_id == original_id
    assert result.response.status == 201
    resource = result.response.body
    assert resource["id"] == original_id
    assert resource["orderClassification"] == "child"
    assert resource["parentOrderReference"]["id"] == PARENT_ID
    assert resource["projectReference"]["id"] == PROJECT_ID


# ==========================================================================
# fields= selection — the three names are admitted; unknown still 400
# ==========================================================================


def test_fields_selection_returns_hierarchy_fields_and_unknown_still_400(
    as_caller: Any, dsql: Any, vp: Any
) -> None:
    as_caller(ORDER_OPERATIONS)
    order_id = _seed_order(
        dsql,
        classification="child",
        parent_order_id=PARENT_ID,
        project_external_id=PROJECT_ID,
    )
    result = _get(
        order_id,
        fields="orderClassification,parentOrderReference,projectReference",
    )
    assert result["statusCode"] == 200
    body = _body(result)
    assert set(body) == {
        "id",
        "href",
        "@type",
        "state",
        "orderClassification",
        "parentOrderReference",
        "projectReference",
    }
    assert body["orderClassification"] == "child"
    assert body["parentOrderReference"]["id"] == PARENT_ID
    assert body["projectReference"]["id"] == PROJECT_ID
    unknown = _get(order_id, fields="bogusHierarchyAttribute")
    assert unknown["statusCode"] == 400
    assert "bogusHierarchyAttribute" in _body(unknown)["message"]


# ==========================================================================
# deps seam — get/set_project_management_client wired, consulted by validation
# ==========================================================================


class _FakeProjectClient:
    """Records release-view reads; returns scripted views or raises."""

    def __init__(self) -> None:
        self.views: dict[str, dict[str, Any]] = {}
        self.calls: list[dict[str, Any]] = []

    def get_release_view(
        self, project_id: str, *, correlation_id: str = ""
    ) -> project_client.ProjectReleaseView:
        self.calls.append({"project_id": project_id, "correlation_id": correlation_id})
        payload = self.views.get(project_id)
        if payload is None:
            raise TmfApiError(
                TmfErrorKind.VALIDATION,
                reason="InvalidReference",
                message=f"project reference '{project_id}' does not exist",
            )
        return project_client.ProjectReleaseView.model_validate(payload)


def _project_view() -> dict[str, Any]:
    return {
        "customerProjectId": PROJECT_ID,
        "customerExternalId": CUSTOMER_A,
        "state": "active",
        "sites": [
            {
                "siteCode": "site-a",
                "releaseState": "released",
                "changePath": "inFlightChange",
            }
        ],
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


def _child_body(parent_id: str, *, external_id: str = "ext-child-1") -> dict[str, Any]:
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
        "relatedParty": [{"role": "customer", "partyOrPartyRole": {"id": CUSTOMER_A}}],
        "place": [{"code": "site-a"}],
        "agreementReference": {
            "id": AGREEMENT_ID,
            "href": f"/tmf-api/agreementManagement/v5/agreement/{AGREEMENT_ID}",
            "@type": "AgreementRef",
        },
        "parentOrderReference": {
            "id": parent_id,
            "href": f"{COLLECTION}/{parent_id}",
            "@type": "ProductOrderRef",
        },
        "projectReference": {
            "id": PROJECT_ID,
            "href": f"{PROJECT_PATH}/customerProject/{PROJECT_ID}",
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


def _post(
    body: dict[str, Any],
    *,
    key: str = "key-child-1",
    correlation: str = "corr-deps",
) -> dict[str, Any]:
    return router.handler(
        make_api_event(
            method="POST",
            path=COLLECTION,
            headers={"Idempotency-Key": key, "X-Correlation-Id": correlation},
            body=body,
        ),
        None,
    )


def test_deps_project_management_client_seam_is_wired_and_consulted_by_validation(
    as_caller: Any,
    dsql: Any,
    vp: Any,
    catalog: Any,
    publisher: Any,
    agreement_client: Any,
) -> None:
    as_caller(CPQ_M2M)
    setter = getattr(deps, "set_project_management_client", None)
    assert callable(setter), "deps.set_project_management_client seam is missing"
    client = _FakeProjectClient()
    client.views[PROJECT_ID] = _project_view()
    setter(client)
    # validation resolves the project-management client through deps (not its
    # lazy module fallback); set_project_management_client injects the fake.
    assert validation.get_project_management_client() is client
    assert deps.get_project_management_client() is client
    agreement_client.agreements[AGREEMENT_ID] = _agreement_payload()
    parent = _seed_order(dsql, state="acknowledged", classification="umbrella")
    result = _post(_child_body(parent), key="key-deps-child", correlation="corr-deps")
    assert result["statusCode"] == 201
    resource = _body(result)
    assert resource["orderClassification"] == "child"
    assert len(client.calls) == 1
    assert client.calls[0]["project_id"] == PROJECT_ID
    assert client.calls[0]["correlation_id"] == "corr-deps"
    # GET + fields= retrieve the hierarchy references stored by acceptance.
    child_id = resource["id"]
    fetched = _get(
        child_id,
        fields="orderClassification,parentOrderReference,projectReference",
    )
    assert fetched["statusCode"] == 200
    order = _body(fetched)
    assert order["orderClassification"] == "child"
    assert order["parentOrderReference"] == {
        "id": parent,
        "href": f"{COLLECTION}/{parent}",
        "@type": "ProductOrderRef",
    }
    assert order["projectReference"] == {
        "id": PROJECT_ID,
        "href": f"{PROJECT_PATH}/customerProject/{PROJECT_ID}",
        "@type": "CustomerProjectRef",
    }
    # reset() clears the injected seam (test isolation / production rebuild).
    deps.reset()
    assert deps.get_project_management_client() is not client

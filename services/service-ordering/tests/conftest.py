"""Test configuration for the service-ordering suite.

Sets the environment the handlers read at import (``GALAXY_AUTH_*``) and the
TM-05 testing-import marker, and provides the fakes every handler test needs:
a verified-caller injector (the JWT wiring itself is proven in py-common), a
fake policy client, the in-memory DSQL (``fakedb.FakeDSQL``), a fake hub
publisher, fake product-order and service-catalog clients and the
moto-backed idempotency/dedupe tables. No AWS anywhere.
"""

from __future__ import annotations

import os
from typing import Any

import pytest

os.environ.setdefault("GALAXY_ALLOW_TESTING_IMPORT", "1")
os.environ.setdefault(
    "GALAXY_AUTH_ISSUER", "https://cognito-idp.us-east-2.amazonaws.com/pool-test"
)
os.environ.setdefault("GALAXY_AUTH_AUDIENCE", "client-web,client-service-ordering-m2m")
os.environ.setdefault("GALAXY_VP_POLICY_STORE_ID", "store-test")
# Powertools needs a metrics namespace before the first add_metric
# serializes (the stack sets it in production).
os.environ.setdefault("POWERTOOLS_METRICS_NAMESPACE", "galaxy-test")

from fakedb import FakeDSQL, FakeDSQLProvider
from galaxy_common import auth as auth_module
from galaxy_common.auth import Caller
from galaxy_common.policy import IsAuthorizedResult
from principals import ADMIN, M2M, ORDER_OPERATIONS, PM  # noqa: F401  (re-exported)

from service_ordering import deps, m2m

#: A valid fulfillable service specification every fake test can reference.
FULFILLABLE_SPEC_ID = "5a1c2d3e-0000-4000-8000-000000000001"
#: A specification with no published fulfillment pattern (NOT_FULFILLABLE).
NON_FULFILLABLE_SPEC_ID = "5a1c2d3e-0000-4000-8000-000000000009"
#: A product specification version with an active decomposition rule.
ACTIVE_PSV_ID = "6b1c2d3e-0000-4000-8000-000000000001"
#: A product specification version with no active rule.
RULELESS_PSV_ID = "6b1c2d3e-0000-4000-8000-000000000003"
#: The rule version the fake evaluation stamps.
RULE_VERSION_ID = "8c1c2d3e-0000-4000-8000-000000000001"


class FakePolicyClient:
    """Records decisions; returns a scripted decision or raises."""

    def __init__(
        self, decision: str = "ALLOW", raises: Exception | None = None
    ) -> None:
        self.decision = decision
        self.raises = raises
        self.calls: list[dict[str, Any]] = []

    def is_authorized(
        self,
        *,
        policy_store_id: str,
        principal: dict[str, Any],
        action: dict[str, Any],
        resource: dict[str, Any],
        context: dict[str, Any],
        entities: list[dict[str, Any]] | None,
    ) -> IsAuthorizedResult:
        self.calls.append(
            {
                "policy_store_id": policy_store_id,
                "principal": principal,
                "action": action,
                "resource": resource,
                "context": context,
                "entities": entities,
            }
        )
        if self.raises is not None:
            raise self.raises
        return IsAuthorizedResult(decision=self.decision)


class FakePublisher:
    """Collects published envelopes; satisfies the ``Publisher`` protocol."""

    def __init__(self, raises: Exception | None = None) -> None:
        self.published: list[dict[str, Any]] = []
        self.raises = raises

    def publish(self, envelope: dict[str, Any]) -> None:
        if self.raises is not None:
            raise self.raises
        self.published.append(envelope)


def product_order(
    order_id: str,
    *,
    state: str = "acknowledged",
    items: list[dict[str, Any]] | None = None,
    places: list[dict[str, Any]] | None = None,
    order_relationship: list[dict[str, Any]] | None = None,
    **extra: Any,
) -> dict[str, Any]:
    """A product-ordering ``ProductOrder`` read shape (the fields the
    decomposition handler consumes — design D3/ADR-0015)."""
    resource: dict[str, Any] = {
        "id": order_id,
        "href": f"/tmf-api/productOrderingManagement/v5/productOrder/{order_id}",
        "@type": "ProductOrder",
        "state": state,
        "productOrderItem": items
        if items is not None
        else [
            {
                "id": "1",
                "action": "add",
                "product": {
                    "@type": "Product",
                    "productSpecification": {"id": ACTIVE_PSV_ID, "version": "1"},
                    "productCharacteristic": [
                        {"name": "bandwidthMbps", "valueType": "integer", "value": 500}
                    ],
                },
            }
        ],
        "place": places if places is not None else [{"id": "site-a", "name": "Site A"}],
    }
    if order_relationship is not None:
        resource["orderRelationship"] = order_relationship
    resource.update(extra)
    return resource


def evaluation_result(
    outcome: str = "MATCHED",
    *,
    results: list[dict[str, Any]] | None = None,
    psv_id: str = ACTIVE_PSV_ID,
) -> dict[str, Any]:
    """A service-catalog ``DecompositionEvaluationResult`` shape."""
    result: dict[str, Any] = {
        "productSpecificationVersionId": psv_id,
        "outcome": outcome,
        "results": results if results is not None else [],
    }
    if outcome == "MATCHED":
        result["ruleVersionId"] = RULE_VERSION_ID
        result["ruleVersionNumber"] = 1
    return result


def matched_results(
    spec_id: str = FULFILLABLE_SPEC_ID,
    *,
    role: str = "CFS",
    multiplicity: str = "perSite",
    sites: list[str] | None = None,
    characteristics: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """The standard MATCHED results: one per site (or one per-item)."""
    chars = characteristics if characteristics is not None else {"bandwidthMbps": 500}
    if multiplicity == "perSite":
        site_list = sites if sites is not None else ["site-a"]
        return [
            {
                "serviceSpecificationId": spec_id,
                "serviceRole": role,
                "multiplicity": multiplicity,
                "siteId": site,
                "characteristics": chars,
            }
            for site in site_list
        ]
    return [
        {
            "serviceSpecificationId": spec_id,
            "serviceRole": role,
            "multiplicity": multiplicity,
            "siteId": None,
            "characteristics": chars,
        }
    ]


class FakeProductOrderClient:
    """Scripted product-order reads: order id → resource, or the scripted
    exception (design §4 — the client's own 503/404 mapping is proven in the
    client's tests; the handler tests script outcomes). ``raises_for`` gives
    per-order control (one message transient, another healthy — the batch-
    isolation tests)."""

    def __init__(
        self,
        orders: dict[str, Any] | None = None,
        raises: Exception | None = None,
    ) -> None:
        self.orders: dict[str, Any] = orders or {}
        self.raises = raises
        self.raises_for: dict[str, Exception] = {}
        self.calls: list[str] = []

    def get_order(self, order_id: str) -> dict[str, Any]:
        self.calls.append(order_id)
        if self.raises is not None:
            raise self.raises
        if order_id in self.raises_for:
            raise self.raises_for[order_id]
        order = self.orders.get(order_id)
        if order is None:
            from galaxy_common.tmf import TmfApiError, TmfErrorKind

            raise TmfApiError(
                TmfErrorKind.NOT_FOUND,
                message=f"product order '{order_id}' does not exist",
            )
        return order


class FakeServiceCatalogClient:
    """Scripted evaluation + specification reads (design §4)."""

    def __init__(
        self,
        evaluations: dict[str, Any] | None = None,
        specifications: dict[str, Any] | None = None,
        raises: Exception | None = None,
    ) -> None:
        self.evaluations: dict[str, Any] = evaluations or {}
        self.specifications: dict[str, Any] = specifications or {
            FULFILLABLE_SPEC_ID: {
                "id": FULFILLABLE_SPEC_ID,
                "name": "CFS_SDWAN_SITE",
                "lifecycleStatus": "active",
                "fulfillable": True,
            },
            NON_FULFILLABLE_SPEC_ID: {
                "id": NON_FULFILLABLE_SPEC_ID,
                "name": "CFS_NO_PATTERN",
                "lifecycleStatus": "active",
                "fulfillable": False,
            },
        }
        self.raises = raises
        self.evaluation_calls: list[str] = []
        self.spec_calls: list[str] = []
        #: The ``sites`` each evaluation call received (m-0437 regression:
        #: proves the place entry's ``code`` reaches the catalog as the id).
        self.site_calls: list[list[dict[str, Any]]] = []

    def evaluate(
        self,
        *,
        product_specification_version_id: str,
        characteristics: dict[str, Any],
        sites: list[dict[str, Any]],
    ) -> dict[str, Any]:
        self.evaluation_calls.append(product_specification_version_id)
        self.site_calls.append(sites)
        if self.raises is not None:
            raise self.raises
        result = self.evaluations.get(product_specification_version_id)
        if result is None:
            # The default: an active rule matching every item.
            return evaluation_result("MATCHED", results=matched_results())
        return result

    def get_specification(self, specification_id: str) -> dict[str, Any]:
        self.spec_calls.append(specification_id)
        if self.raises is not None:
            raise self.raises
        spec = self.specifications.get(specification_id)
        if spec is None:
            from galaxy_common.tmf import TmfApiError, TmfErrorKind

            raise TmfApiError(
                TmfErrorKind.NOT_FOUND,
                message=f"service specification '{specification_id}' does not exist",
            )
        return spec


@pytest.fixture(autouse=True)
def _reset_deps() -> Any:
    deps.reset()
    m2m.reset_token_cache()
    yield
    deps.reset()
    m2m.reset_token_cache()


@pytest.fixture
def as_caller(monkeypatch: pytest.MonkeyPatch) -> Any:
    """Inject a verified caller, bypassing JWT (the auth wiring is proven in
    py-common's test_auth/test_handler; here we test handler logic)."""

    def _set(caller: Caller | None) -> None:
        def fake_authenticate(event: Any, config: Any) -> Caller | None:
            if caller is not None:
                auth_module._current_caller.set(caller)
            return caller

        monkeypatch.setattr("galaxy_common.handler.authenticate", fake_authenticate)

    return _set


@pytest.fixture
def vp() -> FakePolicyClient:
    client = FakePolicyClient()
    deps.set_vp_client(client)
    return client


@pytest.fixture
def dsql() -> FakeDSQL:
    conn = FakeDSQL()
    deps.set_provider(FakeDSQLProvider(conn))
    return conn


@pytest.fixture
def publisher() -> FakePublisher:
    client = FakePublisher()
    deps.set_publisher(client)
    return client


@pytest.fixture
def product_orders() -> FakeProductOrderClient:
    client = FakeProductOrderClient()
    deps.set_product_order_client(client)
    return client


@pytest.fixture
def catalog() -> FakeServiceCatalogClient:
    client = FakeServiceCatalogClient()
    deps.set_service_catalog_client(client)
    return client


@pytest.fixture(scope="session")
def _moto_aws() -> Any:
    """One moto backend for the whole suite (a fresh ``mock_aws`` context per
    test costs ~50ms and dominated command-test runtime)."""
    from moto import mock_aws

    with mock_aws():
        yield


@pytest.fixture
def moto_table(_moto_aws: Any, monkeypatch: pytest.MonkeyPatch) -> Any:
    """A moto-backed idempotency table for full-handler command tests. The
    moto backend is session-scoped; the table is recreated per test (~1ms) so
    each test starts empty."""
    import boto3

    monkeypatch.setenv("IDEMPOTENCY_TABLE_NAME", "galaxy-idempotency-test")
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-2")
    monkeypatch.setenv("POWERTOOLS_SERVICE_NAME", "galaxy-service-ordering-test")
    client = boto3.client("dynamodb", region_name="us-east-2")
    try:
        client.delete_table(TableName="galaxy-idempotency-test")
    except client.exceptions.ResourceNotFoundException:
        pass
    client.create_table(
        TableName="galaxy-idempotency-test",
        KeySchema=[{"AttributeName": "id", "KeyType": "HASH"}],
        AttributeDefinitions=[{"AttributeName": "id", "AttributeType": "S"}],
        BillingMode="PAY_PER_REQUEST",
    )
    yield "galaxy-idempotency-test"


@pytest.fixture
def moto_dedupe(_moto_aws: Any, monkeypatch: pytest.MonkeyPatch) -> Any:
    """A moto-backed event-dedupe table for the consumer tests (design §6).
    Reuses the session moto backend; the table is recreated per test."""
    import boto3

    monkeypatch.setenv("GALAXY_DEDUPE_TABLE", "galaxy-event-dedupe-test")
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-2")
    client = boto3.client("dynamodb", region_name="us-east-2")
    try:
        client.delete_table(TableName="galaxy-event-dedupe-test")
    except client.exceptions.ResourceNotFoundException:
        pass
    client.create_table(
        TableName="galaxy-event-dedupe-test",
        KeySchema=[{"AttributeName": "consumer_event_id", "KeyType": "HASH"}],
        AttributeDefinitions=[
            {"AttributeName": "consumer_event_id", "AttributeType": "S"}
        ],
        BillingMode="PAY_PER_REQUEST",
    )
    yield "galaxy-event-dedupe-test"

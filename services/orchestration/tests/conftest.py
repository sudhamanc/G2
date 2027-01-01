"""Test configuration for the orchestration suite.

Sets the environment the handlers read at import (``GALAXY_AUTH_*``) and the
TM-05 testing-import marker, and provides the fakes every handler test needs:
a verified-caller injector (the JWT wiring itself is proven in py-common), a
fake policy client, the in-memory DSQL (``fakedb.FakeDSQL``), a fake hub
publisher, fake upstream (service-ordering) and catalog (service-catalog)
clients, a fake Lambda client (control callbacks + re-invoke) and the
moto-backed idempotency table. No AWS anywhere.
"""

from __future__ import annotations

import os
from typing import Any

import pytest

os.environ.setdefault("GALAXY_ALLOW_TESTING_IMPORT", "1")
os.environ.setdefault(
    "GALAXY_AUTH_ISSUER", "https://cognito-idp.us-east-2.amazonaws.com/pool-test"
)
os.environ.setdefault("GALAXY_AUTH_AUDIENCE", "client-web")
os.environ.setdefault("GALAXY_VP_POLICY_STORE_ID", "store-test")
os.environ.setdefault(
    "GALAXY_PLAN_ITEM_FUNCTION_ARN",
    "arn:aws:lambda:us-east-2:123456789012:function:galaxy-dev-orchestration-plan-item:live",
)
# Powertools needs a metrics namespace before the first add_metric
# serializes (the stack sets it in production).
os.environ.setdefault("POWERTOOLS_METRICS_NAMESPACE", "galaxy-test")

from galaxy_common import auth as auth_module
from galaxy_common.auth import Caller
from galaxy_common.policy import IsAuthorizedResult
from orchestration import deps, m2m

from .fakedb import FakeDSQL, FakeDSQLProvider
from .principals import ADMIN, M2M, ORDER_OPERATIONS, PM  # noqa: F401  (re-exported)

PLAN_ID = "f1e2d3c4-0000-4000-8000-000000000001"
ITEM_ID = "9a8b7c6d-0000-4000-8000-00000000000a"
TASK_ID = "c3d4e5f6-0000-4000-8000-00000000000d"
SERVICE_ORDER_ID = "b1c2d3e4-0000-4000-8000-000000000001"
PRODUCT_ORDER_ID = "a1b2c3d4-0000-4000-8000-000000000001"
SERVICE_ORDER_ITEM_ID = "soi-1"
SPEC_ID = "5a1c2d3e-0000-4000-8000-000000000001"
PATTERN_ID = "7f1c2d3e-0000-4000-8000-000000000001"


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


class FakeLambdaClient:
    """Records control callbacks and re-invoke calls."""

    def __init__(self, raises: Exception | None = None) -> None:
        self.callbacks: list[dict[str, Any]] = []
        self.invokes: list[dict[str, Any]] = []
        self.raises = raises

    def send_durable_execution_callback_success(
        self, *, CallbackId: str, Result: bytes
    ) -> dict[str, Any]:
        if self.raises is not None:
            raise self.raises
        self.callbacks.append({"CallbackId": CallbackId, "Result": Result})
        return {}

    def invoke(self, **kwargs: Any) -> dict[str, Any]:
        if self.raises is not None:
            raise self.raises
        self.invokes.append(kwargs)
        return {"StatusCode": 202}


class FakeUpstreamClient:
    """Scripted service-order reads (the event is a trigger, not a data
    source — ADR-0015) + a recorded fulfillment-report path."""

    def __init__(
        self, orders: dict[str, Any] | None = None, raises: Exception | None = None
    ) -> None:
        self.orders: dict[str, Any] = orders or {}
        self.raises = raises
        self.calls: list[str] = []
        #: Recorded ``(order_id, signal, items, idempotency_key)`` reports.
        self.reports: list[tuple[str, str, Any, str]] = []
        #: A status code to force on the next report (409 → ReportRejected).
        self.report_status: int | None = None

    def get_service_order(self, service_order_id: str) -> dict[str, Any]:
        self.calls.append(service_order_id)
        if self.raises is not None:
            raise self.raises
        order = self.orders.get(service_order_id)
        if order is None:
            from galaxy_common.tmf import TmfApiError, TmfErrorKind

            raise TmfApiError(
                TmfErrorKind.NOT_FOUND,
                message=f"service order '{service_order_id}' does not exist",
            )
        return order

    def report_fulfillment_status(
        self,
        order_id: str,
        *,
        signal: str,
        items: list[dict[str, Any]] | None = None,
        idempotency_key: str,
    ) -> None:
        from orchestration.upstream_client import ReportRejected

        if self.report_status is not None:
            status = self.report_status
            self.report_status = None
            if status == 409:
                raise ReportRejected(f"forced 409 for {signal}")
            if status == 404:
                from galaxy_common.tmf import TmfApiError, TmfErrorKind

                raise TmfApiError(TmfErrorKind.NOT_FOUND, message="gone")
        self.reports.append((order_id, signal, items, idempotency_key))


class FakeProductOrderingClient:
    """Scripted product-order reads (the revision branch resolves the
    supplements reference) + a recorded fulfillment-report path."""

    def __init__(self, orders: dict[str, Any] | None = None) -> None:
        self.orders: dict[str, Any] = orders or {}
        self.calls: list[str] = []
        self.reports: list[tuple[str, str, Any, str]] = []
        self.report_status: int | None = None

    def get_product_order(self, product_order_id: str) -> dict[str, Any]:
        self.calls.append(product_order_id)
        order = self.orders.get(product_order_id)
        if order is None:
            from galaxy_common.tmf import TmfApiError, TmfErrorKind

            raise TmfApiError(
                TmfErrorKind.NOT_FOUND,
                message=f"product order '{product_order_id}' does not exist",
            )
        return order

    def report_fulfillment_status(
        self,
        order_id: str,
        *,
        signal: str,
        items: list[dict[str, Any]] | None = None,
        idempotency_key: str,
    ) -> None:
        from orchestration.upstream_client import ReportRejected

        if self.report_status is not None:
            status = self.report_status
            self.report_status = None
            if status == 409:
                raise ReportRejected(f"forced 409 for {signal}")
        self.reports.append((order_id, signal, items, idempotency_key))


class FakeDedupeTable:
    """The raw-value DynamoDB table surface the conditional-claim pattern
    uses (``put_item`` with a ConditionExpression, ``delete_item``)."""

    def __init__(self) -> None:
        self.items: dict[str, dict[str, Any]] = {}
        self.raises_on_put: Exception | None = None

    def put_item(self, *, Item: dict[str, Any], ConditionExpression: str) -> None:
        from botocore.exceptions import ClientError

        if self.raises_on_put is not None:
            raise self.raises_on_put
        key = str(Item["consumer_event_id"])
        if "attribute_not_exists" in ConditionExpression and key in self.items:
            response = {"Error": {"Code": "ConditionalCheckFailedException"}}
            raise ClientError(response, "PutItem")
        self.items[key] = Item

    def delete_item(self, *, Key: dict[str, Any]) -> None:
        self.items.pop(str(Key["consumer_event_id"]), None)


class FakeDedupeClient:
    """The DynamoDB **resource** stand-in (``.Table(name)`` → table)."""

    def __init__(self, table: FakeDedupeTable | None = None) -> None:
        self._table = table or FakeDedupeTable()

    def Table(self, name: str) -> FakeDedupeTable:
        return self._table


class FakeCatalogClient:
    """Scripted pattern resolution: spec id → ResolvedPattern."""

    def __init__(self) -> None:
        self.patterns: dict[str, Any] = {}
        self.spec_refs: dict[str, str | None] = {}
        self.spec_calls: list[str] = []
        self.pattern_calls: list[str] = []

    def resolve_published_pattern(self, spec_id: str) -> Any:
        self.spec_calls.append(spec_id)
        pattern_id = self.spec_refs.get(spec_id)
        if pattern_id is None:
            from galaxy_common.tmf import TmfApiError, TmfErrorKind

            raise TmfApiError(
                TmfErrorKind.STATE_CONFLICT,
                message=f"service specification '{spec_id}' has no attached "
                "fulfillment pattern",
            )
        pattern = self.patterns.get(pattern_id)
        if pattern is None:
            from galaxy_common.tmf import TmfApiError, TmfErrorKind

            raise TmfApiError(
                TmfErrorKind.NOT_FOUND,
                message=f"fulfillment pattern '{pattern_id}' does not exist",
            )
        self.pattern_calls.append(pattern_id)
        return pattern

    def get_pattern(self, pattern_id: str) -> dict[str, Any]:
        """The raw pattern resource (the plan-item ``load-context`` resolves
        the stamped version by id): ``{version, lifecycleStatus, dslVersion,
        steps}``."""
        pattern = self.patterns.get(pattern_id)
        if pattern is None:
            from galaxy_common.tmf import TmfApiError, TmfErrorKind

            raise TmfApiError(
                TmfErrorKind.NOT_FOUND,
                message=f"fulfillment pattern '{pattern_id}' does not exist",
            )
        document = getattr(pattern, "document", {}) or {}
        return {
            "version": getattr(pattern, "version", 1),
            "lifecycleStatus": getattr(pattern, "lifecycle_status", "published"),
            "dslVersion": document.get("dslVersion", "1.0"),
            "steps": document.get("steps", []),
        }


def service_order(
    *,
    service_order_id: str = SERVICE_ORDER_ID,
    product_order_id: str = PRODUCT_ORDER_ID,
    items: list[dict[str, Any]] | None = None,
    requested_completion_date: str | None = None,
    **extra: Any,
) -> dict[str, Any]:
    """A service-ordering ``ServiceOrder`` read shape (the fields the plan
    builder consumes)."""
    order: dict[str, Any] = {
        "id": service_order_id,
        "href": f"/tmf-api/serviceOrderingManagement/v5/serviceOrder/{service_order_id}",
        "@type": "ServiceOrder",
        "state": "acknowledged",
        "relatedEntity": [
            {
                "role": "productOrder",
                "@type": "ProductOrderRef",
                "id": product_order_id,
            }
        ],
        "serviceOrderItem": items if items is not None else [service_order_item()],
    }
    if requested_completion_date is not None:
        order["requestedCompletionDate"] = requested_completion_date
    order.update(extra)
    return order


def service_order_item(
    *,
    item_id: str = SERVICE_ORDER_ITEM_ID,
    spec_id: str = SPEC_ID,
    sites: list[str] | None = None,
    places: list[dict[str, Any]] | None = None,
    characteristics: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """One ``serviceOrderItem`` (the shape service-ordering serves).

    ``places`` expresses raw ``service.place`` entries verbatim (for example
    ``{"id": ...}`` and ``{"code": ...}`` entries naming one site); when it is
    omitted the shorthand ``sites`` builds ``{"id": site}`` entries as before.
    """
    service: dict[str, Any] = {
        "@type": "Service",
        "serviceSpecification": {"id": spec_id, "@type": "ServiceSpecificationRef"},
    }
    if places is not None:
        service["place"] = places
    elif sites is not None:
        service["place"] = [
            {"id": site, "@type": "GeographicSiteRef"} for site in sites
        ]
    if characteristics:
        service["serviceCharacteristic"] = [
            {"name": name, "value": value} for name, value in characteristics.items()
        ]
    return {"id": item_id, "action": "add", "state": "acknowledged", "service": service}


def resolved_pattern(
    *,
    pattern_id: str = PATTERN_ID,
    version: int = 1,
    steps: list[dict[str, Any]] | None = None,
    lifecycle_status: str = "published",
) -> Any:
    """The ``ResolvedPattern`` the fake catalog client returns."""
    from orchestration.catalog_client import ResolvedPattern

    document = {
        "dslVersion": "1.0",
        "steps": steps if steps is not None else default_steps(),
    }
    return ResolvedPattern(
        pattern_id=pattern_id,
        version=version,
        document=document,
        lifecycle_status=lifecycle_status,
    )


def default_steps() -> list[dict[str, Any]]:
    """Three dependent steps (one PONR-flagged, one named milestone) — the
    design › Test design hooks seed shape."""
    retry = {
        "maxAttempts": 3,
        "initialInterval": "PT30S",
        "backoffCoefficient": 2.0,
        "maxInterval": "PT15M",
    }
    return [
        {
            "id": "design-connectivity",
            "kind": "callSystem",
            "system": "oso",
            "operation": "createDesign",
            "completionMode": "callback",
            "dependsOn": [],
            "retryPolicy": retry,
            "timeout": "P10D",
            "ponr": False,
        },
        {
            "id": "activate-security",
            "name": "Service live",
            "kind": "callSystem",
            "system": "cosmos",
            "operation": "activateService",
            "completionMode": "callback",
            "dependsOn": ["design-connectivity"],
            "retryPolicy": retry,
            "timeout": "P10D",
            "ponr": True,
        },
        {
            "id": "start-billing",
            "kind": "callSystem",
            "system": "nrm",
            "operation": "startCharging",
            "completionMode": "sync",
            "dependsOn": ["activate-security"],
            "retryPolicy": retry,
            "timeout": "P3D",
            "ponr": False,
        },
    ]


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
def upstream() -> FakeUpstreamClient:
    client = FakeUpstreamClient()
    deps.set_upstream_client(client)
    return client


@pytest.fixture
def product_ordering() -> FakeProductOrderingClient:
    client = FakeProductOrderingClient()
    deps.set_product_ordering_client(client)
    return client


@pytest.fixture
def dedupe() -> FakeDedupeTable:
    table = FakeDedupeTable()
    deps.set_dedupe_client(FakeDedupeClient(table))
    return table


@pytest.fixture
def catalog() -> FakeCatalogClient:
    client = FakeCatalogClient()
    deps.set_catalog_client(client)
    return client


@pytest.fixture
def lambda_client() -> FakeLambdaClient:
    client = FakeLambdaClient()
    deps.set_lambda_client(client)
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
    monkeypatch.setenv("POWERTOOLS_SERVICE_NAME", "galaxy-orchestration-test")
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


# --------------------------------------------------------------------------
# Seed helpers (the projections the read surface serves)
# --------------------------------------------------------------------------


def seed_plan(
    conn: FakeDSQL,
    *,
    plan_id: str = PLAN_ID,
    service_order_id: str = SERVICE_ORDER_ID,
    product_order_id: str = PRODUCT_ORDER_ID,
    state: str = "active",
    generation: int = 1,
    jeopardy: bool = False,
    cancellation_ref: str | None = None,
    last_applied_revision_ref: str | None = None,
) -> None:
    conn.seed(
        "orchestration_plan",
        [
            {
                "id": plan_id,
                "service_order_id": service_order_id,
                "product_order_id": product_order_id,
                "state": state,
                "generation": generation,
                "jeopardy": jeopardy,
                "hold_reason": None,
                "cancellation_ref": cancellation_ref,
                "last_applied_revision_ref": last_applied_revision_ref,
                "created_at": "2026-12-11T08:00:00+00:00",
                "updated_at": "2026-12-11T08:00:00+00:00",
            }
        ],
    )


def seed_item(
    conn: FakeDSQL,
    *,
    item_id: str = ITEM_ID,
    plan_id: str = PLAN_ID,
    service_order_id: str = SERVICE_ORDER_ID,
    product_order_id: str = PRODUCT_ORDER_ID,
    service_order_item_id: str = SERVICE_ORDER_ITEM_ID,
    state: str = "pending",
    depends_on: list[str] | None = None,
    ponr: bool = False,
    past_ponr: bool = False,
    jeopardy: bool = False,
    attempt: int = 1,
    execution_generation: int = 1,
    callback_id: str | None = None,
    step_id: str = "design-connectivity",
    step_name: str | None = None,
    site_id: str | None = None,
    input_fingerprint: str | None = None,
    pattern_id: str = PATTERN_ID,
    pattern_version: int = 1,
    last_error: str | None = None,
    resume_state: dict[str, Any] | None = None,
    due_date: str | None = None,
    execution_arn: str | None = None,
    execution_name: str | None = None,
) -> None:
    conn.seed(
        "orchestration_plan_item",
        [
            {
                "id": item_id,
                "plan_id": plan_id,
                "service_order_id": service_order_id,
                "product_order_id": product_order_id,
                "service_order_item_id": service_order_item_id,
                "pattern_id": pattern_id,
                "pattern_version": pattern_version,
                "step_id": step_id,
                "step_name": step_name,
                "site_id": site_id,
                "input_fingerprint": input_fingerprint,
                "depends_on": depends_on if depends_on is not None else [],
                "state": state,
                "ponr": ponr,
                "past_ponr": past_ponr,
                "attempt": attempt,
                "execution_generation": execution_generation,
                "started_execution_generation": None,
                "started_attempt": None,
                "execution_arn": execution_arn,
                "execution_name": execution_name,
                "callback_id": callback_id,
                "external_refs": {},
                "jeopardy": jeopardy,
                "jeopardy_raised_at": None,
                "due_date": due_date,
                "resume_state": resume_state,
                "last_error": last_error,
                "state_changed_at": "2026-12-11T08:00:00+00:00",
                "created_at": "2026-12-11T08:00:00+00:00",
                "updated_at": "2026-12-11T08:00:00+00:00",
            }
        ],
    )


def seed_fallout_task(
    conn: FakeDSQL,
    *,
    task_id: str = TASK_ID,
    plan_id: str = PLAN_ID,
    item_id: str = ITEM_ID,
    product_order_id: str = PRODUCT_ORDER_ID,
    service_order_id: str = SERVICE_ORDER_ID,
    state: str = "open",
    failure_reason: str = "polling exhausted",
    failure_code: str | None = "poll-timeout",
    attempts: int = 3,
    last_action: str | None = None,
) -> None:
    conn.seed(
        "orchestration_fallout_task",
        [
            {
                "id": task_id,
                "plan_id": plan_id,
                "item_id": item_id,
                "product_order_id": product_order_id,
                "service_order_id": service_order_id,
                "state": state,
                "failure_reason": failure_reason,
                "failure_code": failure_code,
                "attempts": attempts,
                "payload": {},
                "last_action": last_action,
                "action_comment": None,
                "resolved_at": None,
                "created_at": "2026-12-11T08:00:00+00:00",
                "updated_at": "2026-12-11T08:00:00+00:00",
            }
        ],
    )


def seed_order_status(
    conn: FakeDSQL,
    *,
    product_order_id: str = PRODUCT_ORDER_ID,
    service_order_id: str = SERVICE_ORDER_ID,
    plan_id: str = PLAN_ID,
    state: str = "active",
    jeopardy: bool = False,
    items_total: int = 3,
    items_completed: int = 1,
    items_running: int = 1,
    items_pending: int = 1,
    items_failed: int = 0,
    last_signal: str | None = "firstActivity",
) -> None:
    conn.seed(
        "orchestration_order_status",
        [
            {
                "product_order_id": product_order_id,
                "service_order_id": service_order_id,
                "plan_id": plan_id,
                "state": state,
                "jeopardy": jeopardy,
                "items_total": items_total,
                "items_completed": items_completed,
                "items_running": items_running,
                "items_pending": items_pending,
                "items_failed": items_failed,
                "last_signal": last_signal,
                "last_reported_at": None,
                "updated_at": "2026-12-11T09:00:00+00:00",
            }
        ],
    )

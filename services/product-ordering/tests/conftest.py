"""Test configuration for the product-ordering suite.

Sets the environment the handlers read at import (``GALAXY_AUTH_*``) and the
TM-05 testing-import marker, and provides the fakes every handler test needs:
a verified-caller injector (the JWT wiring itself is proven in py-common), a
fake policy client, the in-memory DSQL (``fakedb.FakeDSQL``), a fake hub
publisher, a fake catalog client and the moto-backed idempotency table. No
AWS anywhere.
"""

from __future__ import annotations

import os
from typing import Any

import pytest

os.environ.setdefault("GALAXY_ALLOW_TESTING_IMPORT", "1")
os.environ.setdefault(
    "GALAXY_AUTH_ISSUER", "https://cognito-idp.us-east-2.amazonaws.com/pool-test"
)
os.environ.setdefault("GALAXY_AUTH_AUDIENCE", "client-web,client-cpq-simulator-m2m")
os.environ.setdefault("GALAXY_VP_POLICY_STORE_ID", "store-test")
# Powertools needs a metrics namespace before the first add_metric
# serializes (the stack sets it in production).
os.environ.setdefault("POWERTOOLS_METRICS_NAMESPACE", "galaxy-test")

from galaxy_common import auth as auth_module
from galaxy_common.auth import Caller
from galaxy_common.policy import IsAuthorizedResult
from product_ordering_fakedb import FakeDSQL, FakeDSQLProvider
from product_ordering_principals import ADMIN, CPQ_M2M, M2M, ORDER_OPERATIONS, PM  # noqa: F401  (re-exported)

from product_ordering import catalog_client, deps, m2m

#: A valid active version every fake-catalog test can reference.
ACTIVE_VERSION_ID = "6b1c2d3e-0000-4000-8000-000000000001"


def active_version() -> catalog_client.ProductSpecVersion:
    """The standard active version with one integer characteristic."""
    return catalog_client.ProductSpecVersion(
        id=ACTIVE_VERSION_ID,
        version="1",
        lifecycle_status="active",
        characteristics=(
            {
                "name": "bandwidthMbps",
                "valueType": "integer",
                "required": True,
                "cardinality": {"min": 1, "max": 1},
                "constraints": {"minValue": 10, "maxValue": 1000},
            },
        ),
    )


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


class FakeAgreementClient:
    """Scripted agreement reads: id → TMF651 payload, or the scripted
    exception. An unknown id raises the hub's ``target-4xx`` verdict (the D13
    400 path) — the accept tests drive every verification outcome."""

    def __init__(self) -> None:
        self.agreements: dict[str, dict[str, Any]] = {}
        self.raises: Exception | None = None
        self.calls: list[dict[str, Any]] = []

    def read(
        self, *, agreement_id: str, idempotency_key: str, correlation_id: str
    ) -> Any:
        self.calls.append(
            {
                "agreement_id": agreement_id,
                "idempotency_key": idempotency_key,
                "correlation_id": correlation_id,
            }
        )
        if self.raises is not None:
            raise self.raises
        payload = self.agreements.get(agreement_id)
        if payload is None:
            from galaxy_common.tmf import TmfApiError, TmfErrorKind

            raise TmfApiError(
                TmfErrorKind.VALIDATION,
                reason="AgreementVerificationFailed",
                message=(
                    f"Agreement '{agreement_id}' referenced by the order was "
                    "rejected by the agreement system"
                ),
            )
        from product_ordering.agreement import Agreement

        return Agreement.model_validate(payload)


class FakeCatalogClient:
    """Scripted catalog reads: version id → view, or the scripted exception."""

    def __init__(
        self,
        versions: dict[str, Any] | None = None,
        raises: Exception | None = None,
    ) -> None:
        self.versions: dict[str, Any] = versions or {
            ACTIVE_VERSION_ID: active_version()
        }
        self.raises = raises
        self.calls: list[str] = []

    def get_version(self, version_id: str) -> catalog_client.ProductSpecVersion:
        self.calls.append(version_id)
        if self.raises is not None:
            raise self.raises
        view = self.versions.get(version_id)
        if view is None:
            from galaxy_common.tmf import TmfApiError, TmfErrorKind

            raise TmfApiError(
                TmfErrorKind.VALIDATION,
                reason="InvalidInput",
                message=(
                    f"product specification version '{version_id}' does not "
                    "exist in the published catalog"
                ),
            )
        return view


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
def catalog() -> FakeCatalogClient:
    client = FakeCatalogClient()
    deps.set_catalog_client(client)
    return client


@pytest.fixture
def agreement_client() -> FakeAgreementClient:
    client = FakeAgreementClient()
    deps.set_agreement_client(client)
    return client


class FakeInstalledBaseClient:
    """The installed-base read client fake (add-installed-base-read-and-
    adopt): scripts the entry's state and records the reads."""

    def __init__(self, *, state: str = "active", entry_id: str = "ib-1") -> None:
        self.state = state
        self.entry_id = entry_id
        self.reads: list[dict[str, Any]] = []

    def read_by_id(
        self,
        *,
        entry_id: str,
        inventory_type: str,
        item_label: str,
        correlation_id: str,
    ) -> tuple[Any, str | None]:
        from product_ordering.installed_base import InstalledBaseEntry

        self.reads.append(
            {
                "entry_id": entry_id,
                "inventory_type": inventory_type,
                "item_label": item_label,
            }
        )
        if self.state == "missing":
            from galaxy_common.tmf import TmfApiError, TmfErrorKind

            raise TmfApiError(
                TmfErrorKind.VALIDATION,
                reason="InstalledBaseValidationFailed",
                message=(
                    f"{item_label} references installed-base entry "
                    f"'{entry_id}' which does not exist in the installed base"
                ),
            )
        if self.state == "unavailable":
            from galaxy_common.tmf import TmfApiError, TmfErrorKind

            raise TmfApiError(
                TmfErrorKind.DOWNSTREAM_UNAVAILABLE,
                reason="InstalledBaseUnavailable",
                message="Installed base unavailable: the read failed",
            )
        entry = InstalledBaseEntry(
            id=entry_id,
            sourceSystem="inventory-simulator",
            readAt="2026-12-14T09:00:00+00:00",
        )
        return entry, self.state


@pytest.fixture
def installed_base() -> FakeInstalledBaseClient:
    client = FakeInstalledBaseClient()
    deps.set_installed_base_client(client)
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
    monkeypatch.setenv("POWERTOOLS_SERVICE_NAME", "galaxy-product-ordering-test")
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

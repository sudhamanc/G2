"""Test configuration for the project-management suite.

Sets the environment the handlers read at import (``GALAXY_AUTH_*``) and the
TM-05 testing-import marker, and provides the fakes every handler test needs:
a verified-caller injector (the JWT wiring itself is proven in py-common), a
fake policy client evaluating the project-management Cedar policy set, the
in-memory DSQL (``fakedb.FakeDSQL``) seeded with the PM→customer assignment,
a fake hub publisher, a fake product-order client, a fake party-account
resolution client, a fake event-dedupe table and the moto-backed idempotency
table. No AWS anywhere.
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
# The consumer's dedupe table (consumer.py fails fast at import when it is
# missing — S-3); the fake table in the tests is keyed by this name.
os.environ.setdefault("EVENT_DEDUPE_TABLE_NAME", "galaxy-event-dedupe")
# Powertools needs a metrics namespace before the first add_metric
# serializes (the stack sets it in production).
os.environ.setdefault("POWERTOOLS_METRICS_NAMESPACE", "galaxy-test")

from fakedb import FakeDSQL, FakeDSQLProvider
from galaxy_common import auth as auth_module
from galaxy_common.auth import Caller
from galaxy_common.policy import IsAuthorizedResult

from project_management import deps, m2m

#: The standard principals the handler tests inject.
ADMIN = Caller(kind="user", subject="user-admin", roles=("admin",))
PM = Caller(kind="user", subject="user-pm", roles=("customerProjectManager",))
ORDER_OPERATIONS = Caller(kind="user", subject="user-ops", roles=("orderOperations",))
M2M = Caller(kind="client", subject="client-project-management-m2m", roles=())

#: The customer the PM fixture is assigned to (the delivered assignment).
ASSIGNED_CUSTOMER = "c-1"
#: The customer the PM is NOT assigned to.
UNASSIGNED_CUSTOMER = "c-2"


class FakePolicyClient:
    """Records decisions; returns a scripted decision or raises.

    With the default ``decision="ALLOW"`` the fake evaluates the **policy
    semantics** of the delivered Cedar policy set (design §5) at unit level —
    the real-Cedar verification is the test stage (the m-0015 lesson). A
    scripted ``decision`` (or ``raises``) overrides the evaluation.
    """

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
        if self.decision != "ALLOW":
            return IsAuthorizedResult(decision=self.decision)
        return IsAuthorizedResult(
            decision=self._evaluate(principal, action, resource, context, entities)
        )

    @staticmethod
    def _roles(entities: list[dict[str, Any]] | None) -> set[str]:
        if not entities:
            return set()
        attributes = entities[0].get("attributes") or {}
        roles = attributes.get("roles") or {}
        return {
            str(entry.get("string"))
            for entry in roles.get("set", [])
            if isinstance(entry, dict)
        }

    def _evaluate(
        self,
        principal: dict[str, Any],
        action: dict[str, Any],
        resource: dict[str, Any],
        context: dict[str, Any],
        entities: list[dict[str, Any]] | None,
    ) -> str:
        """The unit-level stand-in for the Cedar policy set (design §5)."""
        kind = principal.get("entityType")
        roles = self._roles(entities)
        action_id = action.get("actionId")
        resource_type = resource.get("entityType")

        if action_id == "readProjectData":
            # The named-Client permit: Client principals pass — the exact
            # client-id pin is verified with real Cedar in the test stage.
            if kind == "Client":
                return "ALLOW"
            if "admin" in roles:
                return "ALLOW"
            # add-pm-assignment-and-checklists: the unassigned queue is the
            # shared claim pool — PM / PGM / admin may read it (the
            # ``UnassignedQueue`` resource type, ADR-0024 decision 5).
            if resource_type == "UnassignedQueue":
                if roles & {"customerProjectManager", "programManager"}:
                    return "ALLOW"
                return "IMPLICIT_DENY"
            if "customerProjectManager" not in roles:
                return "IMPLICIT_DENY"
            if resource_type == "ProjectCollection":
                # PM may read the collections — the handler row-filters.
                return "ALLOW"
            if resource_type == "ProjectRecord":
                assigned = self._context_set(context, "assignedCustomers")
                target = (context.get("targetCustomer") or {}).get("string")
                return "ALLOW" if target in assigned else "IMPLICIT_DENY"
            return "IMPLICIT_DENY"

        if action_id == "manageProjectData":
            if kind == "Client":
                return "ALLOW"
            if "admin" in roles:
                # The delivered adminFullAccess blanket permit (principal is
                # User — it never covers M2M).
                return "ALLOW"
            if not (roles & {"customerProjectManager", "orderOperations"}):
                return "IMPLICIT_DENY"
            if resource_type != "ProjectRecord":
                return "IMPLICIT_DENY"
            assigned = self._context_set(context, "assignedCustomers")
            target = (context.get("targetCustomer") or {}).get("string")
            return "ALLOW" if target in assigned else "IMPLICIT_DENY"

        if action_id == "manageProjectAssignment":
            # add-pm-assignment-and-checklists (ADR-0024): the assignment
            # action. A **unit-level stand-in** — the real Cedar permits
            # (owning-PM / supervising-PGM / admin on ProjectRecord, the
            # UnassignedQueue claim pool, the TM-3 ProjectAssignmentRule
            # scoping) are verified against real Cedar in the test stage
            # (task 12.4). M2M clients never assign.
            if kind == "Client":
                return "IMPLICIT_DENY"
            if "admin" in roles:
                return "ALLOW"
            assigned = self._context_set(context, "assignedCustomers")
            supervised = self._context_set(context, "supervisedPMs")
            target_customer = (context.get("targetCustomer") or {}).get("string")
            target_owner = (context.get("targetOwner") or {}).get("string")
            target_user = (context.get("targetUserId") or {}).get("string")
            if resource_type == "UnassignedQueue":
                # The shared claim pool: PM / PGM / admin.
                return (
                    "ALLOW"
                    if roles & {"customerProjectManager", "programManager"}
                    else "IMPLICIT_DENY"
                )
            if resource_type == "ProjectAssignmentRule":
                # TM-3: a PGM only for supervised-coverage customers toward
                # supervised-PM targets; PMs do not maintain rules.
                if "programManager" in roles and target_customer in assigned and target_user in supervised:
                    return "ALLOW"
                return "IMPLICIT_DENY"
            if resource_type == "ProjectChecklistTemplate":
                # Template CRUD: admin + program manager.
                return "ALLOW" if "programManager" in roles else "IMPLICIT_DENY"
            if resource_type == "ProjectRecord":
                # The owning PM (targetOwner == self, customer covered) or the
                # supervising PGM (targetOwner among its supervised PMs).
                if (
                    "customerProjectManager" in roles
                    and target_owner == principal.get("entityId")
                    and target_customer in assigned
                ):
                    return "ALLOW"
                if "programManager" in roles and target_owner in supervised:
                    return "ALLOW"
                return "IMPLICIT_DENY"
            return "IMPLICIT_DENY"

        return "IMPLICIT_DENY"

    @staticmethod
    def _context_set(context: dict[str, Any], key: str) -> set[str]:
        """A Cedar ``set`` context value as a Python set of strings."""
        return {
            str(entry.get("string"))
            for entry in (context.get(key) or {}).get("set", [])
            if isinstance(entry, dict)
        }


class FakePublisher:
    """Collects published envelopes; satisfies the ``Publisher`` protocol."""

    def __init__(self, raises: Exception | None = None) -> None:
        self.published: list[dict[str, Any]] = []
        self.raises = raises

    def publish(self, envelope: dict[str, Any]) -> None:
        if self.raises is not None:
            raise self.raises
        self.published.append(envelope)


class FakeOrderClient:
    """The product-order read fake (design §3): scriptable order resources
    and failures."""

    def __init__(self) -> None:
        self.orders: dict[str, dict[str, Any]] = {}
        self.fail_with: Exception | None = None
        self.requested: list[str] = []

    def get_order(self, order_id: str) -> dict[str, Any]:
        self.requested.append(order_id)
        if self.fail_with is not None:
            raise self.fail_with
        if order_id not in self.orders:
            from galaxy_common.tmf import TmfApiError, TmfErrorKind

            raise TmfApiError(
                TmfErrorKind.NOT_FOUND,
                message=f"product order '{order_id}' does not exist",
            )
        return self.orders[order_id]


class FakePartyClient:
    """The party-account customer-reference resolution fake (design §3 step
    2 / D12): scriptable canonical resolutions and failures. By default a
    reference resolves to itself with no name (the registry stand-in)."""

    def __init__(self) -> None:
        #: external id -> (canonical external id, name)
        self.resolved: dict[str, tuple[str, str | None]] = {}
        self.fail_with: Exception | None = None
        self.requested: list[str] = []

    def resolve_customer(self, external_id: str) -> tuple[str, str | None]:
        self.requested.append(external_id)
        if self.fail_with is not None:
            raise self.fail_with
        return self.resolved.get(external_id, (external_id, None))


class FakeDedupeTable:
    """The event-dedupe table fake (the service-ordering claim pattern)."""

    def __init__(self) -> None:
        self.claims: set[str] = set()

    def put_item(self, *, Item: dict[str, Any], ConditionExpression: str) -> None:
        from botocore.exceptions import ClientError

        key = str(Item["consumer_event_id"])
        if key in self.claims:
            raise ClientError(
                {"Error": {"Code": "ConditionalCheckFailedException"}}, "PutItem"
            )
        self.claims.add(key)

    def delete_item(self, *, Key: dict[str, Any]) -> None:
        self.claims.discard(str(Key["consumer_event_id"]))


class FakeDynamoResource:
    """The boto3 DynamoDB **resource** fake (``Table(name)`` surface)."""

    def __init__(self) -> None:
        self.tables: dict[str, FakeDedupeTable] = {}

    def Table(self, name: str) -> FakeDedupeTable:
        return self.tables.setdefault(name, FakeDedupeTable())


def make_order(
    order_id: str,
    *,
    customer: str = ASSIGNED_CUSTOMER,
    customer_name: str = "Acme Corp",
    state: str = "acknowledged",
    places: list[dict[str, Any]] | None = None,
    items: list[dict[str, Any]] | None = None,
    requested_completion_date: str | None = "2027-03-31T00:00:00+00:00",
) -> dict[str, Any]:
    """A product-order resource in the product-ordering contract shape."""
    order: dict[str, Any] = {
        "id": order_id,
        "@type": "ProductOrder",
        "state": state,
        "relatedParty": [
            {
                "role": "customer",
                "partyOrPartyRole": {
                    "@type": "PartyRef",
                    "id": customer,
                    "name": customer_name,
                },
            }
        ],
    }
    if places is not None:
        order["place"] = places
    if items is not None:
        order["productOrderItem"] = items
    if requested_completion_date is not None:
        order["requestedCompletionDate"] = requested_completion_date
    return order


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
    # The delivered PM→customer assignment (the policy helper reads it at
    # decision time — ADR-0011).
    conn.seed(
        "identity_customer_assignment",
        [
            {"user_id": PM.subject, "customer_key": ASSIGNED_CUSTOMER},
            {"user_id": ORDER_OPERATIONS.subject, "customer_key": ASSIGNED_CUSTOMER},
        ],
    )
    deps.set_provider(FakeDSQLProvider(conn))
    return conn


@pytest.fixture
def publisher() -> FakePublisher:
    client = FakePublisher()
    deps.set_publisher(client)
    return client


@pytest.fixture
def order_client() -> FakeOrderClient:
    client = FakeOrderClient()
    deps.set_order_client(client)
    return client


@pytest.fixture(autouse=True)
def party_client() -> FakePartyClient:
    """The party-account resolution seam for every test (the projection's
    customer resolution — D12). Tests script ``resolved`` / ``fail_with``."""
    client = FakePartyClient()
    deps.set_party_client(client)
    return client


@pytest.fixture
def dedupe() -> FakeDynamoResource:
    client = FakeDynamoResource()
    deps.set_dedupe_client(client)
    return client


@pytest.fixture(autouse=True)
def moto_table(monkeypatch: pytest.MonkeyPatch) -> Any:
    """A moto-backed idempotency table for every test (the command handlers
    wrap their core in the delivered ``IdempotencyGateway``, which requires
    ``IDEMPOTENCY_TABLE_NAME`` and a real table)."""
    import boto3
    from moto import mock_aws

    monkeypatch.setenv("IDEMPOTENCY_TABLE_NAME", "galaxy-idempotency-test")
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-2")
    monkeypatch.setenv("POWERTOOLS_SERVICE_NAME", "galaxy-project-management-test")
    with mock_aws():
        boto3.client("dynamodb", region_name="us-east-2").create_table(
            TableName="galaxy-idempotency-test",
            KeySchema=[{"AttributeName": "id", "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": "id", "AttributeType": "S"}],
            BillingMode="PAY_PER_REQUEST",
        )
        yield "galaxy-idempotency-test"

"""WSGI adapter that serves the notifications Lambda router over HTTP.

Translates a WSGI request into an API Gateway (HTTP API v2) proxy event,
invokes ``notifications.router.handler`` and translates the proxy result
back into a WSGI response. This lets Schemathesis exercise the real handler
code against ``contracts/openapi/notifications.yaml`` without AWS or a
running server (the ``project_management_wsgi.py`` pattern).

The harness runs a *healthy admin* configuration by default:

- a verified **admin** caller is injected in place of JWT verification (the
  JWT wiring itself is proven in ``packages/py-common/tests/test_auth.py``
  and ``test_handler.py``). The fake still answers a **missing** bearer token
  with the TMF 401 ``MissingToken`` (the deployed behaviour), so the contract's
  401 path is exercised for the missing-token case; tampered/expired/wrong-
  audience tokens are unreachable here by design (the token content is not
  verified) — they are covered by the unit suites. :func:`set_caller` switches
  the injected principal (the PM / order-operations / no-role callers for the
  scoping and authorization legs);
- the policy client is a **scriptable** fake (``set_policy``): it returns
  ``ALLOW`` by default, and the contract/security test modules script
  ``EXPLICIT_DENY`` (→ 403) and a raise (→ 503 fail closed) for the explicit
  shape tests. The **real-Cedar** verification of the deployed policy set is
  deploy-gated (the notifications Identity policies land with task 8.2);
- DSQL is the service's in-memory fake
  (``services/notifications/tests/fakedb.py``, loaded under a unique module
  name so it cannot collide with the other harnesses' ``fakedb``), seeded
  with the demo inventory: the jeopardy seed rule, three notifications for the
  default caller (two unread — one with a sent email sibling — and one read),
  a foreign user's notification (the 404-indistinguishability leg), three
  email-channel delivery records (failed with three auto attempts / sent /
  pending — the ops surface + resend legs) and one unresolved-resolution
  record;
- the hub publisher, the consumed-event/run-lock DynamoDB tables, the email
  transport, the Secrets Manager seam, the AppSync publisher, the sweep
  invoker and the three upstream read clients are fakes (the router handlers
  reach the transport/run-lock/invoker on the ops legs; the rest are wired so
  the security suite can drive the consumer through the same fakes);
- the idempotency table is a moto-backed DynamoDB created by the test module's
  module-scoped fixture (its own table name, isolated from the other
  harnesses'). ``IDEMPOTENCY_TABLE_NAME`` is deliberately NOT set at import (a
  shared global other modules read — the CPQ-harness rule); each test module
  sets/restores it around its own runs.
"""

from __future__ import annotations

import base64
import contextlib
import http
import importlib.util
import io
import os
import sys
import uuid
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]

# Make the service source importable without `uv sync` in the service (same
# convention as the other harnesses). The service's test-only fakedb is
# loaded below under a UNIQUE module name — several services ship a
# ``tests/fakedb.py`` and a plain ``import fakedb`` would collide in one
# pytest process.
sys.path.insert(0, str(ROOT / "services" / "notifications" / "src"))

# Environment the handlers read at import — set BEFORE importing notifications.
os.environ.setdefault("GALAXY_ALLOW_TESTING_IMPORT", "1")
os.environ.setdefault(
    "GALAXY_AUTH_ISSUER", "https://cognito-idp.us-east-2.amazonaws.com/pool-contract"
)
os.environ.setdefault("GALAXY_AUTH_AUDIENCE", "client-web,client-notifications-m2m")
os.environ.setdefault("GALAXY_VP_POLICY_STORE_ID", "store-contract")
os.environ.setdefault("AWS_ACCESS_KEY_ID", "testing")
os.environ.setdefault("AWS_SECRET_ACCESS_KEY", "testing")
os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-2")
os.environ.setdefault("POWERTOOLS_SERVICE_NAME", "galaxy-notifications-contract")
# Powertools serializes the metric set once it reaches MAX_METRICS (100) and
# REQUIRES a namespace (SchemaValidationError otherwise -> a 500). The harness
# runs many requests per operation, so without this the handler's
# add_metric(...) 500s mid-suite.
os.environ.setdefault(
    "POWERTOOLS_METRICS_NAMESPACE", "galaxy-notifications-contract"
)
# The on-demand sweep trigger names its async-invoke target (the trigger
# answers 503 DependencyUnavailable when unset).
os.environ.setdefault("GALAXY_SWEEP_FUNCTION_NAME", "galaxy-dev-notifications-sweep")
# The consumer's dedup table + the sweep run-lock table (the harness fakes are
# keyed by these names).
os.environ.setdefault("GALAXY_CONSUMED_EVENTS_TABLE", "galaxy-notifications-consumed-events")
os.environ.setdefault("GALAXY_RUN_LOCK_TABLE", "galaxy-notifications-run-lock")
# The fail-closed toggle must never be set in a healthy configuration.
os.environ.pop("GALAXY_POLICY_FORCE_FAIL", None)

# Load the service's in-memory DSQL fake under a unique module name (see the
# module docstring — a plain ``import fakedb`` collides with the other
# harnesses').
_fakedb_path = ROOT / "services" / "notifications" / "tests" / "fakedb.py"
_fakedb_spec = importlib.util.spec_from_file_location(
    "notifications_contract_fakedb", _fakedb_path
)
assert _fakedb_spec is not None and _fakedb_spec.loader is not None
_fakedb = importlib.util.module_from_spec(_fakedb_spec)
_fakedb_spec.loader.exec_module(_fakedb)

from galaxy_common import auth as auth_module  # noqa: I001
from galaxy_common.auth import Caller
from galaxy_common.policy import IsAuthorizedResult

from notifications import deps, router

WSGIEnvironment = dict[str, Any]
StartResponse = Callable[[str, Iterable[tuple[str, str]]], None]

#: The table name the test modules' moto fixtures create. The
#: ``IdempotencyGateway`` caches its persistence layer (and the table name)
#: on first use, so every module driving these handlers (the contract module
#: and the security module) must share this name.
IDEMPOTENCY_TABLE = "galaxy-idempotency-notifications-contract"

#: The verified admin caller every contract request runs as by default
#: (JWT is injected, not verified — see module docstring).
ADMIN_CALLER = Caller(kind="user", subject="admin-contract-sub", roles=("admin",))

#: A user holding only the customer-project-manager role.
PM_CALLER = Caller(
    kind="user", subject="pm-contract-sub", roles=("customerProjectManager",)
)

#: A user holding only the order-operations role.
OPS_CALLER = Caller(kind="user", subject="ops-contract-sub", roles=("orderOperations",))

#: A user with NO role (the rule-write deny leg).
NO_ROLE_CALLER = Caller(kind="user", subject="plain-contract-sub", roles=())

# Fixed seed ids (stable across runs; the contract never asserts specific ids).
RULE_ID = uuid.UUID("c1000000-0000-4000-8000-000000000001")
NOTIF_1_ID = uuid.UUID("e1000000-0000-4000-8000-000000000001")  # unread + email sibling
NOTIF_2_ID = uuid.UUID("e1000000-0000-4000-8000-000000000002")  # unread
NOTIF_3_ID = uuid.UUID("e1000000-0000-4000-8000-000000000003")  # read
NOTIF_SIBLING_ID = uuid.UUID("e1000000-0000-4000-8000-000000000011")  # email sibling
FOREIGN_ID = uuid.UUID("e1000000-0000-4000-8000-0000000000f1")  # pm-2's row
DELIVERY_FAILED_ID = uuid.UUID("d1000000-0000-4000-8000-000000000001")
DELIVERY_SENT_ID = uuid.UUID("d1000000-0000-4000-8000-000000000002")
DELIVERY_PENDING_ID = uuid.UUID("d1000000-0000-4000-8000-000000000003")
UNRESOLVED_ID = uuid.UUID("b1000000-0000-4000-8000-000000000001")
SEED_TS = datetime(2026, 12, 14, 9, 0, 0, tzinfo=UTC)


class _ScriptedPolicyClient:
    """Policy client with a scriptable decision (healthy harness: ALLOW).

    ``set_policy(decision=...)`` scripts an ``EXPLICIT_DENY`` (→ 403) and
    ``set_policy(raises=...)`` scripts an unavailable policy service (→ 503
    fail closed). The default is an explicit ALLOW. The real-Cedar evaluation
    of the deployed policy set is deploy-gated (task 8.2), not here.
    """

    def __init__(self) -> None:
        self.decision = "ALLOW"
        self.raises: Exception | None = None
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


class _FakePublisher:
    """Collects published envelopes; satisfies the ``Publisher`` protocol."""

    def __init__(self) -> None:
        self.published: list[dict[str, Any]] = []

    def publish(self, envelope: dict[str, Any]) -> None:
        self.published.append(envelope)


class _FakeDynamoTable:
    """One DynamoDB table fake: ``get_item``/``put_item`` over a dict of
    items, with an optional write-failure flag (the dedup-marker and the
    run-lock legs)."""

    def __init__(self, owner: _FakeDynamoResource, name: str):
        self._owner = owner
        self.name = name

    @property
    def items(self) -> dict[str, dict[str, Any]]:
        return self._owner.tables.setdefault(self.name, {})

    def get_item(self, *, Key: dict[str, Any]) -> dict[str, Any]:
        key = str(next(iter(Key.values())))
        item = self.items.get(key)
        return {"Item": item} if item is not None else {}

    def put_item(self, *, Item: dict[str, Any], ConditionExpression: str) -> None:
        from botocore.exceptions import ClientError

        if self._owner.fail_writes:
            raise ClientError(
                {"Error": {"Code": "InternalServerError"}}, "PutItem"
            )
        key = str(next(iter(Item.values())))
        if "attribute_not_exists" in ConditionExpression and key in self.items:
            raise ClientError(
                {"Error": {"Code": "ConditionalCheckFailedException"}}, "PutItem"
            )
        self.items[key] = dict(Item)


class _FakeDynamoResource:
    """The boto3 DynamoDB **resource** fake (``Table(name)`` surface) —
    serves the consumed-event dedup table and the sweep run-lock table."""

    def __init__(self) -> None:
        self.tables: dict[str, dict[str, dict[str, Any]]] = {}
        self.fail_writes = False

    def Table(self, name: str) -> _FakeDynamoTable:
        self.tables.setdefault(name, {})
        return _FakeDynamoTable(self, name)


class _FakeTransport:
    """The email transport fake (the resend leg): records sends; ``fail``
    scripts the transport error."""

    def __init__(self, *, fail: bool = False) -> None:
        self.fail = fail
        self.sends: list[dict[str, Any]] = []

    def send(self, **kwargs: Any) -> None:
        if self.fail:
            from notifications.transport import EmailTransportError

            raise EmailTransportError(
                "EmailCaptureTransportError: connection refused"
            )
        self.sends.append(kwargs)


class _FakeSweepInvoker:
    """The Lambda invoke fake (the on-demand sweep trigger)."""

    def __init__(self) -> None:
        self.invocations: list[dict[str, Any]] = []

    def invoke(self, **kwargs: Any) -> None:
        self.invocations.append(kwargs)


class _FakeSecrets:
    """The Secrets Manager seam fake (the capture API key / AppSync key —
    never reached by the router legs; wired for the security suite)."""

    def __init__(self, values: dict[str, str] | None = None) -> None:
        self.values = values or {}

    def get_secret_value(self, *, SecretId: str) -> dict[str, Any]:
        return {"SecretString": self.values.get(SecretId, "contract-secret-value")}


class _FakeUpstream:
    """The upstream read client fake (the resolution chains — the router
    handlers never reach them; the consumer does)."""

    def __init__(self, routes: dict[str, Any] | None = None):
        self.routes: dict[str, Any] = routes or {}

    def get_json(
        self,
        path: str,
        *,
        params: dict[str, str] | None = None,
        correlation_id: str | None = None,
    ) -> Any:
        response = self.routes.get(path, "MISSING")
        if response == "MISSING":
            return None
        if isinstance(response, Exception):
            raise response
        return response

    def get_paged(
        self,
        path: str,
        *,
        params: dict[str, str] | None = None,
        correlation_id: str | None = None,
    ) -> list[dict[str, Any]]:
        response = self.routes.get(path, "MISSING")
        if response == "MISSING":
            return []
        if isinstance(response, Exception):
            raise response
        if params and "customer" in params:
            return [
                item
                for item in response
                if str(item.get("customer", "")) == str(params["customer"])
            ]
        if params and "role" in params:
            return [
                item for item in response if str(item.get("role", "")) == params["role"]
            ]
        return response


def _seed_notification(
    conn: Any,
    *,
    notification_id: uuid.UUID,
    recipient: str,
    source: str,
    channel: str = "in-app",
    state: str = "unread",
    age_seconds: int = 0,
    delivery_state: str | None = None,
    delivery_last_error: str | None = None,
    order_id: str | None = "po-1",
    recipient_email: str | None = None,
) -> None:
    base = datetime.now(UTC) - timedelta(seconds=age_seconds)
    conn.tables.setdefault("notification", []).append(
        {
            "id": str(notification_id),
            "recipient_user_id": recipient,
            "channel": channel,
            "category": "jeopardy",
            "severity": "warning",
            "title": f"Jeopardy on order {order_id} ({source})",
            "body": f"A plan item of order {order_id} is in jeopardy. ({source})",
            "rule_id": str(RULE_ID),
            "rule_name": "jeopardy-project-pm",
            "order_id": order_id,
            "project_id": None,
            "task_id": None,
            "task_title": None,
            "task_due_date": None,
            "source_event_id": source,
            "correlation_id": "corr-abc-123",
            "recipient_email": recipient_email,
            "state": state,
            "delivery_state": delivery_state,
            "delivery_last_error": delivery_last_error,
            "delivery_updated_at": base if delivery_state is not None else None,
            "created_at": base,
            "read_at": base if state == "read" else None,
            "updated_at": base,
        }
    )


def _seed(conn: Any) -> None:
    """Seed the demo inventory the handlers (and the contract examples) use."""
    conn.seed(
        "notification_rule",
        [
            {
                "id": str(RULE_ID),
                "name": "jeopardy-project-pm",
                "category": "jeopardy",
                "trigger_kind": "event",
                "event_types": ["PlanJeopardyRaisedEvent"],
                "payload_filter": {},
                "sweep_window_days": None,
                "channels": ["in-app", "email"],
                "recipient_specifiers": [{"kind": "projectPm"}],
                "severity": "warning",
                "in_app_title_template": "Jeopardy on order {{order.id}}",
                "in_app_body_template": (
                    "A plan item of order {{order.id}} is in jeopardy ({{event.time}})."
                ),
                "email_subject_template": "Jeopardy on order {{order.id}}",
                "email_body_template": (
                    "Order {{order.id}}: a plan item is in jeopardy. "
                    "Correlation {{correlation.id}}."
                ),
                "enabled": True,
                "created_at": SEED_TS,
                "updated_at": SEED_TS,
            }
        ],
    )
    # The default caller's notifications: two unread (one with a sent email
    # sibling) + one read — the list/unreadCount/mark-read legs.
    _seed_notification(
        conn,
        notification_id=NOTIF_1_ID,
        recipient=ADMIN_CALLER.subject,
        source="ev-1",
        age_seconds=10,
    )
    _seed_notification(
        conn,
        notification_id=NOTIF_SIBLING_ID,
        recipient=ADMIN_CALLER.subject,
        source="ev-1",
        channel="email",
        state="unread",
        age_seconds=10,
        delivery_state="sent",
        recipient_email="admin-contract@example.internal",
    )
    _seed_notification(
        conn,
        notification_id=NOTIF_2_ID,
        recipient=ADMIN_CALLER.subject,
        source="ev-2",
        age_seconds=5,
    )
    _seed_notification(
        conn,
        notification_id=NOTIF_3_ID,
        recipient=ADMIN_CALLER.subject,
        source="ev-3",
        state="read",
        age_seconds=1,
    )
    # A foreign user's notification (the 404-indistinguishability leg).
    _seed_notification(
        conn,
        notification_id=FOREIGN_ID,
        recipient="pm-foreign-sub",
        source="ev-foreign",
        age_seconds=1,
    )
    # The operations delivery records: failed (three auto attempts), sent,
    # pending (the resend state guards).
    _seed_notification(
        conn,
        notification_id=DELIVERY_FAILED_ID,
        recipient="ops-1",
        source="ev-po-1",
        channel="email",
        state="unread",
        age_seconds=30,
        delivery_state="failed",
        delivery_last_error="EmailCaptureTransportError: connection refused (attempt 3 of 3)",
        order_id="po-2",
        recipient_email="ops-1@example.internal",
    )
    for attempt_no in (1, 2, 3):
        conn.tables.setdefault("notification_delivery_attempt", []).append(
            {
                "id": str(uuid.uuid4()),
                "delivery_id": str(DELIVERY_FAILED_ID),
                "attempt_no": attempt_no,
                "kind": "auto",
                "status": "failed",
                "error_reason": "EmailCaptureTransportError: connection refused",
                "operator_user_id": None,
                "created_at": datetime.now(UTC) - timedelta(seconds=60 - attempt_no),
            }
        )
    _seed_notification(
        conn,
        notification_id=DELIVERY_SENT_ID,
        recipient="ops-1",
        source="ev-po-2",
        channel="email",
        state="unread",
        age_seconds=20,
        delivery_state="sent",
        order_id="po-2",
        recipient_email="ops-1@example.internal",
    )
    _seed_notification(
        conn,
        notification_id=DELIVERY_PENDING_ID,
        recipient="ops-1",
        source="ev-po-3",
        channel="email",
        state="unread",
        age_seconds=10,
        delivery_state="pending",
        order_id="po-2",
        recipient_email="ops-1@example.internal",
    )
    # The unresolved-resolution diagnosis record.
    conn.seed(
        "notification_unresolved_resolution",
        [
            {
                "id": str(UNRESOLVED_ID),
                "rule_id": str(RULE_ID),
                "rule_name": "task-due-owner",
                "category": "task-due",
                "source_ref": "sweep:t-1:task-due:2026-12-20",
                "specifier_kind": "taskOwner",
                "specifier_value": None,
                "detail": "Task t-1 carries no owner; the taskOwner specifier resolved to no one.",
                "created_at": SEED_TS,
            }
        ],
    )


_policy: _ScriptedPolicyClient | None = None
_publisher: _FakePublisher | None = None
_dedupe: _FakeDynamoResource | None = None
_transport: _FakeTransport | None = None
_sweep_invoker: _FakeSweepInvoker | None = None
_secrets: _FakeSecrets | None = None
_order_client: _FakeUpstream | None = None
_pm_client: _FakeUpstream | None = None
_identity_client: _FakeUpstream | None = None
_conn: Any = None
_caller: Caller = ADMIN_CALLER


def _install_fakes() -> None:
    """Wire the in-memory DSQL, policy client, publisher and clients."""
    global _policy, _publisher, _dedupe, _transport, _sweep_invoker, _secrets
    global _order_client, _pm_client, _identity_client, _conn
    conn = _fakedb.FakeDSQL()
    _seed(conn)
    deps.set_provider(_fakedb.FakeDSQLProvider(conn))
    # The identity-directory seam (board m-2674; ADR-0034): a SEPARATE
    # in-memory "shared Foundation cluster" so the Cedar path never queries
    # the dedicated-cluster fake for the identity tables (the unit conftest
    # pattern). Without it the real handlers raise ``RuntimeError:
    # GALAXY_DIRECTORY_DSQL_HOST is required`` on every Cedar-gated route.
    deps.set_directory_provider(_fakedb.FakeDSQLProvider(_fakedb.FakeDSQL()))
    _policy = _ScriptedPolicyClient()
    deps.set_vp_client(_policy)
    _publisher = _FakePublisher()
    deps.set_publisher(_publisher)
    _dedupe = _FakeDynamoResource()
    deps.set_dedupe_client(_dedupe)
    deps.set_run_lock_client(_dedupe)
    _transport = _FakeTransport()
    deps.set_transport(_transport)
    _sweep_invoker = _FakeSweepInvoker()
    deps.set_sweep_invoker(_sweep_invoker)
    _secrets = _FakeSecrets()
    deps.set_secrets(_secrets)
    deps.set_appsync(None)  # D7 no-op in the harness
    _order_client = _FakeUpstream()
    deps.set_order_client(_order_client)
    _pm_client = _FakeUpstream()
    deps.set_pm_client(_pm_client)
    _identity_client = _FakeUpstream()
    deps.set_identity_client(_identity_client)
    _conn = conn


def reset_harness() -> None:
    """Recreate the stateful fakes (fresh seeded DSQL) so every contract test
    starts from a clean inventory.

    Per-operation isolation: without this, one operation's writes (created
    rules, notifications, outbox rows, idempotency records) leak into the
    next operation's generated cases and the suite's result depends on the
    run order.
    """
    global _caller
    _caller = ADMIN_CALLER
    _install_fakes()


def set_policy(decision: str | None = None, raises: Exception | None = None) -> None:
    """Script the policy fake's next decisions (contract shape tests).

    ``decision="EXPLICIT_DENY"`` → the operation answers a TMF 403;
    ``raises=<exception>`` → the policy service is unavailable → TMF 503
    (fail closed). ``reset_harness()`` restores the default ALLOW.
    """
    assert _policy is not None
    if decision is not None:
        _policy.decision = decision
    if raises is not None:
        _policy.raises = raises


def set_caller(caller: Caller) -> None:
    """Switch the injected verified caller (the scoping / authorization legs)."""
    global _caller
    _caller = caller


def published_envelopes() -> list[dict[str, Any]]:
    """The envelopes the fake hub publisher collected."""
    assert _publisher is not None
    return _publisher.published


def policy_calls() -> list[dict[str, Any]]:
    """The decisions the fake policy client received (Cedar-request shape)."""
    assert _policy is not None
    return _policy.calls


def dedupe_client() -> _FakeDynamoResource:
    """The fake DynamoDB resource (the dedup-marker + run-lock tables)."""
    assert _dedupe is not None
    return _dedupe


def transport() -> _FakeTransport:
    """The fake email transport (the resend leg)."""
    assert _transport is not None
    return _transport


def sweep_invoker() -> _FakeSweepInvoker:
    """The fake Lambda invoker (the on-demand sweep trigger)."""
    assert _sweep_invoker is not None
    return _sweep_invoker


def secrets() -> _FakeSecrets:
    """The fake Secrets Manager seam."""
    assert _secrets is not None
    return _secrets


def order_client() -> _FakeUpstream:
    """The fake product-order read client (the projectPm chain)."""
    assert _order_client is not None
    return _order_client


def identity_client() -> _FakeUpstream:
    """The fake identity-access read client."""
    assert _identity_client is not None
    return _identity_client


def dsql() -> Any:
    """The current in-memory DSQL connection (outbox-row assertions)."""
    assert _conn is not None
    return _conn


@contextlib.contextmanager
def idempotency_table_env() -> Iterator[None]:
    """Point ``IDEMPOTENCY_TABLE_NAME`` at the notifications table for the
    duration of the wrapped block and restore the previous value afterwards.

    The variable is a **shared global** that other contract modules read to
    clear *their own* idempotency table, so this context manager sets it only
    for the wrapped block — the notifications suite must not leak its table
    name into the other modules' runs (the CPQ-harness rule).
    """
    previous = os.environ.get("IDEMPOTENCY_TABLE_NAME")
    os.environ["IDEMPOTENCY_TABLE_NAME"] = IDEMPOTENCY_TABLE
    try:
        yield
    finally:
        if previous is None:
            os.environ.pop("IDEMPOTENCY_TABLE_NAME", None)
        else:
            os.environ["IDEMPOTENCY_TABLE_NAME"] = previous


@contextlib.contextmanager
def caller_injection() -> Iterator[None]:
    """Make the notifications caller injection the active one for the block.

    Every contract harness replaces ``galaxy_common.handler.authenticate``
    with its own fake, and the **last-imported** harness wins process-wide —
    so a notifications test can run while another component's fake is active,
    and the injected principal would be wrong. This context manager re-applies
    the notifications injection for the wrapped block and restores the
    previous ``authenticate`` afterwards (the m-0200 lesson).
    """
    handler_module = sys.modules["galaxy_common.handler"]
    previous = handler_module.authenticate
    _inject_caller()
    try:
        yield
    finally:
        handler_module.authenticate = previous  # type: ignore[attr-defined]


def _inject_caller() -> None:
    """Replace JWT verification with the fixed verified caller.

    ``tmf_handler`` calls ``galaxy_common.handler.authenticate`` after parsing;
    the fake stages the caller in the verified-caller contextvar exactly like
    the real one (the wiring is proven in py-common's test_auth/test_handler).

    It still mirrors the deployed behaviour for a **missing** bearer token:
    no ``Authorization: Bearer …`` header raises the TMF 401 ``MissingToken``
    (so the contract's 401 path and Schemathesis's negative-auth checks see
    the deployed behaviour). The token's *content* is not verified here —
    signature/expiry/audience validation is proven in py-common's unit suites.
    """
    from galaxy_common.tmf import TmfApiError as _TmfApiError
    from galaxy_common.tmf import TmfErrorKind as _TmfErrorKind

    def fake_authenticate(event: Any, config: Any) -> Caller:
        raw = event.get("headers") if isinstance(event, dict) else None
        lowered = (
            {str(k).lower(): str(v) for k, v in raw.items()}
            if isinstance(raw, dict)
            else {}
        )
        authorization = lowered.get("authorization", "")
        scheme, _, token = authorization.partition(" ")
        if scheme.lower() != "bearer" or not token.strip():
            raise _TmfApiError(_TmfErrorKind.AUTHENTICATION, reason="MissingToken")
        auth_module._current_caller.set(_caller)
        return _caller

    handler_module = sys.modules["galaxy_common.handler"]
    handler_module.authenticate = fake_authenticate  # type: ignore[attr-defined]


_install_fakes()
_inject_caller()

# The contract document, served by the harness at /openapi.json so
# Schemathesis can load the spec through the same app (from_wsgi).
_SPEC_PATH = ROOT / "contracts" / "openapi" / "notifications.yaml"
_SPEC_BODY = _SPEC_PATH.read_bytes()


def _proxy_event(environ: WSGIEnvironment) -> dict[str, Any]:
    """Build an API Gateway HTTP API v2 proxy event from the WSGI environment."""
    headers = {
        key[len("HTTP_") :].replace("_", "-").lower(): value
        for key, value in environ.items()
        if key.startswith("HTTP_")
    }
    if "CONTENT_TYPE" in environ:
        headers["content-type"] = environ["CONTENT_TYPE"]
    body = environ.get("wsgi.input")
    body_str: str | None = None
    is_base64 = False
    if body is not None:
        try:
            length = int(environ.get("CONTENT_LENGTH") or 0)
        except ValueError:
            length = 0
        if length > 0:
            raw = body.read(length)
            try:
                body_str = raw.decode("utf-8")
            except UnicodeDecodeError:
                # Mirror API Gateway HTTP API: a request body that is not valid
                # UTF-8 is delivered base64-encoded with isBase64Encoded=true.
                body_str = base64.b64encode(raw).decode("ascii")
                is_base64 = True
    event: dict[str, Any] = {
        "requestContext": {
            "http": {
                "method": environ.get("REQUEST_METHOD", "GET"),
                "path": environ.get("PATH_INFO", "/"),
            }
        },
        "headers": headers,
        "rawQueryString": environ.get("QUERY_STRING", ""),
        "body": body_str,
    }
    if is_base64:
        event["isBase64Encoded"] = True
    return event


def app(environ: WSGIEnvironment, start_response: StartResponse) -> Iterable[bytes]:
    """WSGI entrypoint: invoke the Lambda router and return its proxy result.

    Also serves the contract document itself at ``/openapi.json`` so
    Schemathesis can load the spec through this app.
    """
    path = environ.get("PATH_INFO", "/")
    if path == "/openapi.json":
        start_response("200 OK", [("content-type", "application/yaml")])
        return [_SPEC_BODY]
    result = router.handler(_proxy_event(environ), None)
    status_code = int(result["statusCode"])
    try:
        status_line = f"{status_code} {http.HTTPStatus(status_code).phrase}"
    except ValueError:
        status_line = f"{status_code} Status"
    headers = [
        (str(key), str(value)) for key, value in (result.get("headers") or {}).items()
    ]
    start_response(status_line, headers)
    body = result.get("body") or ""
    return [body.encode("utf-8")]


# --------------------------------------------------------------------------
# Direct-call helper for the explicit (non-Schemathesis) shape tests
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class CallResult:
    """The outcome of one harness call: status, headers and parsed body."""

    status: int
    headers: dict[str, str]
    body: Any  # parsed JSON (dict/list) or None when the body is empty

    @property
    def json(self) -> Any:
        return self.body


def call(
    method: str,
    path: str,
    *,
    headers: dict[str, str] | None = None,
    json_body: Any = None,
    raw_body: str | None = None,
    content_type: str = "application/json",
) -> CallResult:
    """Invoke the harness app directly and return the parsed result.

    ``path`` may carry a query string (``/notification?limit=2``).
    ``json_body`` is serialized to JSON; ``raw_body`` sends a literal body
    (for malformed-JSON cases). The default headers carry a bearer token (the
    harness injects the caller); pass ``headers={"Authorization": None}`` to
    send no bearer and exercise the 401 path.
    """
    import json as _json

    query = ""
    if "?" in path:
        path, _, query = path.partition("?")

    if raw_body is not None:
        payload = raw_body.encode("utf-8")
    elif json_body is not None:
        payload = _json.dumps(json_body).encode("utf-8")
    else:
        payload = b""

    environ: WSGIEnvironment = {
        "REQUEST_METHOD": method.upper(),
        "PATH_INFO": path,
        "QUERY_STRING": query,
        "wsgi.input": io.BytesIO(payload),
    }
    all_headers: dict[str, str | None] = {"Authorization": "Bearer contract-token"}
    if headers:
        all_headers.update(headers)
    for key, value in all_headers.items():
        if value is None:
            continue
        environ["HTTP_" + key.upper().replace("-", "_")] = value
    if payload:
        environ["CONTENT_LENGTH"] = str(len(payload))
        environ["CONTENT_TYPE"] = content_type

    # Invoke the router directly (the WSGI ``app`` path is what Schemathesis
    # drives; this helper returns the parsed result for the explicit shape
    # tests).
    result = router.handler(_proxy_event(environ), None)
    status_code = int(result["statusCode"])
    raw = result.get("body") or ""
    try:
        parsed: Any = _json.loads(raw) if raw else None
    except _json.JSONDecodeError:
        parsed = raw
    response_headers = {
        str(key).lower(): str(value)
        for key, value in (result.get("headers") or {}).items()
    }
    return CallResult(status=status_code, headers=response_headers, body=parsed)
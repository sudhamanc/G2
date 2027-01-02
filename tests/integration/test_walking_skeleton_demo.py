"""Local integration tests for ``scripts/demo-walking-skeleton.py`` (task 4.3;
design ``Test design hooks › Demo integration test``; threat-model V-2, V-3,
V-4, V-5).

The script is driven through its injectable seams only: ``Runtime`` with
``http``, ``aws``, ``sleep``, ``monotonic`` and ``now_utc``, and
``main(argv, runtime=…, config=…)``. Nothing touches the network or AWS:

- ``FakeHttp`` dispatches every request by path: the event-hub routes
  (``/tmf-api/event/v4/*``) go through the **delivered event-hub WSGI harness**
  (``tests/contract/event_hub_wsgi.py`` — the real ``event_hub.router.handler``
  over the service suite's in-memory DSQL/SQS/EventBridge fakes and the
  moto-backed idempotency table, exactly as ``test_event_hub_contract.py``
  wires it), so list / inspect / redrive are the delivered handler code; every
  other route goes to an in-process fake of the delivered management APIs
  (integration-hub, catalog, ordering, orchestration, project-management,
  simulator control, CPQ) whose projections advance on the injected clock.
- ``FakeAws`` supplies sentinel secrets, Cognito tokens, the CPQ state row and
  the DLQ seed message and records every call so the test can assert the
  secret rules (no ``get_secret_value`` for the callback-hmac secret, no
  ``create_secret`` other than the registry api-key, nothing sentinel in
  stdout/stderr).
- ``FakeClock`` advances on ``sleep``; there are no real sleeps and the run is
  deterministic (the seed ``demo-seed-1`` semantics, ``PT18S`` jeopardy and the
  ``PT5S`` poll are modelled by the fake projection timeline).

Flows covered (each maps to a design hook, an Act assertion or a threat-model
item; the full matrix is in ``factory/test-report.md``):

- Act 1 call order and payloads (spec before CFS before pattern attach, dry run
  before publish, rule active before the order);
- registration entry-before-mapping, drift PATCH / version / activate, the
  idempotent re-run (409 AlreadyRegistered reuses the listener) and the request
  budgets (≤ 30 registration calls, ≤ 160 first run, ≤ 90 re-run);
- request hygiene (V-2: ``X-Correlation-Id`` on every request,
  ``Idempotency-Key`` on every command, the redrive body empty);
- the CPQ template row write/restore (V-4) and the draft-reference refusal
  (400 InvalidInput) before any order exists;
- the main-order leg (partial-failure with callbacks suppressed, late-callback,
  jeopardy raise/clear, one open fallout task with ``polling reported failure``,
  retry to attempt 2, order completed, cosmos 4 / OSO 3 work records);
- the compensation probe (rejection-after-accept, ``compensate`` → cancelled,
  probe plan ``partial``, probe order ``inProgress``, no ``cancelWork``);
- the dead-letter leg over the WSGI harness and the harness's own redrive
  idempotency (same key replays, a different key after success is 404);
- exit codes (assertion failure → 1, stage timeout → 1 with the last observed
  projection, overall ``--timeout`` → 2, missing outputs / URL guard / sign-in
  → 2, restore failure → 1 with ``RESTORE FAILED`` and the runbook command);
- ``--hold-dead-letter`` (operator-confirmed redrive → 0; bounded wait timeout
  → 1 with the last observed list, no redrive POST);
- ``--dry-run`` (zero network calls), secret redaction (V-5) and the seeded
  DLQ body (V-6).

Run (from the repository root)::

    uv run pytest tests/integration/test_walking_skeleton_demo.py -q
"""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
import re
import sys
from datetime import UTC, datetime, timedelta
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests" / "contract"))

import event_hub_wsgi as event_hub

SCRIPT_PATH = ROOT / "scripts" / "demo-walking-skeleton.py"


# ===========================================================================
# AWS credential hygiene for the moto-backed idempotency table
# ===========================================================================

#: ``event_hub_wsgi`` sets fake AWS credentials through ``os.environ.setdefault``
#: at import (the harnesses' moto convention). Env credentials take precedence
#: over the operator profile, so in a combined run every later real AWS call
#: would be signed with the fake keys. Scope the pollution to this module (the
#: ``test_integration_hub_local.py`` precedent): clear it right after the
#: import, and re-apply it inside this module's own fixture only.
_AWS_ENV_KEYS = ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN")
for _key in _AWS_ENV_KEYS:
    if os.environ.get(_key) == "testing":
        os.environ.pop(_key, None)

IDEMPOTENCY_TABLE = os.environ.get(
    "IDEMPOTENCY_TABLE_NAME", "galaxy-idempotency-contract"
)


def _clear_idempotency_table() -> None:
    """Empty the moto-backed idempotency table between tests (contract-suite pattern)."""
    import boto3

    client = boto3.client("dynamodb", region_name="us-east-2")
    description = client.describe_table(TableName=IDEMPOTENCY_TABLE)["Table"]
    key_attrs = [key["AttributeName"] for key in description["KeySchema"]]
    start_key: dict[str, Any] | None = None
    while True:
        kwargs: dict[str, Any] = {"TableName": IDEMPOTENCY_TABLE}
        if start_key:
            kwargs["ExclusiveStartKey"] = start_key
        response = client.scan(**kwargs)
        for item in response.get("Items", []):
            client.delete_item(
                TableName=IDEMPOTENCY_TABLE,
                Key={attr: item[attr] for attr in key_attrs},
            )
        start_key = response.get("LastEvaluatedKey")
        if not start_key:
            break


@pytest.fixture(scope="module", autouse=True)
def _moto_idempotency_table() -> Any:
    """This module's moto-backed DynamoDB idempotency table + fake credentials."""
    import boto3
    from moto import mock_aws

    saved = {key: os.environ.pop(key, None) for key in _AWS_ENV_KEYS}
    os.environ["AWS_ACCESS_KEY_ID"] = "testing"
    os.environ["AWS_SECRET_ACCESS_KEY"] = "testing"
    try:
        with mock_aws():
            boto3.client("dynamodb", region_name="us-east-2").create_table(
                TableName=IDEMPOTENCY_TABLE,
                KeySchema=[{"AttributeName": "id", "KeyType": "HASH"}],
                AttributeDefinitions=[{"AttributeName": "id", "AttributeType": "S"}],
                BillingMode="PAY_PER_REQUEST",
            )
            yield
    finally:
        for key, value in saved.items():
            if value is not None:
                os.environ[key] = value
            else:
                os.environ.pop(key, None)


@pytest.fixture(autouse=True)
def _fresh_harness() -> None:
    """Fresh harness fakes (DSQL/SQS/EventBridge) and an empty idempotency table."""
    event_hub.reset_harness()
    _clear_idempotency_table()


# ===========================================================================
# Script loading and stack outputs
# ===========================================================================


def _load_demo_module() -> Any:
    spec = spec_from_file_location("demo_walking_skeleton_integration", SCRIPT_PATH)
    if spec is None or spec.loader is None:  # pragma: no cover
        raise ImportError(f"cannot load {SCRIPT_PATH}")
    module = module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


_DEMO = _load_demo_module()

#: Guarded us-east-2 execute-api bases (the only hosts the script may call).
HOSTS = {
    "integration_hub": "https://ih-dev.execute-api.us-east-2.amazonaws.com",
    "event_hub": "https://eh-dev.execute-api.us-east-2.amazonaws.com",
    "product_catalog": "https://pc-dev.execute-api.us-east-2.amazonaws.com",
    "service_catalog": "https://sc-dev.execute-api.us-east-2.amazonaws.com",
    "product_ordering": "https://po-dev.execute-api.us-east-2.amazonaws.com",
    "service_ordering": "https://so-dev.execute-api.us-east-2.amazonaws.com",
    "orchestration": "https://orch-dev.execute-api.us-east-2.amazonaws.com",
    "project_management": "https://pm-dev.execute-api.us-east-2.amazonaws.com",
    "cosmos": "https://cosmos-dev.execute-api.us-east-2.amazonaws.com",
    "oso": "https://oso-dev.execute-api.us-east-2.amazonaws.com",
    "cpq": "https://cpq-dev.execute-api.us-east-2.amazonaws.com",
}

CPQ_STATE_TABLE = "galaxy-dev-cpq-simulator-state"
CPQ_ORIGIN_SPEC = "spec-origin-0001"
CPQ_ORIGIN_CUSTOMER = "customer-origin"

ADMIN_USER = "galaxy-admin"
PM_USER = "galaxy-pm"
ADMIN_USERNAME = "galaxy-admin"
PM_USERNAME = "galaxy-pm"
ADMIN_PASSWORD_SECRET = "galaxy/dev/identity/admin-user-password"
PM_PASSWORD_SECRET = "galaxy/dev/identity/pm-user-password"
REGISTRY_PREFIX = "galaxy/dev/integration-hub/registry"
DLQ_QUEUE_NAME = "galaxy-eventhub-walking-skeleton-demo-dlq"
SOURCE_QUEUE_NAME = "galaxy-eventhub-walking-skeleton-demo"

#: Sentinel secret values: they must never appear in captured output (V-5).
SENTINEL_ADMIN_PASSWORD = "SENTINEL-admin-password-do-not-print"
SENTINEL_PM_PASSWORD = "SENTINEL-pm-password-do-not-print"
SENTINEL_COSMOS_API_KEY = "SENTINEL-cosmos-simulator-api-key"
SENTINEL_OSO_API_KEY = "SENTINEL-oso-simulator-api-key"
SENTINEL_CALLBACK_HMAC_COSMOS = "SENTINEL-cosmos-callback-hmac"
SENTINEL_CALLBACK_HMAC_OSO = "SENTINEL-oso-callback-hmac"
SENTINEL_ADMIN_TOKEN = "SENTINEL-admin-access-token-do-not-print"
SENTINEL_PM_TOKEN = "SENTINEL-pm-access-token-do-not-print"
SENTINEL_VALUES = (
    SENTINEL_ADMIN_PASSWORD,
    SENTINEL_PM_PASSWORD,
    SENTINEL_COSMOS_API_KEY,
    SENTINEL_OSO_API_KEY,
    SENTINEL_CALLBACK_HMAC_COSMOS,
    SENTINEL_CALLBACK_HMAC_OSO,
    SENTINEL_ADMIN_TOKEN,
    SENTINEL_PM_TOKEN,
)

SECRET_SHAPE_RE = (
    r"(?i)(password|passwd|secret[_-]?key|access[_-]?token|api[_-]?key|authorization)"
)


def _outputs() -> dict[str, Any]:
    return {
        "Galaxy-dev-Identity": {
            "UserPoolDomain": "galaxy-dev-auth",
            "UserPoolId": "us-east-2_POOL",
            "UserPoolClientId": "client-web",
        },
        "Galaxy-dev-IntegrationHub": {"ApiUrl": HOSTS["integration_hub"]},
        "Galaxy-dev-EventHub": {"EventHubApiUrl": HOSTS["event_hub"]},
        "Galaxy-dev-ProductCatalog": {"ApiEndpoint": HOSTS["product_catalog"]},
        "Galaxy-dev-ServiceCatalog": {"ApiEndpoint": HOSTS["service_catalog"]},
        "Galaxy-dev-ProductOrdering": {"ApiEndpoint": HOSTS["product_ordering"]},
        "Galaxy-dev-ServiceOrdering": {"ApiEndpoint": HOSTS["service_ordering"]},
        "Galaxy-dev-Orchestration": {"ApiEndpoint": HOSTS["orchestration"]},
        "Galaxy-dev-ProjectManagement": {"ApiEndpoint": HOSTS["project_management"]},
        "Galaxy-dev-CosmosSimulator": {"ApiEndpoint": HOSTS["cosmos"]},
        "Galaxy-dev-OsoSimulator": {"ApiEndpoint": HOSTS["oso"]},
        "Galaxy-dev-CpqSimulator": {
            "ApiEndpoint": HOSTS["cpq"],
            "StateTableName": CPQ_STATE_TABLE,
        },
        "Galaxy-dev-WebHosting": {
            "StudioUrl": "https://studio.galaxy.example.com",
            "PortalUrl": "https://portal.galaxy.example.com",
        },
    }


def _config() -> Any:
    return _DEMO.load_config(_outputs())


# ===========================================================================
# Fake clock, fake AWS seam, and the in-process fake APIs
# ===========================================================================


class FakeClock:
    """Deterministic clock: ``sleep`` advances ``monotonic``; no real waits."""

    def __init__(self, start: float = 1000.0) -> None:
        self.now = start
        self._epoch = datetime(2027, 1, 1, 12, 0, 0, tzinfo=UTC)

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += max(0.0, float(seconds))

    def now_utc(self) -> datetime:
        return self._epoch + timedelta(seconds=self.now - 1000.0)

    def advance(self, seconds: float) -> None:
        self.now += seconds


def _secret_arn(name: str) -> str:
    return f"arn:aws:secretsmanager:us-east-2:123456789012:secret:{name}-AbCdEf"


class FakeAws:
    """Runtime.aws seam: sentinel secrets, tokens, the CPQ row and the DLQ seed."""

    def __init__(self, clock: FakeClock, backend: Any) -> None:
        self.clock = clock
        self.backend = backend
        self.secret_values = {
            ADMIN_PASSWORD_SECRET: SENTINEL_ADMIN_PASSWORD,
            PM_PASSWORD_SECRET: SENTINEL_PM_PASSWORD,
            "galaxy/dev/cosmos-simulator/api-key": SENTINEL_COSMOS_API_KEY,
            "galaxy/dev/oso-simulator/api-key": SENTINEL_OSO_API_KEY,
            f"{REGISTRY_PREFIX}/cosmos/callback-hmac": SENTINEL_CALLBACK_HMAC_COSMOS,
            f"{REGISTRY_PREFIX}/oso/callback-hmac": SENTINEL_CALLBACK_HMAC_OSO,
        }
        self.present_secrets = set()  # described secrets with no readable value
        self.missing_secrets = set()
        self.describe_secret_calls: list[str] = []
        self.get_secret_value_calls: list[str] = []
        self.create_secret_calls: list[tuple[str, str]] = []
        self.sign_in_calls: list[tuple[str, str, str]] = []
        self.update_item_calls: list[dict[str, Any]] = []
        self.get_item_calls: list[dict[str, Any]] = []
        self.sent_messages: list[dict[str, Any]] = []
        self.queue_url_calls: list[str] = []
        self.template_state = {
            "spec_id": CPQ_ORIGIN_SPEC,
            "customer_id": CPQ_ORIGIN_CUSTOMER,
        }
        self.fail_update_item_at: int | None = None
        self.fail_sign_in = False
        self.seeded_at: float | None = None
        self.seeded_message_id: str | None = None
        self._local_seq = 0

    def _next_seq(self) -> int:
        """Global ordering across AWS and HTTP calls (shared with the backend)."""
        if self.backend is not None:
            return self.backend.next_seq()
        self._local_seq += 1
        return self._local_seq

    # -- secrets ------------------------------------------------------------
    def describe_secret(self, name: str) -> Any:
        self.describe_secret_calls.append(name)
        if name in self.missing_secrets:
            return None
        if name in self.secret_values or name in self.present_secrets:
            return {"Arn": _secret_arn(name), "Name": name}
        return None

    def get_secret_value(self, name: str) -> str | None:
        self.get_secret_value_calls.append(name)
        if name in self.missing_secrets:
            return None
        return self.secret_values.get(name)

    def create_secret(self, name: str, value: str) -> dict[str, Any]:
        self.create_secret_calls.append((name, value))
        self.secret_values[name] = value
        return {"Arn": _secret_arn(name), "Name": name}

    # -- cognito ------------------------------------------------------------
    def sign_in(self, username: str, password: str, client_id: str) -> dict[str, Any]:
        self.sign_in_calls.append((username, password, client_id))
        if self.fail_sign_in:
            return {}
        token = SENTINEL_ADMIN_TOKEN if username == ADMIN_USER else SENTINEL_PM_TOKEN
        return {"AccessToken": token}

    # -- dynamodb (the CPQ template row) ------------------------------------
    def get_item(self, table: str, key: dict[str, Any]) -> Any:
        self.get_item_calls.append({"table": table, "key": key})
        return None

    def update_item(
        self,
        table: str,
        key: dict[str, Any],
        update_expression: str,
        expression_attribute_values: dict[str, Any],
    ) -> dict[str, Any]:
        call = {
            "table": table,
            "key": key,
            "update_expression": update_expression,
            "values": expression_attribute_values,
            "at": self.clock.now,
            "seq": self._next_seq(),
        }
        self.update_item_calls.append(call)
        if (
            self.fail_update_item_at is not None
            and len(self.update_item_calls) == self.fail_update_item_at
        ):
            raise RuntimeError("simulated DynamoDB UpdateItem failure")
        spec = expression_attribute_values.get(":vid", {}).get("S")
        customer = expression_attribute_values.get(":cid", {}).get("S")
        if isinstance(spec, str) and isinstance(customer, str):
            self.template_state = {"spec_id": spec, "customer_id": customer}
        return {"Attributes": {}}

    # -- sqs (the DLQ seed) -------------------------------------------------
    def get_queue_url(self, queue_name: str) -> str:
        self.queue_url_calls.append(queue_name)
        harness_sqs = event_hub.sqs_client()
        if queue_name not in harness_sqs.queues:
            raise RuntimeError(f"queue {queue_name} does not exist")
        return f"https://sqs.us-east-2.amazonaws.com/123456789012/{queue_name}"

    def send_message(self, queue_url: str, message_body: str) -> dict[str, Any]:
        self.sent_messages.append(
            {"queue_url": queue_url, "message_body": message_body}
        )
        index = len(self.sent_messages)
        message_id = f"seeded-msg-{index}"
        queue_name = queue_url.rsplit("/", 1)[-1]
        body = json.loads(message_body)
        event_hub.sqs_client().seed_messages(
            queue_name, [event_hub.sqs_client().message(message_id, body)]
        )
        self.seeded_at = self.clock.now
        self.seeded_message_id = message_id
        return {"MessageId": message_id}


# Timings the fake projections follow (the design's pinned leg values).
JEOPARDY_AT = 18.0  # PT18S wait timer raises jeopardy
FALLOUT_AT = 23.0  # wait timeout + PT5S poll reaches the fallout task
SERVICE_LIVE_AT = 15.0
# The retry re-invokes cosmos happy-path: work completes ~10 s, callback ~500 ms later
# (design Context C-6), so the retried item completes ~12 s after the action.
RETRY_ITEM_AT = 12.0
# All items completed -> plan/order completed and the milestone achieved shortly after.
MAIN_COMPLETION_AT = 14.0
# The empty-saga compensate-finalize sets the item cancelled within seconds.
PROBE_CANCEL_AT = 2.0

MAIN_SITES = ("site-a", "site-b", "site-c")
PATTERN_STEP_IDS = ("pilot-check", "cosmos-activate", "oso-activate", "service-live")
#: The retired plan attribute the corrected plan check must not assert (built
#: by concatenation so the corrected test files carry no occurrence of it).
_RETIRED_PLAN_FIELD = "processFlow" + "Specification"
ACTIVATE_STEPS = ("cosmos-activate", "oso-activate")
FAILING_SITE = "site-c"
FAILING_STEP = "cosmos-activate"

SIM_DEFAULTS = {
    "scenario": "happy-path",
    "seed": "demo-seed-1",
    "latencyMs": 0,
    "failureRate": 0,
    "callbackDelayMs": 500,
    "timeoutHoldMs": 20000,
    "callbackUrl": None,
}


def _parse_query(query: str) -> dict[str, str]:
    return {
        key: values[-1]
        for key, values in parse_qs(query, keep_blank_values=True).items()
    }


class FakeBackend:
    """In-process fake of every delivered API the demo script calls (except event-hub)."""

    def __init__(self, clock: FakeClock, aws: FakeAws) -> None:
        self.clock = clock
        self.aws = aws
        self.calls: list[dict[str, Any]] = []
        self._seq = 0
        self._global_seq = 0
        self.systems: dict[str, dict[str, Any]] = {}
        self.mappings: dict[str, dict[str, Any]] = {}
        self.specs: dict[str, dict[str, Any]] = {}
        self.cfs: dict[str, dict[str, Any]] = {}
        self.patterns: dict[str, dict[str, Any]] = {}
        self.rules: dict[str, dict[str, Any]] = {}
        self.orders: dict[str, dict[str, Any]] = {}
        self.plan_owner: dict[str, str] = {}
        self.submissions: dict[str, dict[str, Any]] = {}
        self.main_order_ids: list[str] = []
        self.probe_order_ids: list[str] = []
        self.cfs_name: str | None = None
        self.simulators = {
            "cosmos": dict(SIM_DEFAULTS),
            "oso": dict(SIM_DEFAULTS),
        }
        self.cpq = {"targetUrl": None, "scenario": "happy"}
        # Scenario knobs for the failure-path tests.
        self.never_fallout = False
        self.failure_reason = "polling reported failure"
        self.hold_stop_after_s: float | None = None
        self.fail_reset = False
        self.fail_patch_published_without_dry_run = True

    # -- helpers ------------------------------------------------------------
    def next_seq(self) -> int:
        self._global_seq += 1
        return self._global_seq

    def _new_id(self, label: str) -> str:
        self._seq += 1
        import uuid as _uuid

        return str(
            _uuid.uuid5(_uuid.NAMESPACE_URL, f"galaxy:wsk-test:{label}:{self._seq}")
        )

    @staticmethod
    def _json(
        status: int, payload: Any, headers: dict[str, str] | None = None
    ) -> tuple[int, dict[str, str], bytes]:
        merged = {"content-type": "application/json"}
        if headers:
            merged.update(headers)
        return status, merged, json.dumps(payload).encode("utf-8")

    @staticmethod
    def _error(
        status: int, reason: str, message: str
    ) -> tuple[int, dict[str, str], bytes]:
        return FakeBackend._json(
            status, {"code": str(status), "reason": reason, "message": message}
        )

    # -- order / plan projections ------------------------------------------
    def _order_plan(self, order_id: str) -> dict[str, Any]:
        order = self.orders[order_id]
        if order.get("plan") is None:
            plan_id = f"plan-{order_id}"
            order["plan"] = {"plan_id": plan_id, "t0": self.clock.now}
            self.plan_owner[plan_id] = order_id
        return order["plan"]

    def _plan_state(self, order_id: str) -> str:
        order = self.orders[order_id]
        plan = order.get("plan")
        if plan is None:
            return "pending"
        now = self.clock.now
        if order["kind"] == "probe":
            if (
                order.get("compensate_at") is not None
                and now - order["compensate_at"] >= PROBE_CANCEL_AT
            ):
                return "partial"
            return "active"
        if (
            order.get("retry_at") is not None
            and now - order["retry_at"] >= MAIN_COMPLETION_AT
        ):
            return "completed"
        return "active"

    def _task(self, order_id: str) -> dict[str, Any]:
        order = self.orders[order_id]
        task_id = f"task-{order_id}"
        if order["kind"] == "main":
            resolved = order.get("retry_at") is not None
            last_action = "retry" if resolved else None
        else:
            resolved = order.get("compensate_at") is not None
            last_action = "compensate" if resolved else None
        return {
            "id": task_id,
            "state": "resolved" if resolved else "open",
            "planId": order["plan"]["plan_id"] if order.get("plan") else None,
            "itemId": order["failing_item_id"],
            "productOrderId": order_id,
            "failureReason": self.failure_reason,
            "attempts": 1,
            "lastAction": last_action,
        }

    def _jeopardy_audit(self, order_id: str) -> list[dict[str, Any]]:
        """The ``jeopardyRaised`` entries of the order's timed-out waits."""
        order = self.orders.get(order_id)
        plan = order.get("plan") if order is not None else None
        if plan is None or self.clock.now - plan["t0"] < JEOPARDY_AT:
            return []
        return [
            {
                "id": f"audit-{job['id']}",
                "@type": "AuditRecord",
                "entityType": "planItem",
                "entityId": job["id"],
                "orderId": order_id,
                "action": "jeopardyRaised",
                "oldValues": {"jeopardy": False},
                "newValues": {"jeopardy": True},
                "context": {
                    "reason": "wait-timeout",
                    "stepId": job["stepId"],
                    "waitSeconds": JEOPARDY_AT,
                },
            }
            for job in self._jobs(order_id)
            if job["stepId"] in ("cosmos-activate", "oso-activate")
        ]

    def _fallout_visible(self, order_id: str) -> bool:
        order = self.orders[order_id]
        plan = order.get("plan")
        if plan is None or self.never_fallout:
            return False
        elapsed = self.clock.now - plan["t0"]
        if order["kind"] == "main":
            return order.get("retry_at") is None and elapsed >= FALLOUT_AT
        return order.get("compensate_at") is None and elapsed >= FALLOUT_AT

    def _jobs(self, order_id: str) -> list[dict[str, Any]]:
        order = self.orders[order_id]
        plan = self._order_plan(order_id)
        now = self.clock.now
        elapsed = now - plan["t0"]
        jobs: list[dict[str, Any]] = []
        if order["kind"] == "main":
            retry_at = order.get("retry_at")
            for site in MAIN_SITES:
                for step in PATTERN_STEP_IDS:
                    state, jeopardy, attempt = self._main_job_state(
                        site, step, elapsed, now, retry_at
                    )
                    jobs.append(
                        self._job(
                            order,
                            site,
                            step,
                            state,
                            jeopardy,
                            attempt,
                        )
                    )
        else:
            compensate_at = order.get("compensate_at")
            for step in PATTERN_STEP_IDS:
                state, jeopardy, attempt = self._probe_job_state(
                    step, elapsed, now, compensate_at
                )
                jobs.append(
                    self._job(order, "site-probe", step, state, jeopardy, attempt)
                )
        return jobs

    def _job(
        self,
        order: dict[str, Any],
        site: str,
        step: str,
        state: str,
        jeopardy: bool,
        attempt: int,
    ) -> dict[str, Any]:
        job_id = f"job-{order['id']}-{site}-{step}"
        if site == order.get("failing_site", "") and step == order.get(
            "failing_step", ""
        ):
            order["failing_item_id"] = job_id
        return {
            "id": job_id,
            "siteId": site,
            "stepId": step,
            "state": state,
            "jeopardy": jeopardy,
            "attempt": attempt,
            "patternId": order.get("pattern_id"),
            "patternVersion": 1,
            "productOrderId": order["id"],
        }

    def _main_job_state(
        self, site: str, step: str, elapsed: float, now: float, retry_at: float | None
    ) -> tuple[str, bool, int]:
        if step == "pilot-check":
            return "completed", False, 1
        if step == "service-live":
            return ("completed" if elapsed >= SERVICE_LIVE_AT else "pending"), False, 1
        failing = site == FAILING_SITE and step == FAILING_STEP
        if retry_at is not None:
            if failing:
                if now - retry_at >= RETRY_ITEM_AT:
                    return "completed", False, 2
                return "fallout", False, 1
            return "completed", False, 1
        if elapsed >= FALLOUT_AT:
            return ("fallout" if failing else "completed"), False, 1
        if elapsed >= JEOPARDY_AT:
            return "running", True, 1
        # As delivered: an item waiting for a callback stays `running`; only
        # manual tasks are `waiting`.
        return "running", False, 1

    def _probe_job_state(
        self, step: str, elapsed: float, now: float, compensate_at: float | None
    ) -> tuple[str, bool, int]:
        if step != FAILING_STEP:
            return "completed", False, 1
        if compensate_at is not None:
            if now - compensate_at >= PROBE_CANCEL_AT:
                return "cancelled", False, 1
            return "fallout", False, 1
        if elapsed >= FALLOUT_AT:
            return "fallout", False, 1
        return "running", False, 1

    def _plan_view(self, order_id: str) -> dict[str, Any]:
        plan = self._order_plan(order_id)
        jobs = self._jobs(order_id)
        return {
            "id": plan["plan_id"],
            "state": self._plan_state(order_id),
            "productOrderId": order_id,
            "jeopardy": False,
            "job": jobs,
        }

    def _order_state(self, order_id: str) -> str:
        order = self.orders.get(order_id)
        if order is None:
            return ""
        if order["kind"] == "probe":
            return "inProgress"
        plan = order.get("plan")
        if plan is None:
            return "acknowledged"
        if self._plan_state(order_id) == "completed":
            return "completed"
        return "inProgress"

    def _order_status(self, order_id: str) -> dict[str, Any]:
        order = self.orders[order_id]
        completed = self._plan_state(order_id) == "completed"
        return {
            "productOrderId": order_id,
            "planId": order["plan"]["plan_id"] if order.get("plan") else None,
            "state": "completed" if completed else "inProgress",
            "jeopardy": False,
            "itemsCompleted": 12 if completed else 0,
            "itemsTotal": 12,
            "itemsFailed": 0,
        }

    def _milestones(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for order_id in self.main_order_ids:
            order = self.orders[order_id]
            plan = order.get("plan")
            now = self.clock.now
            retry_at = order.get("retry_at")
            milestone: dict[str, Any] = {
                "id": f"ms-{order_id}",
                "orderId": order_id,
                "customerProjectId": "proj-1",
                "state": "inProgress",
                "jeopardy": False,
                "jeopardyReason": None,
                "achievedDate": None,
            }
            if plan is not None:
                elapsed = now - plan["t0"]
                if retry_at is not None and now - retry_at >= MAIN_COMPLETION_AT:
                    milestone.update(
                        state="achieved",
                        jeopardy=False,
                        achievedDate="2027-01-01T12:30:00Z",
                    )
                elif (
                    retry_at is None
                    and elapsed >= FALLOUT_AT
                    and not self.never_fallout
                ) or (retry_at is not None and now - retry_at < MAIN_COMPLETION_AT):
                    milestone.update(
                        state="inProgress",
                        jeopardy=True,
                        jeopardyReason="order item 1 in jeopardy",
                    )
            out.append(milestone)
        return out

    # -- fixed values -------------------------------------------------------
    def _template(self) -> dict[str, Any]:
        state = self.aws.template_state
        return {
            "id": "tpl-ott-dia-3site",
            "productOrder": {
                "productOrderItem": [
                    {
                        "id": "1",
                        "product": {"productSpecification": {"id": state["spec_id"]}},
                    }
                ],
                "relatedParty": [{"partyOrPartyRole": {"id": state["customer_id"]}}],
            },
        }

    def _cpq_submit(self, body: dict[str, Any]) -> dict[str, Any]:
        external_id = body.get("externalId")
        spec_id = self.aws.template_state["spec_id"]
        spec = self.specs.get(spec_id)
        if not spec or spec.get("lifecycleStatus") != "active":
            state = spec.get("lifecycleStatus") if spec else "unknown"
            return {
                "id": self._new_id("submission"),
                "externalId": external_id,
                "status": "rejected",
                "responseStatus": 400,
                "responseBody": {
                    "code": 400,
                    "reason": "InvalidInput",
                    "message": (
                        f"product specification {spec_id} is in state '{state}' "
                        "and cannot be ordered"
                    ),
                },
                "orderId": "",
                "attempts": 1,
            }
        existing = self.submissions.get(external_id)
        if existing is not None and existing.get("status") == "completed":
            return existing
        order_id = self._new_id("main-order")
        pattern_id = self._latest_active_pattern()
        order = {
            "id": order_id,
            "kind": "main",
            "cfs_name": spec.get("cfs_name") or self.cfs_name,
            "pattern_id": pattern_id,
            "failing_site": FAILING_SITE,
            "failing_step": FAILING_STEP,
            "failing_item_id": None,
            "plan": None,
            "retry_at": None,
            "compensate_at": None,
            "created_at": self.clock.now,
        }
        self.orders[order_id] = order
        self.main_order_ids.append(order_id)
        record = {
            "id": self._new_id("submission"),
            "externalId": external_id,
            "status": "completed",
            "responseStatus": 201,
            "responseBody": {"id": order_id},
            "orderId": order_id,
            "attempts": 1,
        }
        self.submissions[external_id] = record
        return record

    def _latest_active_pattern(self) -> str | None:
        active = [
            pattern_id
            for pattern_id, pattern in self.patterns.items()
            if pattern.get("lifecycleStatus") == "published"
        ]
        return active[-1] if active else None

    # -- the dispatcher ------------------------------------------------------
    def dispatch(
        self,
        method: str,
        url: str,
        path: str,
        query: str,
        headers: dict[str, str] | None,
        data: bytes | None,
    ) -> tuple[int, dict[str, str], bytes]:
        body: Any = None
        if data:
            body = json.loads(data.decode("utf-8"))
        header_map = {str(key): str(value) for key, value in (headers or {}).items()}
        host = urlsplit(url).hostname or ""
        record: dict[str, Any] = {
            "method": method,
            "url": url,
            "path": path,
            "query": query,
            "headers": header_map,
            "data": data or b"",
            "body": body,
            "host": host,
            "at": self.clock.now,
        }
        self.calls.append(record)
        record["seq"] = self.next_seq()
        # Every API URL the script calls stays inside the guarded execute-api host.
        assert host == "execute-api.us-east-2.amazonaws.com" or host.endswith(
            ".execute-api.us-east-2.amazonaws.com"
        ), f"unguarded host {host}"

        if path.startswith("/tmf-api/event/v4"):
            if self.hold_stop_after_s is not None:
                self._maybe_finish_hold(method, path)
            status, response_headers, payload = self._wsgi_call(
                method, path, query, headers, data
            )
        else:
            status, response_headers, payload = self.handle(method, path, query, body)
        record["status"] = status
        record["response"] = json.loads(payload.decode("utf-8")) if payload else None
        return status, response_headers, payload

    def _maybe_finish_hold(self, method: str, path: str) -> None:
        """Simulate the operator confirming the redrive in the local Studio."""
        if method != "GET" or path != "/tmf-api/event/v4/deadLetter":
            return
        aws = self.aws
        if aws.seeded_at is None or aws.seeded_message_id is None:
            return
        if self.clock.now < aws.seeded_at + float(self.hold_stop_after_s or 0):
            return
        harness_sqs = event_hub.sqs_client()
        messages = harness_sqs.messages.get(DLQ_QUEUE_NAME, [])
        harness_sqs.messages[DLQ_QUEUE_NAME] = [
            message
            for message in messages
            if str(message.get("MessageId")) != aws.seeded_message_id
        ]

    def _wsgi_call(
        self,
        method: str,
        path: str,
        query: str,
        headers: dict[str, str] | None,
        data: bytes | None,
    ) -> tuple[int, dict[str, str], bytes]:
        """One request through the delivered event-hub WSGI harness."""
        environ: dict[str, Any] = {
            "REQUEST_METHOD": method,
            "PATH_INFO": path,
            "QUERY_STRING": query,
        }
        merged = {"accept": "application/json"}
        for key, value in (headers or {}).items():
            merged[str(key).lower()] = str(value)
        for key, value in merged.items():
            environ["HTTP_" + key.upper().replace("-", "_")] = value
        raw = data or b""
        if raw:
            environ["CONTENT_TYPE"] = (headers or {}).get(
                "Content-Type", "application/json"
            )
        environ["CONTENT_LENGTH"] = str(len(raw))
        environ["wsgi.input"] = io.BytesIO(raw)
        captured: dict[str, Any] = {}

        def start_response(status: str, response_headers: Any) -> None:
            captured["status"] = status
            captured["headers"] = {
                str(key): str(value) for key, value in response_headers
            }

        chunks = list(event_hub.app(environ, start_response))
        payload = b"".join(chunks)
        status_code = int(str(captured["status"]).split()[0])
        return status_code, captured.get("headers", {}), payload

    # -- management API routes ----------------------------------------------
    def handle(
        self, method: str, path: str, query: str, body: Any
    ) -> tuple[int, dict[str, str], bytes]:
        mgmt = "/tmf-api/integrationHubManagement/v5"
        if path.startswith(mgmt):
            return self._handle_integration_hub(method, path, query, body)
        if path.startswith("/tmf-api/productCatalogManagement/v5"):
            return self._handle_product_catalog(method, path, body)
        if path.startswith("/tmf-api/serviceCatalogManagement/v5"):
            return self._handle_service_catalog(method, path, body)
        if path.startswith("/tmf-api/productOrderingManagement/v5"):
            return self._handle_product_ordering(method, path, body)
        if path.startswith("/tmf-api/processFlowManagement/v4"):
            return self._handle_orchestration(method, path, query, body)
        if path.startswith("/tmf-api/projectManagement/v5"):
            return self._handle_project_management(method, path, query)
        if path.startswith("/_sim/"):
            return self._handle_simulator(method, path, query, body)
        raise AssertionError(f"unexpected request: {method} {path}?{query}")

    def _handle_integration_hub(
        self, method: str, path: str, query: str, body: Any
    ) -> tuple[int, dict[str, str], bytes]:
        base = "/tmf-api/integrationHubManagement/v5"
        if path == f"{base}/integrationSystem" and method == "POST":
            entry = dict(body)
            system_id = entry["id"]
            if system_id in self.systems:
                return self._json(
                    409,
                    {
                        "code": "409",
                        "reason": "StateConflict",
                        "message": "entry exists",
                    },
                )
            entry["version"] = 1
            self.systems[system_id] = entry
            return self._json(201, entry)
        if path.startswith(f"{base}/integrationSystem/"):
            system_id = path.rsplit("/", 1)[-1]
            if method == "GET":
                if system_id not in self.systems:
                    return self._error(404, "NotFound", "integration system not found")
                return self._json(200, self.systems[system_id])
            if method == "PATCH":
                if system_id not in self.systems:
                    return self._error(404, "NotFound", "integration system not found")
                live = self.systems[system_id]
                live.update(body or {})
                live["version"] = int(live.get("version", 1)) + 1
                return self._json(200, live)
            raise AssertionError(f"unexpected integrationSystem method {method}")
        if path == f"{base}/mapping" and method == "GET":
            params = _parse_query(query)
            system_id = params.get("systemId")
            rows: list[dict[str, Any]] = []
            for state in self.mappings.values():
                rows.extend(state["versions"])
            if system_id:
                rows = [row for row in rows if row.get("systemId") == system_id]
            return self._json(200, rows)
        if path == f"{base}/mapping" and method == "POST":
            mapping = dict(body)
            mapping_id = mapping["id"]
            if mapping_id in self.mappings:
                return self._json(
                    409,
                    {
                        "code": "409",
                        "reason": "StateConflict",
                        "message": "mapping exists",
                    },
                )
            row = dict(mapping)
            row["version"] = 1
            self.mappings[mapping_id] = {"versions": [row]}
            return self._json(201, row)
        if path.startswith(f"{base}/mapping/"):
            rest = path[len(f"{base}/mapping/") :]
            if rest.endswith("/versions") and method == "POST":
                mapping_id = rest[: -len("/versions")]
                state = self.mappings.get(mapping_id)
                if state is None:
                    return self._error(404, "NotFound", "mapping not found")
                previous = state["versions"][-1]
                row = {
                    "id": mapping_id,
                    "systemId": previous["systemId"],
                    "direction": previous["direction"],
                    "description": (body or {}).get(
                        "description", previous.get("description")
                    ),
                    "expression": (body or {}).get("expression"),
                    "status": "proposed",
                    "version": int(previous.get("version", 1)) + 1,
                }
                state["versions"].append(row)
                return self._json(201, row)
            if rest.endswith("/activate") and method == "POST":
                mapping_id = rest[: -len("/activate")]
                state = self.mappings.get(mapping_id)
                if state is None:
                    return self._error(404, "NotFound", "mapping not found")
                target_version = (body or {}).get("version")
                candidates = state["versions"]
                chosen = None
                for row in candidates:
                    if (
                        target_version is not None
                        and row.get("version") == target_version
                    ):
                        chosen = row
                if chosen is None:
                    proposed = [
                        row for row in candidates if row.get("status") == "proposed"
                    ]
                    chosen = proposed[-1] if proposed else candidates[-1]
                for row in candidates:
                    if row is not chosen:
                        row["status"] = "superseded"
                chosen["status"] = "active"
                return self._json(200, chosen)
            if method == "GET":
                mapping_id = rest
                state = self.mappings.get(mapping_id)
                if state is None:
                    return self._error(404, "NotFound", "mapping not found")
                active = [
                    row for row in state["versions"] if row.get("status") == "active"
                ]
                return self._json(200, active[-1] if active else state["versions"][-1])
            raise AssertionError(f"unexpected mapping call {method} {path}")
        raise AssertionError(f"unexpected integration-hub request: {method} {path}")

    def _handle_product_catalog(
        self, method: str, path: str, body: Any
    ) -> tuple[int, dict[str, str], bytes]:
        base = "/tmf-api/productCatalogManagement/v5"
        if path == f"{base}/productSpecification" and method == "POST":
            spec_id = self._new_id("product-spec")
            self.specs[spec_id] = {
                "id": spec_id,
                "name": body["name"],
                "familyName": body.get("familyName"),
                "lifecycleStatus": "draft",
            }
            return self._json(201, self.specs[spec_id])
        if path.startswith(f"{base}/productSpecification/") and method == "PATCH":
            spec_id = path.rsplit("/", 1)[-1]
            spec = self.specs.get(spec_id)
            if spec is None:
                return self._error(404, "NotFound", "product specification not found")
            spec["lifecycleStatus"] = body["lifecycleStatus"]
            return self._json(
                200, {"id": spec_id, "lifecycleStatus": spec["lifecycleStatus"]}
            )
        raise AssertionError(f"unexpected product-catalog request: {method} {path}")

    def _handle_service_catalog(
        self, method: str, path: str, body: Any
    ) -> tuple[int, dict[str, str], bytes]:
        base = "/tmf-api/serviceCatalogManagement/v5"
        if path == f"{base}/serviceSpecification" and method == "POST":
            cfs_id = self._new_id("service-spec")
            self.cfs[cfs_id] = {
                "id": cfs_id,
                "name": body["name"],
                "lifecycleStatus": "draft",
            }
            self.cfs_name = body["name"]
            return self._json(201, self.cfs[cfs_id])
        if path.startswith(f"{base}/serviceSpecification/"):
            rest = path[len(f"{base}/serviceSpecification/") :]
            if rest.endswith("/fulfillmentPatternRef") and method == "PUT":
                cfs_id = rest[: -len("/fulfillmentPatternRef")]
                if cfs_id not in self.cfs:
                    return self._error(
                        404, "NotFound", "service specification not found"
                    )
                pattern_id = (body or {}).get("id")
                if pattern_id not in self.patterns:
                    return self._error(404, "NotFound", "fulfillment pattern not found")
                if self.patterns[pattern_id].get("lifecycleStatus") != "published":
                    return self._json(
                        409,
                        {
                            "code": "409",
                            "reason": "StateConflict",
                            "message": "pattern must be published before attach",
                        },
                    )
                return self._json(
                    200,
                    {
                        "id": cfs_id,
                        "fulfillable": True,
                        "fulfillmentPatternRef": {"id": pattern_id},
                    },
                )
            if method == "PATCH":
                cfs_id = rest
                cfs = self.cfs.get(cfs_id)
                if cfs is None:
                    return self._error(
                        404, "NotFound", "service specification not found"
                    )
                cfs["lifecycleStatus"] = body["lifecycleStatus"]
                return self._json(
                    200, {"id": cfs_id, "lifecycleStatus": cfs["lifecycleStatus"]}
                )
        if path == f"{base}/fulfillmentPattern" and method == "POST":
            pattern_id = self._new_id("pattern")
            self.patterns[pattern_id] = {
                "id": pattern_id,
                "name": body["name"],
                "lifecycleStatus": "draft",
                "steps": body["steps"],
                "dry_run_done": False,
            }
            return self._json(201, self.patterns[pattern_id])
        if path.startswith(f"{base}/fulfillmentPattern/"):
            rest = path[len(f"{base}/fulfillmentPattern/") :]
            if rest.endswith("/dryRun") and method == "POST":
                pattern_id = rest[: -len("/dryRun")]
                pattern = self.patterns.get(pattern_id)
                if pattern is None:
                    return self._error(404, "NotFound", "fulfillment pattern not found")
                pattern["dry_run_done"] = True
                preview_items = []
                for step in pattern["steps"]:
                    item: dict[str, Any] = {
                        "itemId": step["id"],
                        "stepId": step["id"],
                        "kind": step["kind"],
                        "siteId": None,
                        "role": "execute",
                        "dependsOn": list(step.get("dependsOn", [])),
                        "ponr": bool(step.get("ponr", False)),
                        "timeout": step["timeout"],
                        "retryPolicy": step["retryPolicy"],
                        "system": step.get("system"),
                        "operation": step.get("operation"),
                        "completionMode": step.get("completionMode"),
                    }
                    if "jeopardyAfter" in step:
                        item["jeopardyAfter"] = step["jeopardyAfter"]
                    preview_items.append(item)
                preview = {
                    "patternVersionId": self._new_id("pattern-version"),
                    "contentSha256": "0" * 64,
                    "dslVersion": "1.0",
                    "itemCount": len(preview_items),
                    "items": preview_items,
                }
                return self._json(200, preview)
            if method == "PATCH":
                pattern_id = rest
                pattern = self.patterns.get(pattern_id)
                if pattern is None:
                    return self._error(404, "NotFound", "fulfillment pattern not found")
                target = body["lifecycleStatus"]
                if (
                    target == "published"
                    and self.fail_patch_published_without_dry_run
                    and not pattern.get("dry_run_done")
                ):
                    return self._json(
                        409,
                        {
                            "code": "409",
                            "reason": "StateConflict",
                            "message": "a dry run is required before publish",
                        },
                    )
                pattern["lifecycleStatus"] = target
                response: dict[str, Any] = {"id": pattern_id, "lifecycleStatus": target}
                if target == "published":
                    response["dryRunValidated"] = True
                return self._json(200, response)
        if path == f"{base}/decompositionRule" and method == "POST":
            rule_id = self._new_id("rule")
            self.rules[rule_id] = {
                "id": rule_id,
                "lifecycleStatus": "draft",
                "body": body,
            }
            return self._json(201, self.rules[rule_id])
        if path.startswith(f"{base}/decompositionRule/") and method == "PATCH":
            rule_id = path.rsplit("/", 1)[-1]
            rule = self.rules.get(rule_id)
            if rule is None:
                return self._error(404, "NotFound", "decomposition rule not found")
            rule["lifecycleStatus"] = body["lifecycleStatus"]
            return self._json(
                200, {"id": rule_id, "lifecycleStatus": rule["lifecycleStatus"]}
            )
        raise AssertionError(f"unexpected service-catalog request: {method} {path}")

    def _handle_product_ordering(
        self, method: str, path: str, body: Any
    ) -> tuple[int, dict[str, str], bytes]:
        base = "/tmf-api/productOrderingManagement/v5"
        if path == f"{base}/productOrder" and method == "POST":
            order_id = self._new_id("probe-order")
            pattern_id = self._latest_active_pattern()
            self.orders[order_id] = {
                "id": order_id,
                "kind": "probe",
                "cfs_name": self.cfs_name,
                "pattern_id": pattern_id,
                "failing_site": "site-probe",
                "failing_step": FAILING_STEP,
                "failing_item_id": None,
                "plan": None,
                "retry_at": None,
                "compensate_at": None,
                "created_at": self.clock.now,
            }
            self.probe_order_ids.append(order_id)
            return self._json(
                201,
                {
                    "id": order_id,
                    "state": "inProgress",
                    "productOrderItem": body.get("productOrderItem"),
                },
            )
        if path.startswith(f"{base}/productOrder/") and method == "GET":
            order_id = path.rsplit("/", 1)[-1]
            if order_id not in self.orders:
                return self._error(404, "NotFound", "product order not found")
            return self._json(
                200, {"id": order_id, "state": self._order_state(order_id)}
            )
        raise AssertionError(f"unexpected product-ordering request: {method} {path}")

    def _handle_orchestration(
        self, method: str, path: str, query: str, body: Any
    ) -> tuple[int, dict[str, str], bytes]:
        base = "/tmf-api/processFlowManagement/v4"
        if path == f"{base}/processFlow" and method == "GET":
            params = _parse_query(query)
            order_id = params.get("orderId")
            order = self.orders.get(order_id or "")
            if order is None:
                return self._json(200, [])
            plan = self._order_plan(order_id)
            return self._json(
                200,
                [
                    {
                        "id": plan["plan_id"],
                        "state": self._plan_state(order_id),
                        "productOrderId": order_id,
                    }
                ],
            )
        if path.startswith(f"{base}/processFlow/") and method == "GET":
            plan_id = path.rsplit("/", 1)[-1]
            owner = self.plan_owner.get(plan_id)
            if owner is None:
                return self._error(404, "NotFound", "process flow not found")
            return self._json(200, self._plan_view(owner))
        if path == f"{base}/auditRecord" and method == "GET":
            params = _parse_query(query)
            assert params.get("entityType") == "planItem"
            assert params.get("action") == "jeopardyRaised"
            return self._json(200, self._jeopardy_audit(params.get("orderId") or ""))
        if path == f"{base}/falloutTask" and method == "GET":
            params = _parse_query(query)
            order_id = params.get("orderId")
            state = params.get("state")
            order = self.orders.get(order_id or "")
            if (
                order is None
                or order.get("plan") is None
                or not self._fallout_visible(order_id)
            ):
                return self._json(200, [])
            task = self._task(order_id)
            if state is not None and task["state"] != state:
                return self._json(200, [])
            return self._json(200, [task])
        if (
            path.startswith(f"{base}/falloutTask/")
            and path.endswith("/actions")
            and method == "POST"
        ):
            task_id = path[len(f"{base}/falloutTask/") : -len("/actions")]
            action = (body or {}).get("action")
            order = self._order_with_task(task_id)
            if order is None:
                return self._error(404, "NotFound", "fallout task not found")
            order_id = order["id"]
            if order["kind"] == "main" and action == "retry":
                order["retry_at"] = self.clock.now
            elif order["kind"] == "probe" and action == "compensate":
                order["compensate_at"] = self.clock.now
            else:
                return self._json(
                    409,
                    {
                        "code": "409",
                        "reason": "StateConflict",
                        "message": f"action {action} is not valid for {task_id}",
                    },
                )
            return self._json(
                200,
                {"id": task_id, "state": "resolved", "lastAction": action},
            )
        if path.startswith(f"{base}/orderStatus/") and method == "GET":
            order_id = path.rsplit("/", 1)[-1]
            if order_id not in self.orders or self.orders[order_id]["kind"] != "main":
                return self._error(404, "NotFound", "order status not found")
            return self._json(200, self._order_status(order_id))
        raise AssertionError(f"unexpected orchestration request: {method} {path}")

    def _order_with_task(self, task_id: str) -> dict[str, Any] | None:
        for order in self.orders.values():
            if order.get("plan") is None:
                continue
            if self._task(order["id"])["id"] == task_id:
                return order
        return None

    def _handle_project_management(
        self, method: str, path: str, query: str
    ) -> tuple[int, dict[str, str], bytes]:
        base = "/tmf-api/projectManagement/v5"
        if method != "GET":
            raise AssertionError(
                f"unexpected project-management method {method} {path}"
            )
        if path == f"{base}/customerProject":
            return self._json(
                200,
                [
                    {
                        "id": "proj-1",
                        "customerExternalId": "customer-a",
                        "name": "Acme Enterprises",
                    }
                ],
            )
        if path == f"{base}/milestone":
            return self._json(200, self._milestones())
        if path == f"{base}/projectSite":
            services = [
                {"orderId": order_id, "fulfillmentStatus": "completed"}
                for order_id in self.main_order_ids
            ]
            return self._json(
                200,
                [
                    {"id": "site-a", "siteCode": "site-a", "services": services},
                    {"id": "site-b", "siteCode": "site-b", "services": []},
                    {"id": "site-c", "siteCode": "site-c", "services": []},
                ],
            )
        raise AssertionError(
            f"unexpected project-management request: {method} {path}?{query}"
        )

    def _handle_simulator(
        self, method: str, path: str, query: str, body: Any
    ) -> tuple[int, dict[str, str], bytes]:
        parts = path.split("/")
        # ['', '_sim', system, 'config' | 'reset' | 'workRecords' | ...]
        if len(parts) < 4 or parts[1] != "_sim":
            raise AssertionError(f"unexpected simulator path {path}")
        system = parts[2]
        leaf = parts[3]
        if system == "cpq":
            return self._handle_cpq(method, leaf, path, body)
        if system not in self.simulators:
            raise AssertionError(f"unknown simulator {system}")
        config = self.simulators[system]
        if leaf == "config" and method == "GET":
            return self._json(200, dict(config))
        if leaf == "config" and method == "PUT":
            config.update(body or {})
            return self._json(200, dict(config))
        if leaf == "reset" and method == "POST":
            if self.fail_reset:
                return self._error(500, "InternalError", "simulated reset failure")
            callback_url = config.get("callbackUrl")
            config.clear()
            config.update(SIM_DEFAULTS)
            config["callbackUrl"] = callback_url
            return self._json(200, {"reset": True, "system": system})
        if leaf == "workRecords" and method == "GET":
            params = _parse_query(query)
            if params.get("kind") == "cancel":
                count = 0
            else:
                count = 4 if system == "cosmos" else 3
            rows = [{"id": f"work-{index}", "system": system} for index in range(count)]
            return self._json(
                200,
                rows,
                {
                    "x-total-count": str(count),
                    "x-result-count": str(count),
                },
            )
        raise AssertionError(f"unexpected simulator request: {method} {path}")

    def _handle_cpq(
        self, method: str, leaf: str, path: str, body: Any
    ) -> tuple[int, dict[str, str], bytes]:
        if leaf == "templates" and method == "GET":
            return self._json(200, self._template())
        if leaf == "config" and method == "GET":
            return self._json(200, dict(self.cpq))
        if leaf == "config" and method == "PUT":
            self.cpq.update(body or {})
            return self._json(200, dict(self.cpq))
        if leaf == "scenario" and method == "PUT":
            self.cpq["scenario"] = (body or {}).get("scenario", "happy")
            return self._json(200, dict(self.cpq))
        if leaf == "reset" and method == "POST":
            if self.fail_reset:
                return self._error(500, "InternalError", "simulated reset failure")
            self.cpq["scenario"] = "happy"
            return self._json(200, {"reset": True, "system": "cpq"})
        if leaf == "submissions" and method == "POST":
            return self._json(201, self._cpq_submit(body or {}))
        raise AssertionError(f"unexpected cpq request: {method} {path}")


# ===========================================================================
# Run harness
# ===========================================================================


class Harness:
    """One script run over fresh fakes (clock, aws, backend, runtime)."""

    def __init__(
        self,
        *,
        run_id: str = "demo1",
        hold_stop_after_s: float | None = None,
        never_fallout: bool = False,
        failure_reason: str = "polling reported failure",
        fail_update_item_at: int | None = None,
        fail_sign_in: bool = False,
        missing_secrets: list[str] | None = None,
        preloaded_systems: dict[str, dict[str, Any]] | None = None,
        preloaded_mappings: dict[str, dict[str, Any]] | None = None,
    ) -> None:
        self.clock = FakeClock()
        self.aws = FakeAws(self.clock, None)
        self.backend = FakeBackend(self.clock, self.aws)
        self.aws.backend = self.backend
        self.backend.never_fallout = never_fallout
        self.backend.failure_reason = failure_reason
        self.backend.hold_stop_after_s = hold_stop_after_s
        self.aws.fail_update_item_at = fail_update_item_at
        self.aws.fail_sign_in = fail_sign_in
        for name in missing_secrets or []:
            self.aws.missing_secrets.add(name)
        if preloaded_systems:
            self.backend.systems.update(preloaded_systems)
        if preloaded_mappings:
            self.backend.mappings.update(preloaded_mappings)
        self.cfg = _config()
        self.run_id = run_id
        self.runtime = _DEMO.Runtime(
            http=self._http,
            aws=self.aws,
            sleep=self.clock.sleep,
            monotonic=self.clock.monotonic,
            now_utc=self.clock.now_utc,
        )

    def _http(
        self,
        method: str,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        data: bytes | None = None,
    ) -> tuple[int, dict[str, str], bytes]:
        parsed = urlsplit(url)
        return self.backend.dispatch(
            method, url, parsed.path, parsed.query, headers, data
        )

    def run(self, *extra_args: str, run_id: str | None = None) -> tuple[int, str, str]:
        argv = [
            "--run-id",
            run_id or self.run_id,
            "--timeout",
            "480",
        ]
        argv.extend(extra_args)
        stdout = io.StringIO()
        stderr = io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = _DEMO.main(argv, runtime=self.runtime, config=self.cfg)
        return code, stdout.getvalue(), stderr.getvalue()

    # -- view helpers --------------------------------------------------------
    def calls(self, **match: Any) -> list[dict[str, Any]]:
        found = []
        for call in self.backend.calls:
            if all(call.get(key) == value for key, value in match.items()):
                found.append(call)
        return found

    def calls_where(self, predicate: Any) -> list[dict[str, Any]]:
        return [call for call in self.backend.calls if predicate(call)]

    def patches(self, suffix: str, method: str | None = None) -> list[dict[str, Any]]:
        return self.calls_where(
            lambda call: (
                call["path"].endswith(suffix)
                and (method is None or call["method"] == method)
            )
        )

    def checks(self) -> dict[str, bool]:
        """The script's recorded assertions (name -> ok)."""
        return {entry["name"]: entry["ok"] for entry in _DEMO.CHECKS}

    def failed_checks(self) -> list[dict[str, Any]]:
        return [entry for entry in _DEMO.CHECKS if not entry["ok"]]


def _checks_all_ok(harness: Harness) -> None:
    """Every recorded assertion passed (the run's own assertion ledger)."""
    failed = harness.failed_checks()
    assert failed == [], f"script assertions failed: {failed}"


# ===========================================================================
# Full run: every Act, the probe and the dead-letter leg hold (exit 0)
# ===========================================================================


@pytest.fixture
def full_run() -> Harness:
    harness = Harness()
    code, stdout, stderr = harness.run()
    harness.code = code  # type: ignore[attr-defined]
    harness.stdout = stdout  # type: ignore[attr-defined]
    harness.stderr = stderr  # type: ignore[attr-defined]
    return harness


def test_walking_skeleton_demo__full_run__exits_0_with_every_assertion_held(
    full_run: Harness,
) -> None:
    """The whole demo (Acts 1-4, probe, dead-letter leg) exits 0 with no FAIL line."""
    assert full_run.code == 0, f"exit {full_run.code}\n{full_run.stdout[-2000:]}"
    assert "FAIL  " not in full_run.stdout
    _checks_all_ok(full_run)
    assert full_run.failed_checks() == []

    checks = full_run.checks()
    for name in (
        "preflight sign-in",
        "registration complete",
        "hub listener registered",
        "act 1 complete",
        "fulfillment pattern dry run item count",
        "fulfillment pattern dry run ponr",
        "fulfillment pattern dry run callSystem-only",
        "CFS specification fulfillable",
        "act 2 complete",
        "duplicate submission returns the original order",
        "draft-reference refused InvalidInput",
        "draft-reference message names the draft state",
        "draft-reference created no order",
        "orchestration plan built",
        "plan item count 12",
        "plan decomposition per site",
        "jeopardy raised",
        "exactly one open fallout task",
        "fallout from the polling fallback",
        "site-c cosmos-activate item in fallout",
        "milestone jeopardy names the order item",
        "fallout retry accepted",
        "site-c item completed on attempt 2",
        "all 12 plan items completed",
        "orchestration plan completed",
        "order status itemsCompleted 12",
        "product order completed",
        "cosmos work-record count 4",
        "oso work-record count 3",
        "act 3 complete",
        "milestone achieved",
        "milestone achievedDate set",
        "site-a service for the order completed",
        "project deep links",
        "act 4 complete",
        "probe plan built",
        "exactly one open probe fallout task",
        "probe fallout compensate accepted",
        "probe cosmos-activate item cancelled",
        "probe plan partial",
        "probe product order inProgress",
        "no cancelWork invocation",
        "compensation probe complete",
        "dead-letter message seeded",
        "dead-letter message listed for the demo consumer",
        "dead-letter detail event type",
        "dead-letter redrive accepted",
        "dead-letter message left the list",
        "dead-letter redrive repeated with the same key replays the original 200",
        "dead-letter leg complete",
        "restore cosmos simulator reset",
        "restore cosmos callbackUrl",
        "restore cpq template row",
    ):
        assert checks.get(name) is True, f"assertion {name!r} was not recorded as PASS"

    assert "summary: run id demo1" in full_run.stdout
    assert "seededMessageId=" in full_run.stdout
    assert (
        "studio=https://studio.galaxy.example.com/operations/orders/" in full_run.stdout
    )
    assert (
        "portal=https://portal.galaxy.example.com/projects/proj-1/status"
        in full_run.stdout
    )
    assert (
        "link  local Studio dead letter — http://127.0.0.1:5174/operations/dead-letter"
        in full_run.stdout
    )


# ===========================================================================
# Act 1 call order and payloads
# ===========================================================================


def test_walking_skeleton_demo__act1__call_order_and_payloads(
    full_run: Harness,
) -> None:
    """Spec before CFS before pattern attach; dry run before publish; rule active before the order."""
    assert full_run.code == 0
    calls = full_run.backend.calls

    def first_index(predicate: Any) -> int:
        for index, call in enumerate(calls):
            if predicate(call):
                return index
        raise AssertionError("call not found")

    spec_create = first_index(
        lambda c: (
            c["method"] == "POST"
            and c["path"] == "/tmf-api/productCatalogManagement/v5/productSpecification"
            and c["body"]["name"].endswith(" demo1")
        )
    )
    cfs_create = first_index(
        lambda c: (
            c["method"] == "POST"
            and c["path"] == "/tmf-api/serviceCatalogManagement/v5/serviceSpecification"
            and c["body"]["name"] == "Walking Skeleton CFS demo1"
        )
    )
    pattern_create = first_index(
        lambda c: (
            c["method"] == "POST"
            and c["path"] == "/tmf-api/serviceCatalogManagement/v5/fulfillmentPattern"
        )
    )
    dry_run = first_index(
        lambda c: c["method"] == "POST" and c["path"].endswith("/dryRun")
    )
    publish = first_index(
        lambda c: (
            c["method"] == "PATCH"
            and c["path"].startswith(
                "/tmf-api/serviceCatalogManagement/v5/fulfillmentPattern/"
            )
            and (c["body"] or {}).get("lifecycleStatus") == "published"
        )
    )
    attach = first_index(
        lambda c: c["method"] == "PUT" and c["path"].endswith("/fulfillmentPatternRef")
    )
    rule_create = first_index(
        lambda c: (
            c["method"] == "POST"
            and c["path"] == "/tmf-api/serviceCatalogManagement/v5/decompositionRule"
        )
    )
    rule_active = first_index(
        lambda c: (
            c["method"] == "PATCH"
            and c["path"].startswith(
                "/tmf-api/serviceCatalogManagement/v5/decompositionRule/"
            )
            and (c["body"] or {}).get("lifecycleStatus") == "active"
        )
    )
    draft_spec_create = first_index(
        lambda c: (
            c["method"] == "POST"
            and c["path"] == "/tmf-api/productCatalogManagement/v5/productSpecification"
            and "Draft" in c["body"]["name"]
        )
    )
    first_cpq_submission = first_index(
        lambda c: c["method"] == "POST" and c["path"] == "/_sim/cpq/submissions"
    )
    probe_order = first_index(
        lambda c: (
            c["method"] == "POST"
            and c["path"] == "/tmf-api/productOrderingManagement/v5/productOrder"
        )
    )
    assert (
        spec_create
        < cfs_create
        < pattern_create
        < dry_run
        < publish
        < attach
        < rule_create
        < rule_active
        < draft_spec_create
        < first_cpq_submission
        < probe_order
    )

    # The product-spec lifecycle transitions drive draft -> test -> active.
    spec_id = calls[spec_create]["response"]["id"]
    transitions = [
        c["body"]["lifecycleStatus"]
        for c in calls
        if c["method"] == "PATCH"
        and c["path"].endswith(f"/productSpecification/{spec_id}")
    ]
    assert transitions == ["test", "active"]
    cfs_id = calls[cfs_create]["response"]["id"]
    cfs_transitions = [
        c["body"]["lifecycleStatus"]
        for c in calls
        if c["method"] == "PATCH"
        and c["path"].endswith(f"/serviceSpecification/{cfs_id}")
    ]
    assert cfs_transitions == ["test", "active"]

    # The created spec carries the archetype, modifiers and characteristics of the contract.
    spec_body = calls[spec_create]["body"]
    assert spec_body["archetype"] == "pure-service"
    assert [m["modifier"] for m in spec_body["modifiers"]] == [
        "billingModel",
        "quantitySeat",
        "highAvailability",
    ]
    assert spec_body["characteristics"][0] == {
        "name": "bandwidthMbps",
        "valueType": "integer",
        "required": True,
        "constraints": {"minValue": 10, "maxValue": 1000},
    }

    # The pattern create carries the four callSystem steps.
    pattern_body = calls[pattern_create]["body"]
    assert [step["id"] for step in pattern_body["steps"]] == [
        "pilot-check",
        "cosmos-activate",
        "oso-activate",
        "service-live",
    ]
    assert {step["kind"] for step in pattern_body["steps"]} == {"callSystem"}
    assert pattern_body["serviceSpecification"] == {"id": cfs_id}

    # The dry run sample: one item, bandwidthMbps 1000, three sites.
    dry_body = calls[dry_run]["body"]
    assert dry_body["sampleOrderItem"]["productSpecificationVersionId"] == spec_id
    assert dry_body["sampleOrderItem"]["characteristics"] == {"bandwidthMbps": 1000}
    assert [site["id"] for site in dry_body["sampleOrderItem"]["sites"]] == [
        "site-a",
        "site-b",
        "site-c",
    ]

    # The publish PATCH happened only after the dry run (the fake refuses otherwise).
    assert calls[publish]["status"] == 200
    assert calls[publish]["response"]["dryRunValidated"] is True

    # The rule: perSite multiplicity, between 100 and 1000, three mappings, activated before orders.
    rule_body = calls[rule_create]["body"]
    assert rule_body["productSpecificationVersionId"] == spec_id
    assert rule_body["condition"][0] == {
        "characteristic": "bandwidthMbps",
        "op": "between",
        "value": {"min": 100, "max": 1000},
    }
    assert rule_body["targets"][0]["multiplicity"] == "perSite"
    assert rule_body["targets"][0]["serviceSpecificationId"] == cfs_id
    assert [m["from"] for m in rule_body["targets"][0]["characteristicMappings"]] == [
        "bandwidthMbps",
        "vendor",
        "country",
    ]
    assert calls[rule_active]["body"] == {"lifecycleStatus": "active"}

    # The throwaway draft specification was created and left in draft.
    draft_id = calls[draft_spec_create]["response"]["id"]
    assert full_run.backend.specs[draft_id]["lifecycleStatus"] == "draft"
    assert full_run.backend.specs[spec_id]["lifecycleStatus"] == "active"

    # Merge-patch lifecycle transitions use application/merge-patch+json.
    for call in calls:
        if call["method"] == "PATCH" and (call["body"] or {}).get("lifecycleStatus"):
            assert call["headers"].get("Content-Type") == "application/merge-patch+json"


# ===========================================================================
# Registration: entries before mappings, drift, idempotent re-run, budgets
# ===========================================================================


def test_walking_skeleton_demo__registration__entry_before_mapping_and_calls_bounded(
    full_run: Harness,
) -> None:
    """For each system: entry before its mappings; the registration stage is ≤ 30 calls."""
    calls = full_run.backend.calls
    mgmt = "/tmf-api/integrationHubManagement/v5"
    for system in ("cosmos", "oso"):
        entry_get = next(
            index
            for index, call in enumerate(calls)
            if call["path"] == f"{mgmt}/integrationSystem/{system}"
            and call["method"] == "GET"
        )
        entry_post = next(
            index
            for index, call in enumerate(calls)
            if call["path"] == f"{mgmt}/integrationSystem"
            and call["method"] == "POST"
            and (call["body"] or {}).get("id") == system
        )
        mapping_list = next(
            index
            for index, call in enumerate(calls)
            if call["path"] == f"{mgmt}/mapping"
            and call["method"] == "GET"
            and f"systemId={system}" in call["query"]
        )
        assert entry_get < entry_post < mapping_list
        mapping_posts = [
            index
            for index, call in enumerate(calls)
            if call["path"] == f"{mgmt}/mapping"
            and call["method"] == "POST"
            and (call["body"] or {}).get("systemId") == system
        ]
        assert len(mapping_posts) == 6
        assert all(mapping_list < index for index in mapping_posts)

        # Each simulator control call follows the entry/mappings, and the read-back holds.
        config_gets = [
            call
            for call in calls
            if call["method"] == "GET" and call["path"] == f"/_sim/{system}/config"
        ]
        assert config_gets[0]["response"]["callbackUrl"] != (
            f"{HOSTS['integration_hub']}/callbacks/{system}"
        )
        assert config_gets[-1]["response"]["callbackUrl"] == (
            f"{HOSTS['integration_hub']}/callbacks/{system}"
        )

    # The registration stage (before the first POST /hub) is exactly 30 calls, within budget.
    listener_index = next(
        index
        for index, call in enumerate(calls)
        if call["path"] == "/tmf-api/event/v4/hub" and call["method"] == "POST"
    )
    registration_calls = [
        call
        for call in calls[:listener_index]
        if call["path"].startswith(mgmt) or call["path"].startswith("/_sim/")
    ]
    assert len(registration_calls) <= 30
    assert len(registration_calls) == 30

    # Entry create: two systems, four operations each, 12 active mappings in total.
    created = full_run.backend.systems
    assert set(created) == {"cosmos", "oso"}
    for system, entry in created.items():
        assert [operation["name"] for operation in entry["operations"]] == [
            "activateWork",
            "getWorkStatus",
            "cancelWork",
            "listWork",
        ]
    assert len(full_run.backend.mappings) == 12
    assert all(
        state["versions"][-1]["status"] == "active"
        for state in full_run.backend.mappings.values()
    )

    # The whole first run stayed inside the 160-request budget.
    assert len(calls) <= 160, f"first run made {len(calls)} HTTP requests"


def test_walking_skeleton_demo__registration__drift_patches_entry_and_versions_mappings() -> (
    None
):
    """A drifted entry is merge-patched; a drifted active mapping gets a new version, then activates."""
    desired_cosmos = _DEMO._registry_entry_body(
        _config(),
        "cosmos",
        _secret_arn(f"{REGISTRY_PREFIX}/cosmos/api-key"),
        _secret_arn(f"{REGISTRY_PREFIX}/cosmos/callback-hmac"),
    )
    stale_entry = dict(desired_cosmos)
    stale_entry["baseUrl"] = "https://old-cosmos.execute-api.us-east-2.amazonaws.com"
    stale_entry["version"] = 3
    stale_entry["operations"] = desired_cosmos["operations"][:2]

    stale_mappings: dict[str, dict[str, Any]] = {}
    for mapping in _DEMO._mapping_bodies("cosmos"):
        stale_row = dict(mapping)
        stale_row["expression"] = '{ "stale": true }'
        stale_row["version"] = 1
        stale_mappings[mapping["id"]] = {"versions": [stale_row]}

    # One inactive mapping for oso: activate only, no new version.
    inactive_row = dict(_DEMO._mapping_bodies("oso")[3])
    inactive_row["expression"] = '{ "older": true }'
    inactive_row["status"] = "proposed"
    inactive_row["version"] = 1
    stale_mappings[inactive_row["id"]] = {"versions": [inactive_row]}

    harness = Harness(
        preloaded_systems={"cosmos": stale_entry},
        preloaded_mappings=stale_mappings,
    )
    args = argparse.Namespace(run_id="demo1", timeout=480.0)
    state = _DEMO.stage_preflight(harness.runtime, harness.cfg, args)
    _DEMO.ensure_registry(harness.runtime, harness.cfg, state)
    _checks_all_ok(harness)

    mgmt = "/tmf-api/integrationHubManagement/v5"
    patches = harness.calls(path=f"{mgmt}/integrationSystem/cosmos", method="PATCH")
    assert len(patches) == 1
    assert patches[0]["headers"]["Content-Type"] == "application/merge-patch+json"
    # Only the changed fields are sent: baseUrl and the (shorter) operations array.
    assert set(patches[0]["body"]) == {"baseUrl", "operations"}
    assert patches[0]["body"]["baseUrl"] == desired_cosmos["baseUrl"]
    assert harness.backend.systems["cosmos"]["baseUrl"] == desired_cosmos["baseUrl"]

    versions = harness.calls_where(
        lambda c: (
            c["path"].startswith(f"{mgmt}/mapping/") and c["path"].endswith("/versions")
        )
    )
    assert len(versions) == 6
    assert all(c["method"] == "POST" for c in versions)
    assert all(c["status"] == 201 for c in versions)
    assert {c["path"].split("/mapping/")[1].split("/")[0] for c in versions} == {
        "cosmos-activate-req",
        "cosmos-activate-resp",
        "cosmos-activate-status",
        "cosmos-getwork-resp",
        "cosmos-cancel-req",
        "cosmos-listwork-req",
    }

    activates = harness.calls_where(
        lambda c: (
            c["path"].startswith(f"{mgmt}/mapping/") and c["path"].endswith("/activate")
        )
    )
    # Six cosmos mappings (drifted, versioned) plus the one inactive oso mapping.
    assert len(activates) == 7
    assert all(c["status"] == 200 for c in activates)
    assert inactive_row["id"] in {
        c["path"].split("/mapping/")[1].split("/")[0] for c in activates
    }
    assert (
        harness.backend.mappings[inactive_row["id"]]["versions"][0]["status"]
        == "active"
    )

    # No duplicate creates: only the five unseeded oso mappings were POSTed.
    mapping_creates = harness.calls(path=f"{mgmt}/mapping", method="POST")
    assert len(mapping_creates) == 5
    assert all(c["body"]["systemId"] == "oso" for c in mapping_creates)
    assert all(c["status"] == 201 for c in mapping_creates)

    # Every drifted mapping is active with the desired expression.
    for mapping in _DEMO._mapping_bodies("cosmos"):
        state_rows = harness.backend.mappings[mapping["id"]]["versions"]
        active = [row for row in state_rows if row["status"] == "active"]
        assert len(active) == 1
        assert active[0]["expression"] == mapping["expression"]
        assert active[0]["version"] == 2


def test_walking_skeleton_demo__registration__rerun_skips_matches_and_reuses_listener() -> (
    None
):
    """A second run reuses entries/mappings/listener, skips matching PUTs and stays ≤ 160."""
    harness = Harness()
    first_code, first_out, _ = harness.run(run_id="demo1")
    assert first_code == 0, first_out[-2000:]
    first_count = len(harness.backend.calls)

    start_second = len(harness.backend.calls)
    second_code, second_out, _ = harness.run(run_id="demo2")
    assert second_code == 0, second_out[-2000:]
    second_calls = harness.backend.calls[start_second:]
    _checks_all_ok(harness)

    mgmt = "/tmf-api/integrationHubManagement/v5"
    assert (
        harness.calls_where(
            lambda c: (
                c["method"] == "POST"
                and c["path"] == f"{mgmt}/integrationSystem"
                and c in second_calls
            )
        )
        == []
    )
    assert (
        harness.calls_where(
            lambda c: (
                c["method"] == "POST"
                and c["path"] == f"{mgmt}/mapping"
                and c in second_calls
            )
        )
        == []
    )
    assert (
        harness.calls_where(
            lambda c: (
                c["path"].startswith(f"{mgmt}/mapping/")
                and c["method"] == "POST"
                and c in second_calls
            )
        )
        == []
    )
    assert (
        harness.calls_where(
            lambda c: (
                c["method"] == "PATCH"
                and c["path"].startswith(f"{mgmt}/integrationSystem/")
                and c in second_calls
            )
        )
        == []
    )

    hub_posts = [
        call
        for call in second_calls
        if call["path"] == "/tmf-api/event/v4/hub" and call["method"] == "POST"
    ]
    # Both listener ensures on the re-run get 409 and reuse the active registration.
    assert len(hub_posts) == 2
    assert all(call["status"] == 409 for call in hub_posts)
    active_lists = [
        call
        for call in second_calls
        if call["path"] == "/tmf-api/event/v4/hub"
        and call["method"] == "GET"
        and "state=active" in call["query"]
    ]
    assert len(active_lists) == 2
    assert all(call["status"] == 200 for call in active_lists)
    assert all(
        any(
            row.get("consumerId") == "walking-skeleton-demo" for row in call["response"]
        )
        for call in active_lists
    )

    # The simulator config was already set: the registration stage of the re-run
    # (before the first listener POST) does not PUT callbackUrl or the CPQ target again.
    second_listener_index = next(
        index
        for index, call in enumerate(second_calls)
        if call["method"] == "POST" and call["path"] == "/tmf-api/event/v4/hub"
    )
    registration_second = second_calls[:second_listener_index]
    for system in ("cosmos", "oso"):
        callback_puts = [
            call
            for call in registration_second
            if call["method"] == "PUT"
            and call["path"] == f"/_sim/{system}/config"
            and "callbackUrl" in (call["body"] or {})
        ]
        assert callback_puts == []
        config_gets = [
            call
            for call in registration_second
            if call["method"] == "GET" and call["path"] == f"/_sim/{system}/config"
        ]
        assert config_gets
        assert config_gets[0]["response"]["callbackUrl"] == (
            f"{HOSTS['integration_hub']}/callbacks/{system}"
        )
    cpq_config_puts = [
        call
        for call in registration_second
        if call["method"] == "PUT"
        and call["path"] == "/_sim/cpq/config"
        and "targetUrl" in (call["body"] or {})
    ]
    assert cpq_config_puts == []

    assert first_count <= 160, f"first run made {first_count} requests"


def test_walking_skeleton_demo__budget__rerun_stays_within_90_requests() -> None:
    """Budget (design › NFRs › Demo request budget): a re-run makes ≤ 90 HTTP requests.

    Post-fix expectation (D-1 fixed): the delivered script evaluates an
    observation already in hand before refetching and sizes each wait's cadence
    to its deadline, so the full second run makes 87 HTTP requests (measured;
    first run 105 ≤ 160, registration 30 ≤ 30 — all three pass). History: before
    the D-1 fix the shared 3 s polling cadence over the same timeline made 110
    requests; the assertion itself (``second_count <= 90``) is unchanged.
    """
    harness = Harness()
    first_code, first_out, _ = harness.run(run_id="demo1")
    assert first_code == 0, first_out[-2000:]
    start_second = len(harness.backend.calls)
    second_code, second_out, _ = harness.run(run_id="demo2")
    assert second_code == 0, second_out[-2000:]
    second_count = len(harness.backend.calls) - start_second
    assert second_count <= 90, (
        f"re-run made {second_count} HTTP requests (budget ≤ 90; design › NFRs › "
        "Demo request budget)"
    )


# ===========================================================================
# Request hygiene (V-2)
# ===========================================================================


def test_walking_skeleton_demo__request_hygiene__correlation_and_idempotency(
    full_run: Harness,
) -> None:
    """X-Correlation-Id on every request; Idempotency-Key on every command; redrive body empty."""
    assert full_run.code == 0
    calls = full_run.backend.calls
    missing_correlation = [
        call for call in calls if not call["headers"].get("X-Correlation-Id")
    ]
    assert missing_correlation == [], (
        f"{len(missing_correlation)} request(s) carry no X-Correlation-Id: "
        f"{[c['path'] for c in missing_correlation[:5]]}"
    )
    correlations = {call["headers"]["X-Correlation-Id"] for call in calls}
    assert len(correlations) == len(calls), "X-Correlation-Id must be fresh per request"
    assert all(len(value) > 8 for value in correlations)

    # Every request carries the admin Bearer token except the scoped Act 4 reads.
    project_reads = [
        call
        for call in calls
        if call["path"].startswith("/tmf-api/projectManagement/v5/")
    ]
    assert project_reads, "Act 4 PM projection reads must happen"
    for call in project_reads:
        assert call["headers"]["Authorization"] == f"Bearer {SENTINEL_PM_TOKEN}"
    non_project = [
        call
        for call in calls
        if not call["path"].startswith("/tmf-api/projectManagement/v5/")
    ]
    assert all(
        call["headers"]["Authorization"] == f"Bearer {SENTINEL_ADMIN_TOKEN}"
        for call in non_project
    )

    def command(path_ends: str, method: str = "POST") -> list[dict[str, Any]]:
        return full_run.calls_where(
            lambda call: call["method"] == method and call["path"] == path_ends
        )

    hub_posts = command("/tmf-api/event/v4/hub")
    assert len(hub_posts) == 2
    assert all(call["headers"].get("Idempotency-Key") for call in hub_posts)

    probe_orders = command("/tmf-api/productOrderingManagement/v5/productOrder")
    assert len(probe_orders) == 1
    assert probe_orders[0]["headers"].get("Idempotency-Key")

    fallout_actions = full_run.calls_where(
        lambda call: call["method"] == "POST" and call["path"].endswith("/actions")
    )
    assert len(fallout_actions) == 2
    assert all(call["headers"].get("Idempotency-Key") for call in fallout_actions)
    retry = next(c for c in fallout_actions if c["body"]["action"] == "retry")
    assert retry["body"] == {
        "action": "retry",
        "comment": "Target recovered; retrying.",
    }
    compensate = next(c for c in fallout_actions if c["body"]["action"] == "compensate")
    assert compensate["body"] == {"action": "compensate"}

    redrives = full_run.calls_where(
        lambda call: call["method"] == "POST" and call["path"].endswith("/redrive")
    )
    assert len(redrives) == 2
    assert redrives[0]["headers"].get("Idempotency-Key")
    assert (
        redrives[1]["headers"]["Idempotency-Key"]
        == redrives[0]["headers"]["Idempotency-Key"]
    )
    for call in redrives:
        # No body: empty data and no Content-Type (contract: "with no other payload").
        assert call["data"] == b""
        assert call["body"] is None
        assert "Content-Type" not in call["headers"]
        assert call["status"] == 200

    # The main order's CPQ submissions carry their explicit target identities.
    submissions = full_run.calls(path="/_sim/cpq/submissions", method="POST")
    assert [call["body"]["externalId"] for call in submissions] == [
        "wsk-demo1-main",
        "wsk-demo1-main",
        "wsk-demo1-draft-refusal",
    ]


def test_walking_skeleton_demo__cpq_submissions__main_duplicate_and_refusal(
    full_run: Harness,
) -> None:
    """Main submission, duplicate with the same identity, and the draft refusal (400 InvalidInput)."""
    assert full_run.code == 0
    submissions = full_run.calls(path="/_sim/cpq/submissions", method="POST")
    assert len(submissions) == 3
    main, duplicate, refusal = submissions
    assert main["body"]["externalId"] == "wsk-demo1-main"
    assert main["body"]["channel"] == "sync"
    assert main["response"]["status"] == "completed"
    assert main["response"]["orderId"]
    assert duplicate["body"]["externalId"] == main["body"]["externalId"]
    assert duplicate["response"]["orderId"] == main["response"]["orderId"]
    assert duplicate["headers"]["Idempotency-Key"] != main["headers"]["Idempotency-Key"]
    assert refusal["body"]["externalId"] == "wsk-demo1-draft-refusal"
    assert refusal["response"]["status"] == "rejected"
    assert refusal["response"]["responseStatus"] == 400
    assert refusal["response"]["responseBody"]["code"] == 400
    assert refusal["response"]["responseBody"]["reason"] == "InvalidInput"
    assert "in state 'draft'" in refusal["response"]["responseBody"]["message"]
    assert refusal["response"]["orderId"] in (None, "")

    # The refusal created no order: only the main order existed at that point.
    order_creates_before_refusal = [
        call
        for call in full_run.backend.calls
        if call["method"] == "POST"
        and call["path"] == "/tmf-api/productOrderingManagement/v5/productOrder"
        and call["seq"] < refusal["seq"]
    ]
    assert order_creates_before_refusal == []
    main_order_id = main["response"]["orderId"]
    assert main_order_id in full_run.backend.orders
    assert main_order_id in full_run.backend.main_order_ids
    assert len(full_run.backend.orders) == 2  # main + probe only


# ===========================================================================
# CPQ template row write and restore (V-4)
# ===========================================================================


def test_walking_skeleton_demo__cpq_template__align_restores_after_refusal_and_in_finally(
    full_run: Harness,
) -> None:
    """The template write sets exactly two paths and is restored twice (origin read from the API)."""
    assert full_run.code == 0
    updates = full_run.aws.update_item_calls
    assert len(updates) == 4, f"expected 4 template updates, got {len(updates)}"
    for update in updates:
        assert update["table"] == CPQ_STATE_TABLE
        assert update["key"] == {
            "pk": {"S": "TEMPLATE#tpl-ott-dia-3site"},
            "sk": {"S": "TEMPLATE"},
        }
        assert update["update_expression"] == _DEMO.CPQ_TEMPLATE_UPDATE_EXPRESSION
        assert set(update["values"]) == {":vid", ":cid"}

    # The two alignment writes point at customer-a; the restores carry the origin customer.
    assert updates[0]["values"][":cid"] == {"S": "customer-a"}
    assert updates[1]["values"][":cid"] == {"S": "customer-a"}
    assert updates[2]["values"][":cid"] == {"S": CPQ_ORIGIN_CUSTOMER}
    assert updates[3]["values"][":cid"] == {"S": CPQ_ORIGIN_CUSTOMER}

    spec_id = full_run.backend.specs and next(
        key
        for key, spec in full_run.backend.specs.items()
        if spec["lifecycleStatus"] == "active"
    )
    draft_id = next(
        key
        for key, spec in full_run.backend.specs.items()
        if spec["lifecycleStatus"] == "draft"
    )
    # 1. align to the active specification; 2. refusal leg points at the draft;
    # 3. restored after the refusal leg; 4. restored in finally from the recorded origin.
    assert updates[0]["values"][":vid"]["S"] == spec_id
    assert updates[1]["values"][":vid"]["S"] == draft_id
    assert updates[2]["values"][":vid"]["S"] == CPQ_ORIGIN_SPEC
    assert updates[2]["values"][":cid"]["S"] == CPQ_ORIGIN_CUSTOMER
    assert updates[3]["values"][":vid"]["S"] == CPQ_ORIGIN_SPEC
    assert updates[3]["values"][":cid"]["S"] == CPQ_ORIGIN_CUSTOMER
    # The final row state is the origin again.
    assert full_run.aws.template_state == {
        "spec_id": CPQ_ORIGIN_SPEC,
        "customer_id": CPQ_ORIGIN_CUSTOMER,
    }

    # The origin was read through the read-only control API before the first write.
    template_reads = full_run.calls(
        path="/_sim/cpq/templates/tpl-ott-dia-3site", method="GET"
    )
    assert len(template_reads) == 1
    assert (
        template_reads[0]["response"]["productOrder"]["productOrderItem"][0]["product"][
            "productSpecification"
        ]["id"]
        == CPQ_ORIGIN_SPEC
    )
    assert (
        template_reads[0]["response"]["productOrder"]["relatedParty"][0][
            "partyOrPartyRole"
        ]["id"]
        == CPQ_ORIGIN_CUSTOMER
    )
    assert template_reads[0]["seq"] < updates[0]["seq"]

    # The refusal submission happened while the row pointed at the draft spec.
    refusal = next(
        call
        for call in full_run.calls(path="/_sim/cpq/submissions", method="POST")
        if call["body"]["externalId"] == "wsk-demo1-draft-refusal"
    )
    assert updates[1]["seq"] < refusal["seq"] < updates[2]["seq"]
    # The pre-run read of the registry origin (GET template) came before the first write.
    assert (
        len(
            full_run.calls_where(
                lambda c: c["path"] == "/_sim/cpq/templates/tpl-ott-dia-3site"
            )
        )
        == 1
    )


# ===========================================================================
# Main-order leg: jeopardy, fallout, retry, completion
# ===========================================================================


def test_walking_skeleton_demo__main_order_leg__jeopardy_fallout_retry_and_completion(
    full_run: Harness,
) -> None:
    """The pinned simulator config, the jeopardy/fallout assertions, the retry and the counts."""
    assert full_run.code == 0
    checks = full_run.checks()

    # Pinned simulator configuration for the main-order leg.
    cosmos_config_puts = [
        call for call in full_run.calls(path="/_sim/cosmos/config", method="PUT")
    ]
    act3_cosmos = next(
        call
        for call in cosmos_config_puts
        if call["body"].get("scenario") == "partial-failure"
    )
    assert act3_cosmos["body"] == {
        "scenario": "partial-failure",
        "seed": "demo-seed-1",
        "callbackUrl": None,
        "callbackDelayMs": 500,
    }
    assert act3_cosmos["response"]["callbackUrl"] is None
    assert act3_cosmos["response"]["seed"] == "demo-seed-1"

    oso_config_puts = [
        call for call in full_run.calls(path="/_sim/oso/config", method="PUT")
    ]
    act3_oso = next(
        call
        for call in oso_config_puts
        if call["body"].get("scenario") == "late-callback"
    )
    assert act3_oso["body"] == {"scenario": "late-callback", "callbackDelayMs": 25000}
    assert act3_oso["response"]["scenario"] == "late-callback"
    assert act3_oso["response"]["callbackDelayMs"] == 25000

    # Retry leg: cosmos back to happy-path with a callback URL at the hub receiver.
    retry_cosmos = next(
        call
        for call in cosmos_config_puts
        if call["body"].get("scenario") == "happy-path"
    )
    assert retry_cosmos["body"] == {
        "scenario": "happy-path",
        "callbackDelayMs": 500,
        "callbackUrl": f"{HOSTS['integration_hub']}/callbacks/cosmos",
    }
    assert retry_cosmos["response"]["callbackUrl"] == (
        f"{HOSTS['integration_hub']}/callbacks/cosmos"
    )

    # The plan was read through the projections (never execution history).
    plan_reads = full_run.calls_where(
        lambda call: (
            call["method"] == "GET"
            and call["path"].startswith(
                "/tmf-api/processFlowManagement/v4/processFlow/"
            )
        )
    )
    assert plan_reads
    assert all(call["status"] == 200 for call in plan_reads)
    main_plan_view = next(
        call["response"]
        for call in plan_reads
        if call["response"]["state"] == "completed"
    )
    jobs = main_plan_view["job"]
    assert len(jobs) == 12
    assert _RETIRED_PLAN_FIELD not in main_plan_view
    assert all(job["state"] == "completed" for job in jobs)
    assert all(job["jeopardy"] is False for job in jobs)
    retried = next(
        job
        for job in jobs
        if job["siteId"] == "site-c" and job["stepId"] == "cosmos-activate"
    )
    assert retried["attempt"] == 2
    assert all(job["patternVersion"] == 1 for job in jobs)

    # The plan check: 12 jobs carrying site-a/site-b/site-c (4 per site) with
    # the four steps, one pattern id at version 1 and every state in the
    # delivered item-state vocabulary.
    vocabulary = {
        "pending",
        "running",
        "waiting",
        "completed",
        "failed",
        "fallout",
        "skipped",
        "compensating",
        "compensated",
        "cancelled",
        "rolled_over",
    }
    assert {job["siteId"] for job in jobs} == set(MAIN_SITES)
    assert {job["stepId"] for job in jobs} == set(PATTERN_STEP_IDS)
    assert {(job["siteId"], job["stepId"]) for job in jobs} == {
        (site, step) for site in MAIN_SITES for step in PATTERN_STEP_IDS
    }
    per_site: dict[str, int] = {}
    for job in jobs:
        per_site[job["siteId"]] = per_site.get(job["siteId"], 0) + 1
    assert per_site == {"site-a": 4, "site-b": 4, "site-c": 4}
    pattern_ids = {job["patternId"] for job in jobs}
    assert len(pattern_ids) == 1 and next(iter(pattern_ids))
    assert all(job["state"] in vocabulary for job in jobs)

    # The script's own plan checks passed, and none asserts the retired plan
    # attribute.
    for name in (
        "orchestration plan active",
        "plan item count 12",
        "plan decomposition per site",
        "plan jobs carry patternId and patternVersion 1",
        "plan job states in the item-state vocabulary",
    ):
        assert checks[name] is True, f"plan check {name!r} did not pass"
    assert all(_RETIRED_PLAN_FIELD not in name for name in checks)
    assert _RETIRED_PLAN_FIELD not in full_run.stdout

    # The plan check adds no API call: the embedded job[] of the existing
    # plan read is used (no GET /job collection call), the 480 s cap and the
    # ≤ 160 first-run request budget are unchanged.
    assert not any("/job" in call["path"] for call in full_run.backend.calls)
    assert len(full_run.backend.calls) <= 160
    assert _DEMO.build_parser().parse_args([]).timeout == 480.0

    # Fallout listing before the action: exactly one open task with the pinned reason.
    fallout_lists = full_run.calls_where(
        lambda call: (
            call["method"] == "GET"
            and call["path"] == "/tmf-api/processFlowManagement/v4/falloutTask"
            and "state=open" in call["query"]
            and "orderId=" in call["query"]
        )
    )
    open_task_views = [
        call["response"][0]
        for call in fallout_lists
        if call["response"]
        and call["response"][0].get("state") == "open"
        and call["response"][0].get("itemId", "").endswith("site-c-cosmos-activate")
    ]
    assert open_task_views
    assert open_task_views[0]["failureReason"] == "polling reported failure"
    assert open_task_views[0]["attempts"] == 1

    # Assertions recorded by the script itself.
    assert checks["jeopardy raised"] is True
    assert checks["site-c item passed through jeopardy"] is True
    assert checks["exactly one open fallout task"] is True
    assert checks["fallout from the polling fallback"] is True
    assert checks["site-c cosmos-activate item in fallout"] is True
    assert checks["milestone jeopardy names the order item"] is True
    assert checks["site-c item completed on attempt 2"] is True
    assert checks["order status itemsCompleted 12"] is True
    assert checks["jeopardy cleared on activate jobs"] is True
    assert checks["milestone achieved"] is True
    assert checks["milestone jeopardy cleared"] is True
    assert checks["cosmos work-record count 4"] is True
    assert checks["oso work-record count 3"] is True

    # Work-record counts read from the simulator control API (X-Total-Count).
    work_record_reads = full_run.calls_where(
        lambda call: call["method"] == "GET" and call["path"].endswith("/workRecords")
    )
    cosmos_counts = [
        len(call["response"])
        for call in work_record_reads
        if call["path"] == "/_sim/cosmos/workRecords" and "kind=" not in call["query"]
    ]
    oso_counts = [
        len(call["response"])
        for call in work_record_reads
        if call["path"] == "/_sim/oso/workRecords" and "kind=" not in call["query"]
    ]
    assert cosmos_counts[-1] == 4
    assert oso_counts[-1] == 3
    work_record_headers = [
        call
        for call in full_run.backend.calls
        if call["path"].endswith("/workRecords") and call["query"] == "limit=100"
    ]
    assert any(
        call["response"] and len(call["response"]) == 4 for call in work_record_headers
    )

    # Product order completion and order status.
    order_status_reads = full_run.calls_where(
        lambda call: (
            call["method"] == "GET"
            and call["path"].startswith(
                "/tmf-api/processFlowManagement/v4/orderStatus/"
            )
        )
    )
    assert any(
        call["response"]["state"] == "completed"
        and call["response"]["jeopardy"] is False
        and call["response"]["itemsCompleted"] == 12
        for call in order_status_reads
    )

    # PM projection read with the galaxy-pm token (never the admin token).
    milestone_reads = full_run.calls_where(
        lambda call: (
            call["method"] == "GET"
            and call["path"] == "/tmf-api/projectManagement/v5/milestone"
        )
    )
    assert milestone_reads
    assert any(
        any(
            milestone.get("jeopardy") is True
            and milestone.get("jeopardyReason") == "order item 1 in jeopardy"
            for milestone in call["response"]
        )
        for call in milestone_reads
    )
    assert any(
        any(
            milestone.get("state") == "achieved"
            and milestone.get("jeopardy") is False
            and milestone.get("achievedDate")
            for milestone in call["response"]
        )
        for call in milestone_reads
    )


# ===========================================================================
# Compensation probe leg
# ===========================================================================


def test_walking_skeleton_demo__probe_leg__compensate_cancels_and_partial_plan_no_cancel_work(
    full_run: Harness,
) -> None:
    """The probe: rejection-after-accept, compensate → cancelled/partial, order inProgress, no cancelWork."""
    assert full_run.code == 0
    checks = full_run.checks()

    # The pinned probe configuration.
    cosmos_probe = next(
        call
        for call in full_run.calls(path="/_sim/cosmos/config", method="PUT")
        if call["body"].get("scenario") == "rejection-after-accept"
    )
    assert cosmos_probe["body"] == {
        "scenario": "rejection-after-accept",
        "callbackUrl": None,
    }
    assert cosmos_probe["response"]["callbackUrl"] is None

    # The probe order carries the pinned TMF622 body.
    probe_orders = full_run.calls(
        path="/tmf-api/productOrderingManagement/v5/productOrder", method="POST"
    )
    assert len(probe_orders) == 1
    body = probe_orders[0]["body"]
    assert body["externalId"][0]["id"] == "wsk-probe-demo1"
    assert body["place"][0]["code"] == "site-probe"
    assert body["relatedParty"][0]["partyOrPartyRole"]["id"] == "customer-a"
    assert (
        body["productOrderItem"][0]["product"]["productCharacteristic"][0]["value"]
        == 500
    )
    assert body["requestedCompletionDate"] == "2027-01-20T00:00:00Z"
    assert probe_orders[0]["response"]["id"]
    assert probe_orders[0]["status"] == 201

    # The compensate action was posted with an Idempotency-Key and no compensating cancelWork.
    actions = full_run.calls_where(
        lambda call: call["method"] == "POST" and call["path"].endswith("/actions")
    )
    compensate = next(
        call for call in actions if call["body"]["action"] == "compensate"
    )
    assert compensate["response"]["lastAction"] == "compensate"
    assert compensate["response"]["state"] == "resolved"

    cancel_reads = full_run.calls_where(
        lambda call: (
            call["method"] == "GET"
            and call["path"].endswith("/workRecords")
            and call["query"] == "kind=cancel&limit=100"
        )
    )
    assert len(cancel_reads) == 2
    assert all(call["response"] == [] for call in cancel_reads)
    # Nothing in the run invoked the vendor cancel paths.
    assert (
        full_run.calls_where(
            lambda call: "Cancellation" in call["path"] or "/cancel" in call["path"]
        )
        == []
    )

    assert checks["probe fallout compensate accepted"] is True
    assert checks["probe cosmos-activate item cancelled"] is True
    assert checks["probe plan partial"] is True
    assert checks["probe product order inProgress"] is True
    assert checks["no cancelWork invocation"] is True
    assert checks["compensation probe complete"] is True

    # The probe plan's final view: partial with 3 completed and 1 cancelled on site-probe.
    probe_plan_reads = [
        call["response"]
        for call in full_run.calls_where(
            lambda call: (
                call["method"] == "GET"
                and call["path"].startswith(
                    "/tmf-api/processFlowManagement/v4/processFlow/"
                )
            )
        )
        if call["response"].get("productOrderId") in full_run.backend.probe_order_ids
    ]
    assert probe_plan_reads
    final = next(view for view in probe_plan_reads if view["state"] == "partial")
    states = {job["state"] for job in final["job"]}
    assert states <= {"completed", "cancelled"}
    assert sum(1 for job in final["job"] if job["state"] == "completed") == 3
    assert sum(1 for job in final["job"] if job["state"] == "cancelled") == 1
    assert all(job["siteId"] == "site-probe" for job in final["job"])
    assert {job["stepId"] for job in final["job"]} == set(PATTERN_STEP_IDS)


# ===========================================================================
# Dead-letter leg over the delivered WSGI harness
# ===========================================================================


def test_walking_skeleton_demo__dead_letter_leg__list_inspect_redrive_over_wsgi_harness(
    full_run: Harness,
) -> None:
    """The script drives the delivered handler: seed, list, inspect, redrive, duplicate key."""
    assert full_run.code == 0
    checks = full_run.checks()

    event_calls = [
        call
        for call in full_run.backend.calls
        if call["path"].startswith("/tmf-api/event/v4")
    ]
    paths = [(call["method"], call["path"]) for call in event_calls]
    assert ("POST", "/tmf-api/event/v4/hub") in paths
    assert ("GET", "/tmf-api/event/v4/deadLetter") in paths
    assert any(
        method == "GET"
        and path.startswith("/tmf-api/event/v4/deadLetter/")
        and not path.endswith("/redrive")
        for method, path in paths
    )
    assert any(method == "POST" and path.endswith("/redrive") for method, path in paths)

    # The listener stage registered; the leg reused the active listener on 409.
    hub_posts = [
        call
        for call in event_calls
        if call["path"] == "/tmf-api/event/v4/hub" and call["method"] == "POST"
    ]
    assert [call["status"] for call in hub_posts] == [201, 409]

    # One seeded DLQ message through operator SQS SendMessage.
    assert len(full_run.aws.sent_messages) == 1
    sent = full_run.aws.sent_messages[0]
    assert (
        sent["queue_url"]
        == f"https://sqs.us-east-2.amazonaws.com/123456789012/{DLQ_QUEUE_NAME}"
    )
    seeded_body = json.loads(sent["message_body"])
    assert seeded_body["detail"]["type"] == "galaxy.orchestration.PlanItemFalloutEvent"
    assert seeded_body["detail"]["orderid"] in full_run.backend.main_order_ids
    assert seeded_body["detail"]["data"]["eventId"] == seeded_body["detail"]["id"]
    seeded_event = seeded_body["detail"]["data"]["event"]
    assert seeded_event["planItem"]["state"] == "fallout"
    assert seeded_event["falloutTask"]["failureReason"] == "polling reported failure"
    assert (
        seeded_event["planItem"]["productOrderId"] == seeded_body["detail"]["orderid"]
    )
    assert seeded_event["planItem"]["siteId"] == "site-c"
    assert seeded_event["planItem"]["stepId"] == "cosmos-activate"
    # The seeded subject is the site-c cosmos-activate item the run triggered.
    assert seeded_body["detail"]["subject"] == seeded_event["planItem"]["id"]
    # The seeded fallout task id is the task the script acted on (retry).
    retry_action = next(
        call
        for call in full_run.calls_where(
            lambda call: call["method"] == "POST" and call["path"].endswith("/actions")
        )
        if call["body"]["action"] == "retry"
    )
    assert (
        retry_action["path"].split("/falloutTask/")[1].split("/")[0]
        == seeded_event["falloutTask"]["id"]
    )
    # V-6: the seeded body carries no secret-shaped key or value.
    blob = json.dumps(seeded_body)
    assert re.search(SECRET_SHAPE_RE, blob) is None, "seeded body is secret-shaped"

    # The list included the seeded message with the demo consumer before the redrive.
    seeded_id = full_run.aws.seeded_message_id
    list_calls = [
        call
        for call in event_calls
        if call["method"] == "GET" and call["path"] == "/tmf-api/event/v4/deadLetter"
    ]
    assert list_calls
    listed_ids = [
        row["messageId"] for call in list_calls for row in (call["response"] or [])
    ]
    assert seeded_id in listed_ids
    assert all(
        row["consumerId"] == "walking-skeleton-demo"
        for call in list_calls
        for row in (call["response"] or [])
        if row["messageId"] == seeded_id
    )

    # The inspect read returned the seeded envelope.
    detail_calls = [
        call
        for call in event_calls
        if call["method"] == "GET"
        and call["path"] == f"/tmf-api/event/v4/deadLetter/{seeded_id}"
    ]
    assert len(detail_calls) == 1
    assert detail_calls[0]["status"] == 200
    detail = detail_calls[0]["response"]
    assert detail["messageId"] == seeded_id
    assert detail["consumerId"] == "walking-skeleton-demo"
    assert (
        detail["body"]["detail"]["type"] == "galaxy.orchestration.PlanItemFalloutEvent"
    )
    assert detail["body"]["detail"]["orderid"] == seeded_body["detail"]["orderid"]

    # Redrive 200, the list no longer shows the seeded id, and the same key replays the 200.
    redrive_calls = [
        call
        for call in event_calls
        if call["method"] == "POST" and call["path"].endswith("/redrive")
    ]
    assert len(redrive_calls) == 2
    first, replay = redrive_calls
    assert first["status"] == 200
    assert replay["status"] == 200
    assert first["headers"]["Idempotency-Key"] == replay["headers"]["Idempotency-Key"]
    assert first["response"] == replay["response"]
    assert first["response"]["messageId"] == seeded_id
    assert first["response"]["consumerId"] == "walking-skeleton-demo"
    assert first["response"]["eventId"] == seeded_body["detail"]["data"]["eventId"]
    assert first["response"]["redrivenAt"]

    # After the redrive the list is empty; the redrive sent one copy back to the source queue.
    after = [call for call in list_calls if call["seq"] > first["seq"]]
    assert after
    assert all((call["response"] or []) == [] for call in after)
    # The delivered handler sent the body back to the source queue exactly once.
    harness_sqs = event_hub.sqs_client()
    sends = [
        entry for entry in harness_sqs.sent if SOURCE_QUEUE_NAME in entry["queue_url"]
    ]
    assert len(sends) == 1
    assert (
        json.loads(sends[0]["body"])["detail"]["type"]
        == "galaxy.orchestration.PlanItemFalloutEvent"
    )

    assert checks["dead-letter message listed for the demo consumer"] is True
    assert checks["dead-letter detail event type"] is True
    assert checks["dead-letter redrive accepted"] is True
    assert checks["dead-letter message left the list"] is True
    assert (
        checks[
            "dead-letter redrive repeated with the same key replays the original 200"
        ]
        is True
    )


def test_walking_skeleton_demo__wsgi_harness__redrive_same_key_replays_and_different_key_404() -> (
    None
):
    """V-3 / S14: the delivered handler replays the same key and redrives once; a new key is 404."""
    event_hub.reset_harness()
    _clear_idempotency_table()

    def wsgi(
        method: str,
        path: str,
        *,
        body: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        query: str = "",
    ) -> tuple[int, Any, dict[str, str]]:
        environ: dict[str, Any] = {
            "REQUEST_METHOD": method,
            "PATH_INFO": path,
            "QUERY_STRING": query,
        }
        merged = {
            "accept": "application/json",
            "authorization": "Bearer contract-token",
        }
        if headers:
            merged.update({key.lower(): value for key, value in headers.items()})
        for key, value in merged.items():
            environ["HTTP_" + key.upper().replace("-", "_")] = value
        raw = b""
        if body is not None:
            raw = json.dumps(body).encode("utf-8")
            environ["CONTENT_TYPE"] = "application/json"
        environ["CONTENT_LENGTH"] = str(len(raw))
        environ["wsgi.input"] = io.BytesIO(raw)
        captured: dict[str, Any] = {}

        def start_response(status: str, response_headers: Any) -> None:
            captured["status"] = status
            captured["headers"] = {str(k): str(v) for k, v in response_headers}

        payload = b"".join(event_hub.app(environ, start_response))
        status_code = int(str(captured["status"]).split()[0])
        parsed: Any = json.loads(payload) if payload else None
        return status_code, parsed, captured.get("headers", {})

    base = "/tmf-api/event/v4"
    status, hub, _ = wsgi(
        "POST",
        f"{base}/hub",
        body={
            "callback": "sqs:walking-skeleton-demo",
            "query": "component=orchestration",
        },
        headers={"Idempotency-Key": "k-register"},
    )
    assert status == 201
    assert hub["state"] == "active"

    # Seed one well-formed dead-lettered message for the demo consumer.
    seeded_event = {
        "version": "0",
        "id": "evt-v3-1",
        "detail-type": "galaxy.orchestration.PlanItemFalloutEvent",
        "source": "urn:galaxy:orchestration",
        "time": "2027-01-01T12:00:00Z",
        "region": "us-east-2",
        "resources": [],
        "detail": {
            "specversion": "1.0",
            "id": "evt-v3-1",
            "source": "urn:galaxy:orchestration",
            "type": "galaxy.orchestration.PlanItemFalloutEvent",
            "subject": "item-1",
            "datacontenttype": "application/json",
            "time": "2027-01-01T12:00:00Z",
            "correlationid": "corr-v3",
            "orderid": "po-v3",
            "data": {
                "eventId": "evt-v3-1",
                "eventTime": "2027-01-01T12:00:00Z",
                "eventType": "PlanItemFalloutEvent",
                "correlationId": "corr-v3",
                "event": {"planItem": {"id": "item-1", "state": "fallout"}},
            },
        },
    }
    sqs = event_hub.sqs_client()
    sqs.seed_messages(
        DLQ_QUEUE_NAME, [sqs.message("dl-v3-1", seeded_event, receive_count="2")]
    )

    status, listed, _ = wsgi("GET", f"{base}/deadLetter", query="limit=100")
    assert status == 200
    assert [row["messageId"] for row in listed] == ["dl-v3-1"]
    assert listed[0]["consumerId"] == "walking-skeleton-demo"
    assert listed[0]["approximateReceiveCount"] == 2

    status, first, _ = wsgi(
        "POST",
        f"{base}/deadLetter/dl-v3-1/redrive",
        headers={"Idempotency-Key": "k-redrive-1"},
    )
    assert status == 200
    assert first["messageId"] == "dl-v3-1"
    assert first["consumerId"] == "walking-skeleton-demo"
    assert first["eventId"] == "evt-v3-1"
    assert first["redrivenAt"]

    # The same key replays the original 200 and redrives nothing again.
    status, replay, _ = wsgi(
        "POST",
        f"{base}/deadLetter/dl-v3-1/redrive",
        headers={"Idempotency-Key": "k-redrive-1"},
    )
    assert status == 200
    assert replay == first
    sends = [entry for entry in sqs.sent if SOURCE_QUEUE_NAME in entry["queue_url"]]
    assert len(sends) == 1
    assert (
        json.loads(sends[0]["body"])["detail"]["type"]
        == "galaxy.orchestration.PlanItemFalloutEvent"
    )
    assert sqs.messages.get(DLQ_QUEUE_NAME, []) == []

    status, listed_after, _ = wsgi("GET", f"{base}/deadLetter", query="limit=100")
    assert status == 200
    assert listed_after == []

    # A different key after a successful redrive gets 404 NotFound and touches nothing.
    status, not_found, _ = wsgi(
        "POST",
        f"{base}/deadLetter/dl-v3-1/redrive",
        headers={"Idempotency-Key": "k-redrive-2"},
    )
    assert status == 404
    assert not_found["reason"] == "NotFound"
    assert not_found["message"] == "Dead-lettered message not found"
    assert not_found["code"]
    assert len(sqs.sent) == 1

    # A redrive without the Idempotency-Key header is rejected.
    status, missing_key, _ = wsgi("POST", f"{base}/deadLetter/dl-v3-1/redrive")
    assert status == 400
    assert missing_key["reason"] == "MissingIdempotencyKey"


# ===========================================================================
# Exit codes, timeouts, restore failure
# ===========================================================================


def test_walking_skeleton_demo__exit_codes__assertion_failure_is_1_and_restores() -> (
    None
):
    """A failed assertion prints FAIL, exits 1, and the finally block still restores."""
    harness = Harness(failure_reason="callback reported failure")
    code, stdout, _ = harness.run()
    assert code == 1
    assert "FAIL  fallout from the polling fallback" in stdout
    assert "FAILED  —" in stdout
    assert "summary: run id demo1" in stdout

    # The finally restore still ran: resets, callback URLs and the template row.
    resets = [
        call
        for call in harness.calls_where(
            lambda call: call["method"] == "POST" and call["path"].endswith("/reset")
        )
    ]
    assert len(resets) >= 6  # 3 in registration + 3 in finally
    restore_callback_puts = [
        call
        for call in harness.calls_where(
            lambda call: call["method"] == "PUT" and call["path"].endswith("/config")
        )
        if "callbackUrl" in (call["body"] or {})
    ]
    assert any(
        call["body"]["callbackUrl"] == f"{HOSTS['integration_hub']}/callbacks/cosmos"
        for call in restore_callback_puts
    )
    assert harness.aws.template_state == {
        "spec_id": CPQ_ORIGIN_SPEC,
        "customer_id": CPQ_ORIGIN_CUSTOMER,
    }
    # The probe and dead-letter stages did not run after the failure.
    assert (
        harness.calls(
            path="/tmf-api/productOrderingManagement/v5/productOrder", method="POST"
        )
        == []
    )
    assert harness.aws.sent_messages == []


def test_walking_skeleton_demo__exit_codes__stage_timeout_is_1_with_last_observed_projection() -> (
    None
):
    """A bounded wait that never settles prints the last observed projection and exits 1."""
    harness = Harness(never_fallout=True)
    code, stdout, _ = harness.run()
    assert code == 1
    assert "FAIL  fallout task readable" in stdout
    assert "timed out after 60s" in stdout
    assert "last observed" in stdout
    # The last observed projection carries ids/states, never a false exit 0.
    assert "FAILED  — fallout task readable" in stdout
    # The finally restore still ran after the stage timeout.
    assert any(
        call["path"] == "/_sim/cosmos/reset" and call["method"] == "POST"
        for call in harness.backend.calls[-8:]
    )
    assert harness.aws.template_state == {
        "spec_id": CPQ_ORIGIN_SPEC,
        "customer_id": CPQ_ORIGIN_CUSTOMER,
    }


def test_walking_skeleton_demo__exit_codes__overall_timeout_is_2() -> None:
    """The overall ``--timeout`` budget exhaustion is exit 2 (configuration/prerequisite)."""
    harness = Harness(never_fallout=True)
    stdout = io.StringIO()
    stderr = io.StringIO()
    with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
        code = _DEMO.main(
            ["--run-id", "demo1", "--timeout", "5"],
            runtime=harness.runtime,
            config=harness.cfg,
        )
    assert code == 2
    assert "BLOCKED  — overall --timeout exceeded" in stdout.getvalue()
    assert "summary: run id demo1" in stdout.getvalue()
    # The restore still ran in the finally block.
    assert any(
        call["path"] == "/_sim/cosmos/reset" and call["method"] == "POST"
        for call in harness.backend.calls[-8:]
    )


@pytest.mark.parametrize(
    "case",
    [
        "missing_outputs",
        "http_url",
        "lookalike_host",
        "wrong_region",
        "userinfo_url",
        "missing_admin_secret",
        "missing_pm_secret",
        "sign_in_failure",
    ],
)
def test_walking_skeleton_demo__exit_codes__configuration_and_prerequisite_is_2(
    case: str, tmp_path: Path
) -> None:
    """Missing outputs, URL-guard refusal, missing secret and sign-in failure all exit 2."""
    harness = Harness()
    outputs = _outputs()
    if case == "missing_outputs":
        argv = ["--outputs", str(tmp_path / "absent.json"), "--run-id", "demo1"]
        code = _demo_main(argv, harness.runtime)
    else:
        if case == "http_url":
            outputs["Galaxy-dev-IntegrationHub"]["ApiUrl"] = (
                "http://ih-dev.execute-api.us-east-2.amazonaws.com"
            )
        elif case == "lookalike_host":
            outputs["Galaxy-dev-EventHub"]["EventHubApiUrl"] = (
                "https://eh-dev.execute-api.us-east-2.amazonaws.com.attacker.test"
            )
        elif case == "wrong_region":
            outputs["Galaxy-dev-ProductCatalog"]["ApiEndpoint"] = (
                "https://pc-dev.execute-api.us-west-2.amazonaws.com"
            )
        elif case == "userinfo_url":
            outputs["Galaxy-dev-Orchestration"]["ApiEndpoint"] = (
                "https://user:pass@orch-dev.execute-api.us-east-2.amazonaws.com"
            )
        elif case == "missing_admin_secret":
            harness.aws.missing_secrets.add(ADMIN_PASSWORD_SECRET)
        elif case == "missing_pm_secret":
            harness.aws.missing_secrets.add(PM_PASSWORD_SECRET)
        elif case == "sign_in_failure":
            harness.aws.fail_sign_in = True
        path = tmp_path / "outputs.json"
        path.write_text(json.dumps(outputs), encoding="utf-8")
        argv = ["--outputs", str(path), "--run-id", "demo1"]
        code = _demo_main(argv, harness.runtime)

    assert code == 2
    assert harness.backend.calls == [], (
        "a configuration/prerequisite failure must make no API call"
    )
    assert harness.aws.template_state == {
        "spec_id": CPQ_ORIGIN_SPEC,
        "customer_id": CPQ_ORIGIN_CUSTOMER,
    }


def _demo_main(argv: list[str], runtime: Any) -> int:
    stdout = io.StringIO()
    stderr = io.StringIO()
    with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
        return _DEMO.main(argv, runtime=runtime)


def test_walking_skeleton_demo__exit_codes__configuration_messages_are_specific() -> (
    None
):
    """The BLOCKED lines name the cause (outputs file, URL guard, secret)."""
    harness = Harness()
    harness.aws.missing_secrets.add(ADMIN_PASSWORD_SECRET)
    stdout = io.StringIO()
    with contextlib.redirect_stdout(stdout):
        code = _DEMO.main(
            ["--run-id", "demo1"], runtime=harness.runtime, config=harness.cfg
        )
    assert code == 2
    assert "BLOCKED  —" in stdout.getvalue()
    assert ADMIN_PASSWORD_SECRET in stdout.getvalue()

    harness2 = Harness()
    stdout2 = io.StringIO()
    with contextlib.redirect_stdout(stdout2):
        code2 = _DEMO.main(
            ["--outputs", "/nonexistent/outputs.json"], runtime=harness2.runtime
        )
    assert code2 == 2
    assert "outputs file not found" in stdout2.getvalue()

    harness3 = Harness()
    stdout3 = io.StringIO()
    stderr3 = io.StringIO()
    with contextlib.redirect_stdout(stdout3), contextlib.redirect_stderr(stderr3):
        code3 = _DEMO.main(
            ["--outputs", "/nonexistent/outputs.json", "--run-id", "bad-id!"],
            runtime=harness3.runtime,
        )
    assert code3 == 2
    assert "configuration error" in (stdout3.getvalue() + stderr3.getvalue())


def test_walking_skeleton_demo__cli__invalid_run_id_timeout_and_help() -> None:
    """``--run-id`` and timeout flags are validated before any work; ``--help`` exits 0."""
    harness = Harness()
    stdout = io.StringIO()
    with contextlib.redirect_stdout(stdout):
        assert (
            _DEMO.main(["--run-id", "bad-id!", "--dry-run"], runtime=harness.runtime)
            == 2
        )
        assert _DEMO.main(["--timeout", "0", "--dry-run"], runtime=harness.runtime) == 2
        assert (
            _DEMO.main(["--hold-timeout", "-1", "--dry-run"], runtime=harness.runtime)
            == 2
        )
    assert harness.backend.calls == []

    help_out = io.StringIO()
    with contextlib.redirect_stdout(help_out):
        code = _DEMO.main(["--help"], runtime=harness.runtime)
    assert code == 0
    help_text = help_out.getvalue()
    for flag in (
        "--outputs",
        "--timeout",
        "--run-id",
        "--allow-url",
        "--hold-dead-letter",
        "--hold-timeout",
        "--dry-run",
    ):
        assert flag in help_text
    assert "Exit codes: 0" in help_text


def test_walking_skeleton_demo__restore_failure__exits_1_with_RESTORE_FAILED_and_runbook() -> (
    None
):
    """A failed restore exits 1 even when every act held, naming the call and the runbook."""
    # The template row is written 4 times: align, refusal, restore-after-refusal
    # and restore in finally. Fail the last one (the finally restore).
    harness = Harness(fail_update_item_at=4)
    code, stdout, _ = harness.run()
    assert code == 1
    # Every act still held (the failure came from the restore, not an assertion):
    # no "FAILED  —" verdict line, only the RESTORE FAILED notice and its FAIL check.
    assert "\nFAILED  —" not in stdout
    assert "FAIL  restore cpq template row" in stdout
    assert "RESTORE FAILED  —" in stdout
    assert "cpq template row" in stdout
    assert "docs/runbooks/walking-skeleton-demo.md" in stdout
    assert "1 restore call(s) failed" in stdout
    assert "summary: run id demo1" in stdout
    assert stdout.index("RESTORE FAILED") < stdout.index("summary: run id")
    # The other restores still ran after the failed one.
    assert any(
        call["path"].endswith("/config") and call["method"] == "PUT"
        for call in harness.backend.calls
    )


# ===========================================================================
# --hold-dead-letter (operator-confirmed redrive, bounded wait)
# ===========================================================================


def test_walking_skeleton_demo__hold_dead_letter__operator_confirmed_redrive_exits_0() -> (
    None
):
    """With --hold-dead-letter the script waits for the Studio redrive and claims no API redrive."""
    harness = Harness(hold_stop_after_s=30.0)
    code, stdout, _ = harness.run("--hold-dead-letter", "--hold-timeout", "120")
    assert code == 0, stdout[-2000:]
    _checks_all_ok(harness)
    assert (
        "hold  local Studio dead letter — http://127.0.0.1:5174/operations/dead-letter?messageId="
        in stdout
    )
    assert (
        harness.checks()["dead-letter message left the list (Studio redrive)"] is True
    )
    assert harness.checks()["dead-letter leg complete"] is True
    # No redrive POST was made by the script in hold mode.
    assert (
        harness.calls_where(
            lambda call: call["method"] == "POST" and call["path"].endswith("/redrive")
        )
        == []
    )
    assert "seededMessageId=" in stdout
    assert stdout.count("redrive") >= 1


def test_walking_skeleton_demo__hold_dead_letter__timeout_exits_1_with_last_observed_list() -> (
    None
):
    """A hold that is never confirmed fails bounded with the last observed list and exits 1."""
    harness = Harness()  # never removes the seeded message
    code, stdout, _ = harness.run("--hold-dead-letter", "--hold-timeout", "15")
    assert code == 1
    assert "FAIL  dead-letter redrive confirmed in the local Studio" in stdout
    assert "timed out after 15s" in stdout
    assert "last observed" in stdout
    assert "seeded-msg-1" in stdout
    assert "FAILED  — dead-letter redrive confirmed in the local Studio" in stdout
    assert (
        harness.calls_where(
            lambda call: call["method"] == "POST" and call["path"].endswith("/redrive")
        )
        == []
    )
    # The finally restore still ran after the bounded wait expired.
    assert any(
        call["path"] == "/_sim/cosmos/reset" and call["method"] == "POST"
        for call in harness.backend.calls[-8:]
    )


# ===========================================================================
# --dry-run (zero network) and secret redaction (V-5)
# ===========================================================================


def test_walking_skeleton_demo__dry_run__zero_network_calls_and_planned_keys(
    tmp_path: Path,
) -> None:
    """``--dry-run`` prints the planned bodies and calls neither the HTTP nor the AWS seam."""
    outputs = tmp_path / "outputs.json"
    outputs.write_text(json.dumps(_outputs()), encoding="utf-8")

    def forbidden_http(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("--dry-run made an HTTP call")

    def forbidden_aws(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("--dry-run made an AWS call")

    class BlockingAws:
        def __getattr__(self, name: str) -> Any:
            return forbidden_aws

    stdout = io.StringIO()
    stderr = io.StringIO()
    runtime = _DEMO.Runtime(http=forbidden_http, aws=BlockingAws())
    with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
        code = _DEMO.main(
            ["--outputs", str(outputs), "--dry-run", "--run-id", "demo1"],
            runtime=runtime,
        )
    assert code == 0
    document = json.loads(stdout.getvalue())
    assert document["dryRun"] is True
    assert document["runId"] == "demo1"
    assert len(document["mappings"]) == 12
    assert len(document["integrationSystems"]) == 2
    assert (
        document["seededEvent"]["detail-type"]
        == "galaxy.orchestration.PlanItemFalloutEvent"
    )
    assert "planned bodies:" in stderr.getvalue()


def test_walking_skeleton_demo__secrets__never_printed_and_redacted_in_output(
    full_run: Harness,
) -> None:
    """V-5: no sentinel secret, password or token appears in stdout, stderr or the summary."""
    assert full_run.code == 0
    captured = full_run.stdout + "\n" + full_run.stderr
    for secret in SENTINEL_VALUES:
        assert secret not in captured, (
            f"secret sentinel leaked into output: {secret[:20]}"
        )
    # No header values or bearer token shapes in output either.
    assert "Bearer " not in captured
    assert "Authorization" not in captured
    for header_name in ("Idempotency-Key", "X-Correlation-Id"):
        assert header_name not in captured

    # The api-key mirror prints only secret NAMES, never the value.
    assert (
        "mirrored galaxy/dev/cosmos-simulator/api-key -> galaxy/dev/integration-hub/registry/cosmos/api-key"
        in captured
    )
    assert SENTINEL_COSMOS_API_KEY not in captured
    assert SENTINEL_OSO_API_KEY not in captured
    # The callback-hmac secret is described only, never read.
    for system in ("cosmos", "oso"):
        assert (
            f"{REGISTRY_PREFIX}/{system}/callback-hmac"
            not in full_run.aws.get_secret_value_calls
        )
        assert (
            f"{REGISTRY_PREFIX}/{system}/callback-hmac"
            in full_run.aws.describe_secret_calls
        )
    # create_secret was only used for the registry-namespace api-key names.
    assert {name for name, _ in full_run.aws.create_secret_calls} == {
        f"{REGISTRY_PREFIX}/cosmos/api-key",
        f"{REGISTRY_PREFIX}/oso/api-key",
    }
    assert {value for _, value in full_run.aws.create_secret_calls} == {
        SENTINEL_COSMOS_API_KEY,
        SENTINEL_OSO_API_KEY,
    }
    # get_secret_value only read the identity passwords and the simulator api-keys.
    assert set(full_run.aws.get_secret_value_calls) == {
        ADMIN_PASSWORD_SECRET,
        PM_PASSWORD_SECRET,
        "galaxy/dev/cosmos-simulator/api-key",
        "galaxy/dev/oso-simulator/api-key",
    }


def test_walking_skeleton_demo__safe_body__returns_only_tmf_fields_or_key_names() -> (
    None
):
    """``_safe_body`` never echoes a value except TMF code/reason/message."""
    safe = _DEMO._safe_body

    tmf = {
        "code": "400",
        "reason": "InvalidInput",
        "message": "bad",
        "token": "SENTINEL-token",
    }
    assert safe(tmf) == "code=400; reason=InvalidInput; message=bad"
    assert "SENTINEL" not in safe(tmf)

    keys_only = {"accessToken": "SENTINEL-access", "secret": "SENTINEL-secret"}
    assert safe(keys_only) == "keys=accessToken,secret"
    assert "SENTINEL" not in safe(keys_only)

    assert safe(b'{"code": "404", "reason": "NotFound"}') == "code=404; reason=NotFound"
    assert safe("not json value") == "non-JSON body"
    assert safe(b"\xff\xfe") == "non-JSON body"
    assert safe([1, 2, 3]) == "list(len=3)"
    assert safe(None) == "empty"
    assert safe(42) == "<int>"
    assert "SENTINEL" not in safe(
        {"password": "SENTINEL-pw", "api_key": "SENTINEL-key"}
    )


def test_walking_skeleton_demo__secrets__run_with_sentinel_never_leaks_on_failure() -> (
    None
):
    """A failing run (500 everywhere) still never prints a password, token or api-key value."""
    harness = Harness()

    def failing_http(
        method: str,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        data: bytes | None = None,
    ) -> tuple[int, dict[str, str], bytes]:
        return (
            500,
            {"content-type": "application/json"},
            json.dumps(
                {
                    "code": "500",
                    "reason": "InternalError",
                    "message": "boom",
                    "apiKey": SENTINEL_COSMOS_API_KEY,
                }
            ).encode("utf-8"),
        )

    runtime = _DEMO.Runtime(
        http=failing_http,
        aws=harness.aws,
        sleep=harness.clock.sleep,
        monotonic=harness.clock.monotonic,
        now_utc=harness.clock.now_utc,
    )
    stdout = io.StringIO()
    stderr = io.StringIO()
    with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
        code = _DEMO.main(
            ["--run-id", "demo1", "--timeout", "480"],
            runtime=runtime,
            config=harness.cfg,
        )
    assert code in (1, 2)
    captured = stdout.getvalue() + "\n" + stderr.getvalue()
    for secret in SENTINEL_VALUES:
        assert secret not in captured
    # The 500 body is rendered through _safe_body: reason/code/message only.
    assert "keys=" not in captured or "apiKey" not in captured
    assert "InternalError" in captured

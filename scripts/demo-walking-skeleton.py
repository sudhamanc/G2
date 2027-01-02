#!/usr/bin/env python3
"""Walking-skeleton demo for Galaxy 2.0 (change wire-walking-skeleton-demo).

One command that configures the delivered dev stacks through their delivered
management APIs and drives Acts 1-4, the compensation probe and the
dead-letter leg (tasks 2.1-2.5).

Constraints
-----------
- Python standard library only. ``boto3`` and
  ``tests/integration/cognito_auth.py`` are imported lazily after argument
  parsing, so ``--help`` and ``--dry-run`` work offline.
- Region ``us-east-2``; every API base URL passes ``_guarded_api_url``:
  ``https``, no userinfo, and a host equal to or ending in
  ``.execute-api.us-east-2.amazonaws.com``. ``--allow-url`` is a local
  self-check override narrowed to loopback hosts (``localhost``, ``127.0.0.1``,
  ``[::1]``) and still refuses ``http``, userinfo and every non-loopback host
  (threat-model ADV-1 m-5307).
- Secrets are read at run time, kept in memory only and never printed; output
  carries ids, states and reasons only.

Seams (for the tests in tasks 4.3 and 4.4)
-----------------------------------------
``Runtime`` holds every I/O the stages touch:

- ``runtime.http(method, url, *, headers=None, data=None)`` returns
  ``(status: int, headers: dict[str, str], body: bytes)``. The production
  default is ``http_request`` (stdlib ``urllib``, no headers logged).
- ``runtime.aws`` is an object with ``describe_secret(name) -> dict | None``,
  ``get_secret_value(name) -> str | None``, ``create_secret(name, value) -> dict``,
  ``sign_in(username, password, client_id) -> dict``,
  ``get_item(table, key) -> dict | None``,
  ``update_item(table, key, update_expression, expression_attribute_values) -> dict``,
  ``get_queue_url(queue_name) -> str`` and
  ``send_message(queue_url, message_body) -> dict``. The production default is
  ``AwsAdapter`` (lazy boto3; ``sign_in`` via ``cognito_auth.sign_in``).
- ``runtime.sleep(seconds)``, ``runtime.monotonic() -> float`` and
  ``runtime.now_utc() -> datetime`` (timezone-aware UTC).

``main(argv=None, *, runtime=None, config=None)`` returns the exit code.

Exit codes
----------
0  every assertion held
1  an assertion failed, or a restore call failed (``RESTORE FAILED``)
2  configuration, prerequisite or overall ``--timeout`` error
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import math
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_OUTPUTS = "infra/cdk-outputs.dev.json"
REGION = "us-east-2"

STACK_IDENTITY = "Galaxy-dev-Identity"
STACK_INTEGRATION_HUB = "Galaxy-dev-IntegrationHub"
STACK_EVENT_HUB = "Galaxy-dev-EventHub"
STACK_PRODUCT_CATALOG = "Galaxy-dev-ProductCatalog"
STACK_SERVICE_CATALOG = "Galaxy-dev-ServiceCatalog"
STACK_PRODUCT_ORDERING = "Galaxy-dev-ProductOrdering"
STACK_SERVICE_ORDERING = "Galaxy-dev-ServiceOrdering"
STACK_ORCHESTRATION = "Galaxy-dev-Orchestration"
STACK_PROJECT_MANAGEMENT = "Galaxy-dev-ProjectManagement"
STACK_COSMOS = "Galaxy-dev-CosmosSimulator"
STACK_OSO = "Galaxy-dev-OsoSimulator"
STACK_CPQ = "Galaxy-dev-CpqSimulator"
STACK_WEB_HOSTING = "Galaxy-dev-WebHosting"

INTEGRATION_HUB_MANAGEMENT_BASE = "/tmf-api/integrationHubManagement/v5"
EVENT_HUB_BASE = "/tmf-api/event/v4"
PRODUCT_CATALOG_BASE = "/tmf-api/productCatalogManagement/v5"
SERVICE_CATALOG_BASE = "/tmf-api/serviceCatalogManagement/v5"
PRODUCT_ORDERING_BASE = "/tmf-api/productOrderingManagement/v5"
SERVICE_ORDERING_BASE = "/tmf-api/serviceOrderingManagement/v5"
ORCHESTRATION_BASE = "/tmf-api/processFlowManagement/v4"
PROJECT_MANAGEMENT_BASE = "/tmf-api/projectManagement/v5"

#: API Gateway suffix for the approved dev Region. No other Region is accepted.
ALLOWED_API_HOST = "execute-api.us-east-2.amazonaws.com"
ALLOWED_API_HOST_SUFFIX = "." + ALLOWED_API_HOST
#: ``--allow-url`` accepts only these hosts (``urlsplit`` strips the [::1] brackets).
LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})

REQUEST_TIMEOUT_S = 30.0

RESTORE_RUNBOOK = "docs/runbooks/walking-skeleton-demo.md"

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_BLOCKED = 2

#: Registry ids (wiring values, pinned by the change).
SYSTEM_IDS = ("cosmos", "oso")

#: Secret names only; values are read at run time, in memory only and never printed.
ADMIN_PASSWORD_SECRET = "galaxy/dev/identity/admin-user-password"
PM_PASSWORD_SECRET = "galaxy/dev/identity/pm-user-password"
ADMIN_USERNAME = "galaxy-admin"
PM_USERNAME = "galaxy-pm"
REGISTRY_SECRET_PREFIX = "galaxy/dev/integration-hub/registry"

#: Event-hub listener for the dead-letter leg (design D8).
HUB_LISTENER_CALLBACK = "sqs:walking-skeleton-demo"
HUB_LISTENER_CONSUMER_ID = "walking-skeleton-demo"
HUB_LISTENER_QUERY = "component=orchestration"

#: CPQ template row alignment (design D2; the one direct data write, restored in finally).
CPQ_TEMPLATE_ID = "tpl-ott-dia-3site"
CPQ_TEMPLATE_PK = "TEMPLATE#tpl-ott-dia-3site"
CPQ_TEMPLATE_SK = "TEMPLATE"
CPQ_TEMPLATE_CUSTOMER_ID = "customer-a"
CPQ_TEMPLATE_UPDATE_EXPRESSION = (
    "SET productOrder.productOrderItem[0].product.productSpecification.id = :vid, "
    "productOrder.relatedParty[0].partyOrPartyRole.id = :cid"
)

#: Act 1 catalog artifacts (design D9/D13; every artifact is run-suffixed and fresh per run).
PRODUCT_SPEC_BASE_NAME = "Walking Skeleton OTT Security"
PRODUCT_SPEC_DRAFT_NAME = "Walking Skeleton OTT Security Draft"
PRODUCT_FAMILY_PREFIX = "walking-skeleton"
PRODUCT_DRAFT_FAMILY_PREFIX = "walking-skeleton-draft"
CFS_SPEC_BASE_NAME = "Walking Skeleton CFS"
PATTERN_BASE_NAME = "walking-skeleton"
ARCHETYPE_CODE = "pure-service"
CFS_SERVICE_ROLE = "CFS"

#: Fulfillment pattern values pinned by the change (callSystem-only; design D9).
PATTERN_STEP_IDS = ("pilot-check", "cosmos-activate", "oso-activate", "service-live")
PATTERN_JEOPARDY_AFTER = "PT18S"
PATTERN_POLL_INTERVAL = "PT5S"
PATTERN_TIMEOUT = "PT30M"
SYNC_STEP_RETRY_POLICY = {
    "maxAttempts": 1,
    "initialInterval": "PT1S",
    "backoffCoefficient": 1.0,
    "maxInterval": "PT1S",
}
ACTIVATE_STEP_RETRY_POLICY = {
    "maxAttempts": 2,
    "initialInterval": "PT5S",
    "backoffCoefficient": 2.0,
    "maxInterval": "PT10S",
}

#: Decomposition rule predicate and targets (design D9).
RULE_CONDITION_CHARACTERISTIC = "bandwidthMbps"
RULE_CONDITION_MIN = 100
RULE_CONDITION_MAX = 1000
RULE_MULTIPLICITY = "perSite"

#: Act 2 CPQ submission legs (design Flow 1; one target identity per leg).
CPQ_SUBMISSION_CHANNEL = "sync"
CPQ_MAIN_LEG = "main"
CPQ_DRAFT_LEG = "draft-refusal"
CPQ_SCENARIO_HAPPY = "happy"

#: Act 3 main-order leg and Act 4 projections (design D9(a), D10; values pinned).
ACT3_COSMOS_SCENARIO = "partial-failure"
ACT3_COSMOS_SEED = "demo-seed-1"
ACT3_COSMOS_CALLBACK_DELAY_MS = 500
ACT3_OSO_SCENARIO = "late-callback"
ACT3_OSO_CALLBACK_DELAY_MS = 25000
RETRY_COSMOS_SCENARIO = "happy-path"
RETRY_COSMOS_CALLBACK_DELAY_MS = 500
FALLOUT_FAILURE_REASON = "polling reported failure"
FALLOUT_RETRY_ACTION = "retry"
FALLOUT_RETRY_COMMENT = "Target recovered; retrying."
MAIN_ORDER_SITE_LIST = ("site-a", "site-b", "site-c")
MAIN_ORDER_FAILING_SITE = "site-c"
MAIN_ORDER_ACTIVATE_STEPS = ("cosmos-activate", "oso-activate")
MAIN_ORDER_FAILING_STEP = "cosmos-activate"
MAIN_ORDER_ITEM_COUNT = 12
MAIN_ORDER_ITEMS_COMPLETED = 12
MAIN_ORDER_PATTERN_VERSION = 1
#: Delivered plan-item state vocabulary (``orchestration.domain.ITEM_STATES``,
#: the ``job.state`` enum): the plan check asserts membership, never a specific
#: state, because states advance during the run (design §13).
PLAN_ITEM_STATE_VOCABULARY = (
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
)
MAIN_ORDER_FIRST_ATTEMPT = 1
MAIN_ORDER_RETRY_ATTEMPT = 2
MAIN_ORDER_JEOPARDY_REASON = "order item 1 in jeopardy"
COSMOS_WORK_RECORD_COUNT = 4
OSO_WORK_RECORD_COUNT = 3
POLL_INTERVAL_S = 3.0
#: Per-wait poll cadences sized to each stage deadline (design › NFRs › Demo
#: request budget and the timing budgets): a slower cadence cuts projection
#: reads while worst-case detection stays inside the pinned budgets
#: (jeopardy raised on all six <= 60 s at PT18S; fallout and completion <= 60 s; retry
#: <= 90 s; probe fallout <= 60 s; probe partial <= 30 s). Every wait still
#: sleeps through ``Runtime.sleep`` so the overall ``--timeout`` applies.
JEOPARDY_POLL_INTERVAL_S = 6.0
FALLOUT_POLL_INTERVAL_S = 6.0
RETRY_POLL_INTERVAL_S = 12.0
COMPLETION_POLL_INTERVAL_S = 6.0
PROBE_POLL_INTERVAL_S = 6.0
PROBE_FALLOUT_POLL_INTERVAL_S = 12.0
PROBE_PARTIAL_POLL_INTERVAL_S = POLL_INTERVAL_S
PLAN_BUILT_TIMEOUT_S = 60.0
#: Budget for every activate job's wait timer to fire: the coordinator starts
#: them over several seconds, then each waits ``PT18S``.
JEOPARDY_RAISE_TIMEOUT_S = 60.0
JEOPARDY_WAIT_REASON = "wait-timeout"
JEOPARDY_WAIT_S = 18
FALLOUT_READY_TIMEOUT_S = 60.0
RETRY_COMPLETE_TIMEOUT_S = 90.0
ORDER_COMPLETION_TIMEOUT_S = 60.0
PROJECTION_REFRESH_TIMEOUT_S = 30.0

#: Compensation probe leg (design D9(b); values pinned).
PROBE_COSMOS_SCENARIO = "rejection-after-accept"
PROBE_OSO_SCENARIO = "happy-path"
PROBE_OSO_CALLBACK_DELAY_MS = 500
PROBE_SPEC_VERSION = "1"
PROBE_BANDWIDTH_MBPS = 500
PROBE_SITE_CODE = "site-probe"
PROBE_SITE_NAME = "Probe site"
PROBE_CUSTOMER_ID = "customer-a"
PROBE_CUSTOMER_NAME = "Acme Enterprises"
PROBE_COMPLETION_DATE = "2027-01-20T00:00:00Z"
PROBE_EXTERNAL_ID_PREFIX = "wsk-probe"
PROBE_ITEM_COUNT = 4
PROBE_COMPENSATE_ACTION = "compensate"
PROBE_PLAN_STATE = "partial"
PROBE_ORDER_STATE = "inProgress"
PROBE_COMPLETED_STEPS = ("oso-activate", "service-live")
PROBE_OSO_COMPLETE_TIMEOUT_S = 60.0
PROBE_PARTIAL_TIMEOUT_S = 30.0
PROBE_ORDER_STATE_TIMEOUT_S = 30.0
FALLOUT_TASK_OPEN_STATE = "open"
FALLOUT_TASK_RESOLVED_STATE = "resolved"

#: Dead-letter leg (design D8, D11; values pinned).
DEAD_LETTER_QUEUE_NAME = "galaxy-eventhub-walking-skeleton-demo-dlq"
DEAD_LETTER_CONSUMER_ID = HUB_LISTENER_CONSUMER_ID
DEAD_LETTER_LIST_LIMIT = 100
DEAD_LETTER_LIST_TIMEOUT_S = 30.0
DEAD_LETTER_VIEW_URL = "http://127.0.0.1:5174/operations/dead-letter"
SEEDED_EVENT_VERSION = "0"
SEEDED_EVENT_DETAIL_TYPE = "galaxy.orchestration.PlanItemFalloutEvent"
SEEDED_EVENT_TYPE_NAME = "PlanItemFalloutEvent"
SEEDED_EVENT_SOURCE = "urn:galaxy:orchestration"
SEEDED_EVENT_DRY_RUN_TIME = "2027-01-01T00:00:00Z"

#: ``(status, headers, body bytes)`` returned by ``Runtime.http``.
HttpResponse = tuple[int, dict[str, str], bytes]
HttpCallable = Callable[..., HttpResponse]


class DemoFailed(Exception):
    """An assertion, step or restore call failed (exit 1)."""


class DemoBlocked(Exception):
    """A configuration, prerequisite or overall-timeout error (exit 2)."""


# ---------------------------------------------------------------------------
# Runtime seams: HTTP and AWS adapters (stdlib only until first use)
# ---------------------------------------------------------------------------


def http_request(
    method: str,
    url: str,
    *,
    headers: Mapping[str, str] | None = None,
    data: bytes | None = None,
) -> HttpResponse:
    """Production ``Runtime.http``: one stdlib HTTPS request; headers are never logged."""
    request = urllib.request.Request(url, data=data, method=method.upper())
    for key, value in (headers or {}).items():
        request.add_header(key, value)
    try:
        with urllib.request.urlopen(request, timeout=REQUEST_TIMEOUT_S) as response:
            return response.status, dict(response.headers), response.read()
    except urllib.error.HTTPError as exc:
        return exc.code, dict(exc.headers), exc.read()
    except (urllib.error.URLError, OSError) as exc:
        reason = getattr(exc, "reason", None) or type(exc).__name__
        raise DemoFailed(f"could not reach {url}: {reason}") from exc


def _utc_now() -> datetime:
    # timezone.utc (not datetime.UTC) keeps the script runnable on the
    # operator's system python3 (3.9) as well as the 3.13 uv environment.
    return datetime.now(timezone.utc)  # noqa: UP017


def _load_cognito_auth() -> Any:
    """Load ``tests/integration/cognito_auth.py`` lazily (never at module import)."""
    path = ROOT / "tests" / "integration" / "cognito_auth.py"
    if not path.is_file():
        raise DemoBlocked(f"cognito_auth helper not found: {path}")
    try:
        spec = importlib.util.spec_from_file_location("galaxy_demo_cognito_auth", path)
        if spec is None or spec.loader is None:
            raise DemoBlocked(f"cognito_auth helper could not be loaded: {path}")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    except DemoBlocked:
        raise
    except Exception as exc:  # pragma: no cover - import-time failure
        raise DemoBlocked(
            f"cognito_auth helper could not be loaded: {type(exc).__name__}"
        ) from exc
    return module


class AwsAdapter:
    """Production ``Runtime.aws``: lazy ``boto3``; secret values are never printed."""

    def _client(self, service: str) -> Any:
        try:
            import boto3
        except ImportError as exc:
            raise DemoBlocked(
                "boto3 is required for the AWS steps; run with "
                "'uv run --with boto3 python scripts/demo-walking-skeleton.py'"
            ) from exc
        return boto3.client(service, region_name=REGION)

    @staticmethod
    def _error_code(exc: Exception) -> str:
        response = getattr(exc, "response", None)
        if isinstance(response, dict):
            error = response.get("Error")
            if isinstance(error, dict) and isinstance(error.get("Code"), str):
                return str(error["Code"])
        return type(exc).__name__

    @classmethod
    def _missing(cls, exc: Exception) -> bool:
        return cls._error_code(exc) == "ResourceNotFoundException"

    def describe_secret(self, name: str) -> dict[str, Any] | None:
        client = self._client("secretsmanager")
        try:
            return dict(client.describe_secret(SecretId=name))
        except Exception as exc:
            if self._missing(exc):
                return None
            raise DemoBlocked(
                f"describe_secret failed for '{name}': {self._error_code(exc)}"
            ) from exc

    def get_secret_value(self, name: str) -> str | None:
        client = self._client("secretsmanager")
        try:
            response = client.get_secret_value(SecretId=name)
        except Exception as exc:
            if self._missing(exc):
                return None
            raise DemoBlocked(
                f"get_secret_value failed for '{name}': {self._error_code(exc)}"
            ) from exc
        value = response.get("SecretString")
        return value if isinstance(value, str) else None

    def create_secret(self, name: str, value: str) -> dict[str, Any]:
        client = self._client("secretsmanager")
        try:
            return dict(client.create_secret(Name=name, SecretString=value))
        except Exception as exc:
            raise DemoBlocked(
                f"create_secret failed for '{name}': {self._error_code(exc)}"
            ) from exc

    def sign_in(self, username: str, password: str, client_id: str) -> dict[str, Any]:
        module = _load_cognito_auth()
        try:
            result = module.sign_in(username, password, client_id, REGION)
        except Exception as exc:
            raise DemoBlocked(
                f"Cognito sign-in failed for '{username}': {type(exc).__name__}"
            ) from exc
        if not isinstance(result, dict):
            raise DemoBlocked(
                f"Cognito sign-in for '{username}' returned no AuthenticationResult"
            )
        return dict(result)

    def get_item(self, table: str, key: dict[str, Any]) -> dict[str, Any] | None:
        client = self._client("dynamodb")
        try:
            response = client.get_item(TableName=table, Key=key)
        except Exception as exc:
            raise DemoFailed(
                f"get_item failed on '{table}': {self._error_code(exc)}"
            ) from exc
        item = response.get("Item")
        return dict(item) if isinstance(item, dict) else None

    def update_item(
        self,
        table: str,
        key: dict[str, Any],
        update_expression: str,
        expression_attribute_values: dict[str, Any],
    ) -> dict[str, Any]:
        client = self._client("dynamodb")
        try:
            return dict(
                client.update_item(
                    TableName=table,
                    Key=key,
                    UpdateExpression=update_expression,
                    ExpressionAttributeValues=expression_attribute_values,
                )
            )
        except Exception as exc:
            raise DemoFailed(
                f"update_item failed on '{table}': {self._error_code(exc)}"
            ) from exc

    def get_queue_url(self, queue_name: str) -> str:
        client = self._client("sqs")
        try:
            response = client.get_queue_url(QueueName=queue_name)
        except Exception as exc:
            raise DemoFailed(
                f"get_queue_url failed for '{queue_name}': {self._error_code(exc)}"
            ) from exc
        url = response.get("QueueUrl")
        if not isinstance(url, str) or not url:
            raise DemoFailed(f"get_queue_url returned no URL for '{queue_name}'")
        return url

    def send_message(self, queue_url: str, message_body: str) -> dict[str, Any]:
        client = self._client("sqs")
        try:
            return dict(client.send_message(QueueUrl=queue_url, MessageBody=message_body))
        except Exception as exc:
            raise DemoFailed(
                f"send_message failed: {self._error_code(exc)}"
            ) from exc


@dataclass
class Runtime:
    """Every I/O seam the stages touch; tests inject fakes for all five fields."""

    http: HttpCallable = http_request
    aws: Any = field(default_factory=AwsAdapter)
    sleep: Callable[[float], None] = time.sleep
    monotonic: Callable[[], float] = time.monotonic
    now_utc: Callable[[], datetime] = _utc_now


# ---------------------------------------------------------------------------
# Configuration: outputs file, URL guard, guarded bases
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Config:
    """Guarded dev configuration resolved from ``infra/cdk-outputs.dev.json``."""

    integration_hub_url: str
    integration_hub_management_url: str
    event_hub_url: str
    product_catalog_url: str
    service_catalog_url: str
    product_ordering_url: str
    service_ordering_url: str
    orchestration_url: str
    project_management_url: str
    product_ordering_api_url: str
    cosmos_sim_url: str
    oso_sim_url: str
    cpq_sim_url: str
    studio_url: str
    portal_url: str
    cpq_state_table: str
    cognito_domain: str
    cognito_pool_id: str
    cognito_web_client_id: str


def _resolve_outputs_path(path: str | Path) -> Path:
    candidate = Path(path)
    if not candidate.is_absolute():
        candidate = ROOT / candidate
    return candidate


def load_outputs(path: str | Path = DEFAULT_OUTPUTS) -> dict[str, Any]:
    """Read the CDK outputs JSON (stack name -> output map); missing or bad -> exit 2.

    Relative paths resolve against the repository root (so the default works
    from any directory).
    """
    resolved = _resolve_outputs_path(path)
    if not resolved.is_file():
        raise DemoBlocked(
            f"outputs file not found: {resolved} "
            "(deploy the dev stacks or pass --outputs)"
        )
    try:
        raw = resolved.read_text(encoding="utf-8")
    except OSError as exc:
        raise DemoBlocked(
            f"outputs file is unreadable: {resolved} ({type(exc).__name__})"
        ) from exc
    try:
        data = json.loads(raw)
    except ValueError as exc:
        raise DemoBlocked(f"outputs file is not valid JSON: {resolved}") from exc
    if not isinstance(data, dict):
        raise DemoBlocked(f"outputs file must map stack names to outputs: {resolved}")
    return data


def _guarded_api_url(url: str, allow_url: bool = False) -> str:
    """Guard an API base URL: https, no userinfo, execute-api.us-east-2 host.

    ``allow_url`` (local self-check only) narrows the override to loopback
    hosts (``localhost``, ``127.0.0.1``, ``[::1]``); ``http``, userinfo and
    every non-loopback host are still refused (ADV-1 m-5307).
    """
    if not isinstance(url, str) or not url.strip():
        raise DemoBlocked("URL guard: an API URL is missing or empty")
    raw = url.strip()
    parsed = urllib.parse.urlsplit(raw)
    scheme = (parsed.scheme or "").lower()
    if scheme != "https":
        raise DemoBlocked(
            f"URL guard: only https URLs are allowed, got scheme '{scheme or 'none'}'"
        )
    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        raise DemoBlocked("URL guard: credentials (userinfo) are not allowed in an API URL")
    host = (parsed.hostname or "").lower()
    if not host:
        raise DemoBlocked("URL guard: the API URL has no host")
    if allow_url:
        if host in LOOPBACK_HOSTS:
            return raw
        raise DemoBlocked(
            "URL guard: --allow-url accepts only loopback hosts "
            f"(localhost, 127.0.0.1, [::1]); '{host}' is refused"
        )
    if host != ALLOWED_API_HOST and not host.endswith(ALLOWED_API_HOST_SUFFIX):
        raise DemoBlocked(
            f"URL guard: host '{host}' is not an API Gateway endpoint in {REGION} "
            f"(host must equal or end in {ALLOWED_API_HOST_SUFFIX})"
        )
    return raw


def _guarded_link_url(url: str) -> str:
    """Guard a printed link URL (Studio/Portal): http(s) only, no userinfo, has a host.

    Links are only printed (never called), so they are not held to the
    execute-api host rule; a loopback dev Studio (http://127.0.0.1:5174) is valid.
    """
    if not isinstance(url, str) or not url.strip():
        raise DemoBlocked("URL check: a link URL is missing or empty")
    raw = url.strip()
    parsed = urllib.parse.urlsplit(raw)
    scheme = (parsed.scheme or "").lower()
    if scheme not in ("https", "http"):
        raise DemoBlocked(
            f"URL check: link URLs must be http or https, got scheme '{scheme or 'none'}'"
        )
    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        raise DemoBlocked("URL check: credentials (userinfo) are not allowed in a link URL")
    if not parsed.hostname:
        raise DemoBlocked("URL check: the link URL has no host")
    return raw


def _require_output(outputs: Mapping[str, Any], stack: str, key: str) -> str:
    stack_outputs = outputs.get(stack)
    if not isinstance(stack_outputs, Mapping):
        raise DemoBlocked(f"outputs file has no '{stack}' stack; deploy it first")
    value = stack_outputs.get(key)
    if value is None or not str(value).strip():
        raise DemoBlocked(f"outputs file has no '{stack}' output '{key}'")
    return str(value).strip()


def load_config(outputs: Mapping[str, Any], allow_url: bool = False) -> Config:
    """Build the guarded ``Config`` from parsed outputs; any gap exits 2."""
    integration_hub_base = _guarded_api_url(
        _require_output(outputs, STACK_INTEGRATION_HUB, "ApiUrl"), allow_url
    ).rstrip("/")
    event_hub_base = _guarded_api_url(
        _require_output(outputs, STACK_EVENT_HUB, "EventHubApiUrl"), allow_url
    ).rstrip("/")
    product_catalog_base = _guarded_api_url(
        _require_output(outputs, STACK_PRODUCT_CATALOG, "ApiEndpoint"), allow_url
    ).rstrip("/")
    service_catalog_base = _guarded_api_url(
        _require_output(outputs, STACK_SERVICE_CATALOG, "ApiEndpoint"), allow_url
    ).rstrip("/")
    product_ordering_base = _guarded_api_url(
        _require_output(outputs, STACK_PRODUCT_ORDERING, "ApiEndpoint"), allow_url
    ).rstrip("/")
    service_ordering_base = _guarded_api_url(
        _require_output(outputs, STACK_SERVICE_ORDERING, "ApiEndpoint"), allow_url
    ).rstrip("/")
    orchestration_base = _guarded_api_url(
        _require_output(outputs, STACK_ORCHESTRATION, "ApiEndpoint"), allow_url
    ).rstrip("/")
    project_management_base = _guarded_api_url(
        _require_output(outputs, STACK_PROJECT_MANAGEMENT, "ApiEndpoint"), allow_url
    ).rstrip("/")
    cosmos_base = _guarded_api_url(
        _require_output(outputs, STACK_COSMOS, "ApiEndpoint"), allow_url
    ).rstrip("/")
    oso_base = _guarded_api_url(
        _require_output(outputs, STACK_OSO, "ApiEndpoint"), allow_url
    ).rstrip("/")
    cpq_base = _guarded_api_url(
        _require_output(outputs, STACK_CPQ, "ApiEndpoint"), allow_url
    ).rstrip("/")
    studio_url = _guarded_link_url(
        _require_output(outputs, STACK_WEB_HOSTING, "StudioUrl")
    ).rstrip("/")
    portal_url = _guarded_link_url(
        _require_output(outputs, STACK_WEB_HOSTING, "PortalUrl")
    ).rstrip("/")
    domain = _require_output(outputs, STACK_IDENTITY, "UserPoolDomain")
    if ".amazoncognito.com" not in domain:
        domain = f"{domain}.auth.{REGION}.amazoncognito.com"
    return Config(
        integration_hub_url=integration_hub_base,
        integration_hub_management_url=(
            integration_hub_base + INTEGRATION_HUB_MANAGEMENT_BASE
        ),
        event_hub_url=event_hub_base + EVENT_HUB_BASE,
        product_catalog_url=product_catalog_base + PRODUCT_CATALOG_BASE,
        service_catalog_url=service_catalog_base + SERVICE_CATALOG_BASE,
        product_ordering_url=product_ordering_base + PRODUCT_ORDERING_BASE,
        service_ordering_url=service_ordering_base + SERVICE_ORDERING_BASE,
        orchestration_url=orchestration_base + ORCHESTRATION_BASE,
        project_management_url=project_management_base + PROJECT_MANAGEMENT_BASE,
        product_ordering_api_url=product_ordering_base,
        cosmos_sim_url=cosmos_base + "/_sim/cosmos",
        oso_sim_url=oso_base + "/_sim/oso",
        cpq_sim_url=cpq_base + "/_sim/cpq",
        studio_url=studio_url,
        portal_url=portal_url,
        cpq_state_table=_require_output(outputs, STACK_CPQ, "StateTableName"),
        cognito_domain=domain,
        cognito_pool_id=_require_output(outputs, STACK_IDENTITY, "UserPoolId"),
        cognito_web_client_id=_require_output(
            outputs, STACK_IDENTITY, "UserPoolClientId"
        ),
    )


# ---------------------------------------------------------------------------
# Assertion helpers and bounded waits
# ---------------------------------------------------------------------------

#: Recorded assertions of the current run (cleared at the start of ``main``).
CHECKS: list[dict[str, Any]] = []


def check(name: str, ok: bool, detail: str = "", ref: str = "") -> bool:
    """Print and record ``PASS``/``FAIL  <name>  — <detail>`` (ids/states only)."""
    passed = bool(ok)
    bounded = str(detail)[:500]
    CHECKS.append({"name": name, "ok": passed, "detail": bounded, "ref": str(ref)})
    suffix = f"  — {bounded}" if bounded else ""
    print(f"{'PASS' if passed else 'FAIL'}  {name}{suffix}", flush=True)
    return passed


def expect(condition: bool, name: str, detail: str = "", ref: str = "") -> None:
    """Assert one condition via ``check`` and raise ``DemoFailed`` on failure."""
    if check(name, condition, detail, ref):
        return
    message = f"{name}  — {detail}" if detail else name
    if ref:
        message = f"{message}  ({ref})"
    raise DemoFailed(message)


def _safe_body(body: Any) -> str:
    """Redacted body summary: TMF ``code``/``reason``/``message`` or sorted key names.

    Never returns tokens, passwords, headers or other values.
    """
    if isinstance(body, (bytes, bytearray)):
        try:
            body = json.loads(bytes(body).decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            return "non-JSON body"
    elif isinstance(body, str):
        try:
            body = json.loads(body)
        except ValueError:
            return "non-JSON body"
    if isinstance(body, dict):
        parts = [
            f"{key}={body[key]}"
            for key in ("code", "reason", "message")
            if isinstance(body.get(key), (str, int, float))
            and str(body[key]).strip()
        ]
        if parts:
            return "; ".join(parts)[:300]
        return "keys=" + ",".join(sorted(str(key) for key in body))
    if isinstance(body, list):
        return f"list(len={len(body)})"
    if body is None:
        return "empty"
    return f"<{type(body).__name__}>"


def _short_value(value: Any, limit: int = 300) -> str:
    """A bounded one-line rendering of the last observed projection (ids/states)."""
    try:
        rendered = json.dumps(value, default=str, sort_keys=True)
    except (TypeError, ValueError):
        rendered = repr(value)
    if len(rendered) > limit:
        return rendered[:limit] + "... (truncated)"
    return rendered


def wait_until(
    rt: Runtime,
    fetch: Callable[[], Any],
    predicate: Callable[[Any], bool],
    timeout_s: float,
    interval_s: float = 3,
    label: str = "",
    ref: str = "",
) -> Any:
    """Poll ``fetch`` until ``predicate`` holds; a bounded wait fails with the last value."""
    name = label or "wait_until"
    timeout = max(0.0, float(timeout_s))
    interval = max(0.01, float(interval_s))
    deadline = rt.monotonic() + timeout
    # Bounded even if an injected clock does not advance on sleep.
    max_attempts = int(timeout / interval) + 2
    last: Any = None
    attempts = 0
    while True:
        attempts += 1
        last = fetch()
        if predicate(last):
            return last
        remaining = deadline - rt.monotonic()
        if remaining <= 0 or attempts >= max_attempts:
            detail = f"timed out after {timeout:g}s; last observed {_short_value(last)}"
            check(name, False, detail, ref)
            raise DemoFailed(f"{name}  — {detail}")
        rt.sleep(min(interval, remaining))


def remaining_seconds(rt: Runtime, state: Mapping[str, Any]) -> float:
    """Seconds left in the overall ``--timeout`` budget (infinity when unset)."""
    deadline = state.get("deadline")
    if deadline is None:
        return float("inf")
    return max(0.0, float(deadline) - rt.monotonic())


def ensure_budget(
    rt: Runtime,
    state: Mapping[str, Any],
    label: str = "overall --timeout",
    ref: str = "",
) -> None:
    """Raise ``DemoBlocked`` (exit 2) once the overall ``--timeout`` is spent."""
    if remaining_seconds(rt, state) > 0:
        return
    detail = f"{label} exceeded"
    check(label, False, detail, ref)
    raise DemoBlocked(detail)


# ---------------------------------------------------------------------------
# API call helpers (task 2.2)
# ---------------------------------------------------------------------------


def _parse_body(raw: Any) -> Any:
    """Decode a response body (bytes/str JSON or plain text) without raising."""
    if raw is None:
        return None
    if isinstance(raw, (bytes, bytearray)):
        text = bytes(raw).decode("utf-8", errors="replace")
    elif isinstance(raw, str):
        text = raw
    else:
        return raw
    if not text.strip():
        return None
    try:
        return json.loads(text)
    except ValueError:
        return text


def _idempotency_key(command: str) -> str:
    """A fresh ``Idempotency-Key`` for one command (never logged or printed)."""
    return f"wsk-{command}-{uuid.uuid4().hex[:12]}"


def _correlation_key() -> str:
    """A fresh ``X-Correlation-Id`` for one request (never logged or printed)."""
    return f"wsk-{uuid.uuid4().hex[:16]}"


def _api_call(
    rt: Runtime,
    method: str,
    url: str,
    *,
    token: str | None = None,
    body: Any = None,
    idempotency_key: str | None = None,
    content_type: str = "application/json",
) -> tuple[int, Any]:
    """One API call with ``X-Correlation-Id`` (Bearer and Idempotency-Key when given).

    Headers are never logged or printed. Returns ``(status, parsed body)``.
    """
    headers: dict[str, str] = {
        "Accept": "application/json",
        "X-Correlation-Id": _correlation_key(),
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if idempotency_key:
        headers["Idempotency-Key"] = idempotency_key
    data: bytes | None = None
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = content_type
    status, _headers, raw = rt.http(method.upper(), url, headers=headers, data=data)
    return int(status), _parse_body(raw)


def _require_token(state: Mapping[str, Any], key: str, label: str) -> str:
    """A token recorded by ``stage_preflight``; missing means preflight did not run."""
    token = state.get(key)
    if not isinstance(token, str) or not token:
        raise DemoBlocked(f"missing {label}; run stage_preflight first")
    return token


def _access_token(auth_result: Any, username: str) -> str:
    token = auth_result.get("AccessToken") if isinstance(auth_result, Mapping) else None
    if not isinstance(token, str) or not token:
        raise DemoBlocked(f"Cognito sign-in for '{username}' returned no AccessToken")
    return token


# ---------------------------------------------------------------------------
# Stage: preflight (task 2.2)
# ---------------------------------------------------------------------------


def stage_preflight(
    rt: Runtime, cfg: Config, args: argparse.Namespace
) -> dict[str, Any]:
    """Read the identity passwords in memory only, sign in, set run suffix and timer.

    Returns the preflight state keys (``run_id``, ``admin_token``, ``pm_token``,
    ``deadline``); tokens stay in memory and are never printed.
    """
    admin_password = rt.aws.get_secret_value(ADMIN_PASSWORD_SECRET)
    if not admin_password:
        raise DemoBlocked(
            f"identity secret '{ADMIN_PASSWORD_SECRET}' is missing; "
            "seed the identity stack secrets first"
        )
    pm_password = rt.aws.get_secret_value(PM_PASSWORD_SECRET)
    if not pm_password:
        raise DemoBlocked(
            f"identity secret '{PM_PASSWORD_SECRET}' is missing; "
            "seed the identity stack secrets first"
        )
    admin_token = _access_token(
        rt.aws.sign_in(ADMIN_USERNAME, admin_password, cfg.cognito_web_client_id),
        ADMIN_USERNAME,
    )
    pm_token = _access_token(
        rt.aws.sign_in(PM_USERNAME, pm_password, cfg.cognito_web_client_id),
        PM_USERNAME,
    )
    raw_run_id = getattr(args, "run_id", None)
    run_id = str(raw_run_id).strip() if raw_run_id is not None else ""
    if not run_id:
        run_id = uuid.uuid4().hex[:8]
    if not re.fullmatch(r"[A-Za-z0-9]+", run_id):
        raise DemoBlocked(
            "configuration error: --run-id must be alphanumeric (A-Z, a-z, 0-9)"
        )
    args.run_id = run_id
    timeout = float(getattr(args, "timeout", 480.0))
    deadline = rt.monotonic() + timeout
    check(
        "preflight sign-in",
        True,
        f"galaxy-admin and galaxy-pm signed in; run id {run_id}",
        "design D13",
    )
    return {
        "run_id": run_id,
        "admin_token": admin_token,
        "pm_token": pm_token,
        "deadline": deadline,
    }


# ---------------------------------------------------------------------------
# Registry entry and mapping bodies (cosmos / oso; task 2.2)
# ---------------------------------------------------------------------------

_SYSTEM_SPECS: dict[str, dict[str, str]] = {
    "cosmos": {
        "display_name": "Cosmos Simulator",
        "description": (
            "Galaxy Cosmos fulfillment simulator — in-house OTT-security/third-party "
            "stand-in (walking-skeleton-demo)."
        ),
        "work_type": "ott-security-activation",
        "work_path": "/v1/workOrders",
        "status_path": "/v1/workOrders/{id}",
        "cancel_path": "/v1/workOrderCancellations",
        "external_ref_path": "$.workOrderId",
        "work_ref_field": "workOrderId",
        "cancel_ref_field": "workOrderId",
    },
    "oso": {
        "display_name": "Oso Simulator",
        "description": (
            "Galaxy OSO fulfillment simulator — connectivity stand-in "
            "(walking-skeleton-demo)."
        ),
        "work_type": "dia-activation",
        "work_path": "/v1/provisioningJobs",
        "status_path": "/v1/provisioningJobs/{id}",
        "cancel_path": "/v1/provisioningJobCancellations",
        "external_ref_path": "$.provisioningJobId",
        "work_ref_field": "provisioningJobId",
        "cancel_ref_field": "provisioningJobId",
    },
}

_ACTIVATE_STATUS_EXPRESSION = (
    "( $s := $string(status); $s = 'completed' ? 'completed' : "
    "$s = 'failed' ? 'failed' : 'pending' )"
)


def _simulator_control_url(cfg: Config, sys_id: str) -> str:
    if sys_id == "cosmos":
        return cfg.cosmos_sim_url
    if sys_id == "oso":
        return cfg.oso_sim_url
    raise DemoBlocked(f"unknown simulator system '{sys_id}'")


def _simulator_base_url(cfg: Config, sys_id: str) -> str:
    """The simulator stack's ``ApiEndpoint`` (the control URL without ``/_sim/<sys>``)."""
    control = _simulator_control_url(cfg, sys_id)
    suffix = f"/_sim/{sys_id}"
    if not control.endswith(suffix):
        raise DemoBlocked(
            f"simulator control URL for '{sys_id}' must end in '{suffix}'"
        )
    base = control[: -len(suffix)].rstrip("/")
    if not base:
        raise DemoBlocked(f"simulator base URL for '{sys_id}' is empty")
    return base


def _registry_secret_name(sys_id: str, leaf: str) -> str:
    return f"{REGISTRY_SECRET_PREFIX}/{sys_id}/{leaf}"


def _simulator_api_key_secret(sys_id: str) -> str:
    return f"galaxy/dev/{sys_id}-simulator/api-key"


def _dry_run_secret_arn(sys_id: str, leaf: str) -> str:
    """Schema-valid placeholder ARN for ``--dry-run`` (zero AWS calls, never a value)."""
    return (
        f"arn:aws:secretsmanager:{REGION}:000000000000:secret:"
        f"{REGISTRY_SECRET_PREFIX}/{sys_id}/{leaf}"
    )


def _registry_entry_body(
    cfg: Config,
    sys_id: str,
    api_key_arn: str,
    callback_arn: str,
) -> dict[str, Any]:
    """The ``IntegrationSystemCreate`` body for ``cosmos`` or ``oso``."""
    spec = _SYSTEM_SPECS[sys_id]
    return {
        "id": sys_id,
        "name": spec["display_name"],
        "description": spec["description"],
        "kind": "fulfillment",
        "mode": "simulator",
        "baseUrl": _simulator_base_url(cfg, sys_id),
        "auth": {
            "type": "api-key",
            "headerName": "X-Api-Key",
            "secretArn": api_key_arn,
        },
        "callback": {
            "mode": "webhook",
            "verification": "hmac-sha256",
            "secretArn": callback_arn,
        },
        "timeouts": {"connectMs": 3000, "readMs": 15000},
        "retry": {
            "maxAttempts": 1,
            "initialInterval": "PT0S",
            "backoffCoefficient": 1.0,
            "maxInterval": "PT0S",
        },
        "rateLimit": {"requestsPerSecond": 10, "burst": 20},
        "operations": [
            {
                "name": "activateWork",
                "transport": "rest",
                "method": "POST",
                "path": spec["work_path"],
                "completion": "callback",
                "requestMapping": f"{sys_id}-activate-req",
                "responseMapping": f"{sys_id}-activate-resp",
                "externalRefPath": spec["external_ref_path"],
                "status": {
                    "path": spec["status_path"],
                    "responseMapping": f"{sys_id}-activate-status",
                },
            },
            {
                "name": "getWorkStatus",
                "transport": "rest",
                "method": "GET",
                "path": spec["status_path"],
                # ADR-0018: the hub refuses a path placeholder without an entry here.
                "pathParams": {"id": spec["work_ref_field"]},
                "completion": "sync",
                "responseMapping": f"{sys_id}-getwork-resp",
            },
            {
                "name": "cancelWork",
                "transport": "rest",
                "method": "POST",
                "path": spec["cancel_path"],
                "completion": "sync",
                "requestMapping": f"{sys_id}-cancel-req",
            },
            {
                "name": "listWork",
                "transport": "rest",
                "method": "GET",
                "path": spec["work_path"],
                "completion": "sync",
                "requestMapping": f"{sys_id}-listwork-req",
                "queryParams": {"siteRef": "siteId"},
            },
        ],
        "health": {"path": spec["work_path"], "intervalMinutes": 5},
    }


def _mapping_bodies(sys_id: str) -> list[dict[str, Any]]:
    """The six ``MappingCreate`` bodies for one system (all created ``active``)."""
    spec = _SYSTEM_SPECS[sys_id]
    work_ref = spec["work_ref_field"]
    cancel_ref = spec["cancel_ref_field"]
    activate_req = (
        '{ "workType": "' + spec["work_type"] + '", '
        '"orderItemRef": serviceOrderItemId, "siteRef": siteId }'
    )
    item_response = (
        '{ "state": status, "workRef": ' + work_ref + ', "errorCode": error.code }'
    )
    cancel_req = (
        '{ "' + cancel_ref + '": serviceOrderItemId, '
        '"reason": "pre-PONR compensation — walking-skeleton demo" }'
    )
    entries = (
        ("activate-req", "request", activate_req, "activateWork request"),
        ("activate-resp", "response", item_response, "activateWork response"),
        (
            "activate-status",
            "response",
            _ACTIVATE_STATUS_EXPRESSION,
            "activateWork poll status",
        ),
        ("getwork-resp", "response", item_response, "getWorkStatus response"),
        ("cancel-req", "request", cancel_req, "cancelWork request"),
        (
            "listwork-req",
            "request",
            "null",
            "listWork request (no body; siteRef query)",
        ),
    )
    return [
        {
            "id": f"{sys_id}-{suffix}",
            "systemId": sys_id,
            "direction": direction,
            "description": f"Walking-skeleton demo {sys_id} mapping: {purpose}.",
            "status": "active",
            "expression": expression,
        }
        for suffix, direction, expression, purpose in entries
    ]


# ---------------------------------------------------------------------------
# Stage: idempotent registration (secrets, entries, mappings, simulators; task 2.2)
# ---------------------------------------------------------------------------

_ENTRY_COMPARE_FIELDS = (
    "baseUrl",
    "auth",
    "callback",
    "timeouts",
    "retry",
    "rateLimit",
    "operations",
    "health",
)


def _matches(live: Any, desired: Any) -> bool:
    """True when the live value carries every desired key/value (subset for objects)."""
    if isinstance(desired, Mapping):
        if not isinstance(live, Mapping):
            return False
        return all(_matches(live.get(key), value) for key, value in desired.items())
    if isinstance(desired, list):
        if not isinstance(live, list) or len(live) != len(desired):
            return False
        return all(
            _matches(live_item, wanted)
            for live_item, wanted in zip(live, desired)
        )
    return live == desired


def _entry_drift(
    live: Mapping[str, Any], desired: Mapping[str, Any]
) -> dict[str, Any]:
    """Only changed entry fields, ready for a merge-patch (arrays replaced wholesale)."""
    return {
        field_name: desired[field_name]
        for field_name in _ENTRY_COMPARE_FIELDS
        if not _matches(live.get(field_name), desired.get(field_name))
    }


def _describe_secret_arn(rt: Runtime, name: str) -> str | None:
    """ARN of an existing secret, or None; ``describe_secret`` only, never its value."""
    secret = rt.aws.describe_secret(name)
    if secret is None:
        return None
    arn: Any = None
    if isinstance(secret, Mapping):
        arn = secret.get("Arn") or secret.get("ARN")
    if not isinstance(arn, str) or not arn:
        raise DemoBlocked(f"describe_secret for '{name}' returned no ARN")
    return arn


def _ensure_api_key_arn(rt: Runtime, sys_id: str) -> str:
    """Registry API-key ARN; mirrors the simulator's value when absent (never printed)."""
    registry_name = _registry_secret_name(sys_id, "api-key")
    arn = _describe_secret_arn(rt, registry_name)
    if arn:
        check("registry api-key secret", True, f"{sys_id}: present", "design D1")
        return arn
    simulator_secret = _simulator_api_key_secret(sys_id)
    value = rt.aws.get_secret_value(simulator_secret)
    if not value:
        raise DemoBlocked(
            f"simulator API-key secret '{simulator_secret}' is missing; "
            "deploy the simulator stack first"
        )
    created = rt.aws.create_secret(registry_name, value)
    created_arn = (
        (created.get("Arn") or created.get("ARN"))
        if isinstance(created, Mapping)
        else None
    )
    if not isinstance(created_arn, str) or not created_arn:
        raise DemoBlocked(f"create_secret for '{registry_name}' returned no ARN")
    check(
        "registry api-key secret",
        True,
        f"{sys_id}: mirrored {simulator_secret} -> {registry_name}",
        "design D1",
    )
    return created_arn


def _ensure_callback_hmac_arn(rt: Runtime, sys_id: str) -> str:
    """Adopted callback-hmac secret ARN; described only, never read with get_secret_value."""
    name = _registry_secret_name(sys_id, "callback-hmac")
    arn = _describe_secret_arn(rt, name)
    if not arn:
        raise DemoBlocked(
            f"callback-hmac secret '{name}' is missing; deploy the simulator stack "
            "first (the hub adopts it)"
        )
    check(
        "registry callback-hmac secret",
        True,
        f"{sys_id}: adopted (described only)",
        "ADV-3 m-5309",
    )
    return arn


def _ensure_registry_entry(
    rt: Runtime,
    cfg: Config,
    admin: str,
    sys_id: str,
    entry: dict[str, Any],
) -> None:
    """Ensure the ``integrationSystem/<sys>`` entry (create, skip when equal, merge-patch drift)."""
    base = f"{cfg.integration_hub_management_url}/integrationSystem"
    url = f"{base}/{sys_id}"
    status, live = _api_call(rt, "GET", url, token=admin)
    if status == 404:
        create_status, created = _api_call(
            rt,
            "POST",
            base,
            token=admin,
            body=entry,
            idempotency_key=_idempotency_key(f"registry-{sys_id}"),
        )
        if create_status == 201:
            created_id = created.get("id") if isinstance(created, Mapping) else None
            expect(
                created_id == sys_id,
                f"registry entry {sys_id} created",
                f"HTTP 201 id={created_id}",
                "design D1",
            )
            return
        if create_status != 409:
            expect(
                False,
                f"registry entry {sys_id} created",
                f"HTTP {create_status} — {_safe_body(created)}",
                "design D1",
            )
        # 409 StateConflict race: another writer created it; re-read and compare.
        status, live = _api_call(rt, "GET", url, token=admin)
        if status != 200:
            expect(
                False,
                f"registry entry {sys_id} readable",
                f"HTTP {status} — {_safe_body(live)}",
                "design D1",
            )
    elif status != 200:
        expect(
            False,
            f"registry entry {sys_id} readable",
            f"HTTP {status} — {_safe_body(live)}",
            "design D1",
        )
    if not isinstance(live, Mapping):
        expect(
            False,
            f"registry entry {sys_id} readable",
            f"unexpected body {_safe_body(live)}",
            "design D1",
        )
    drift = _entry_drift(live, entry)
    if not drift:
        check(
            "registry entry",
            True,
            f"{sys_id}: present and matches (version {live.get('version')})",
            "design D1",
        )
        return
    patch_status, patched = _api_call(
        rt,
        "PATCH",
        url,
        token=admin,
        body=drift,
        content_type="application/merge-patch+json",
        idempotency_key=_idempotency_key(f"registry-{sys_id}-patch"),
    )
    changed = ",".join(sorted(drift))
    expect(
        patch_status == 200,
        f"registry entry {sys_id} updated",
        f"HTTP {patch_status} — {_safe_body(patched)}; changed={changed}",
        "design D1",
    )


def _mapping_rows(payload: Any) -> list[Mapping[str, Any]]:
    rows: Any = None
    if isinstance(payload, list):
        rows = payload
    elif isinstance(payload, Mapping):
        rows = payload.get("mapping")
    if not isinstance(rows, list):
        return []
    return [row for row in rows if isinstance(row, Mapping)]


def _select_mapping_row(
    rows: Sequence[Mapping[str, Any]], mapping_id: str
) -> Mapping[str, Any] | None:
    candidates = [row for row in rows if row.get("id") == mapping_id]
    if not candidates:
        return None
    active = [row for row in candidates if row.get("status") == "active"]
    if active:
        return active[-1]
    return max(
        candidates,
        key=lambda row: row.get("version")
        if isinstance(row.get("version"), int)
        else 0,
    )


def _ensure_mappings(
    rt: Runtime,
    cfg: Config,
    admin: str,
    sys_id: str,
    mappings: Sequence[dict[str, Any]],
) -> None:
    """Ensure the six mappings for one system: create, skip matching, version+activate drift."""
    mgmt = cfg.integration_hub_management_url
    query = urllib.parse.urlencode({"systemId": sys_id, "limit": 100})
    status, listing = _api_call(rt, "GET", f"{mgmt}/mapping?{query}", token=admin)
    expect(
        status == 200,
        f"{sys_id} mappings listed",
        f"HTTP {status} — {_safe_body(listing)}",
        "design D1",
    )
    rows = _mapping_rows(listing)
    for desired in mappings:
        mapping_id = str(desired["id"])
        current = _select_mapping_row(rows, mapping_id)
        if current is None:
            create_status, created = _api_call(
                rt,
                "POST",
                f"{mgmt}/mapping",
                token=admin,
                body=desired,
                idempotency_key=_idempotency_key(f"mapping-{mapping_id}"),
            )
            if create_status == 201:
                created_status = (
                    created.get("status") if isinstance(created, Mapping) else None
                )
                expect(
                    isinstance(created, Mapping)
                    and created.get("id") == mapping_id,
                    f"mapping {mapping_id} created",
                    f"HTTP 201 status={created_status}",
                    "design D1",
                )
                continue
            if create_status != 409:
                expect(
                    False,
                    f"mapping {mapping_id} created",
                    f"HTTP {create_status} — {_safe_body(created)}",
                    "design D1",
                )
            # 409 StateConflict race: read the existing mapping and compare it.
            read_status, read_body = _api_call(
                rt, "GET", f"{mgmt}/mapping/{mapping_id}", token=admin
            )
            expect(
                read_status == 200 and isinstance(read_body, Mapping),
                f"mapping {mapping_id} readable",
                f"HTTP {read_status} — {_safe_body(read_body)}",
                "design D1",
            )
            current = read_body
        if (
            current.get("status") == "active"
            and current.get("expression") == desired["expression"]
        ):
            check(
                "mapping",
                True,
                f"{mapping_id}: active and matches (version {current.get('version')})",
                "design D1",
            )
            continue
        if current.get("status") == "active":
            version_status, version_body = _api_call(
                rt,
                "POST",
                f"{mgmt}/mapping/{mapping_id}/versions",
                token=admin,
                body={
                    "expression": desired["expression"],
                    "description": desired["description"],
                },
                idempotency_key=_idempotency_key(f"mapping-{mapping_id}-version"),
            )
            expect(
                version_status == 201,
                f"mapping {mapping_id} version created",
                f"HTTP {version_status} — {_safe_body(version_body)}",
                "design D1",
            )
        activate_status, activated = _api_call(
            rt,
            "POST",
            f"{mgmt}/mapping/{mapping_id}/activate",
            token=admin,
            body={},
            idempotency_key=_idempotency_key(f"mapping-{mapping_id}-activate"),
        )
        activated_version = (
            activated.get("version") if isinstance(activated, Mapping) else None
        )
        expect(
            activate_status == 200,
            f"mapping {mapping_id} activated",
            f"HTTP {activate_status} version={activated_version}",
            "design D1",
        )


def _ensure_callback_url(rt: Runtime, cfg: Config, admin: str, sys_id: str) -> None:
    """Wire the simulator's ``callbackUrl`` to ``<IntegrationHub.ApiUrl>/callbacks/<sys>``."""
    control = _simulator_control_url(cfg, sys_id)
    desired = f"{cfg.integration_hub_url}/callbacks/{sys_id}"
    config_url = f"{control}/config"
    status, config = _api_call(rt, "GET", config_url, token=admin)
    expect(
        status == 200 and isinstance(config, Mapping),
        f"{sys_id} simulator config readable",
        f"HTTP {status} — {_safe_body(config)}",
        "design D1",
    )
    if config.get("callbackUrl") == desired:
        check(f"{sys_id} callbackUrl", True, f"already set to {desired}", "design D1")
        return
    put_status, updated = _api_call(
        rt, "PUT", config_url, token=admin, body={"callbackUrl": desired}
    )
    expect(
        put_status == 200,
        f"{sys_id} callbackUrl set",
        f"HTTP {put_status} — {_safe_body(updated)}",
        "design D1",
    )
    read_status, readback = _api_call(rt, "GET", config_url, token=admin)
    observed = readback.get("callbackUrl") if isinstance(readback, Mapping) else None
    expect(
        read_status == 200 and observed == desired,
        f"{sys_id} callbackUrl read-back",
        f"HTTP {read_status} callbackUrl matches={observed == desired}",
        "design D1",
    )


def _reset_simulator(rt: Runtime, admin: str, label: str, control_url: str) -> None:
    status, body = _api_call(rt, "POST", f"{control_url}/reset", token=admin)
    expect(
        status == 200,
        f"{label} simulator reset",
        f"HTTP {status} — {_safe_body(body)}",
        "design D1",
    )


def _ensure_cpq_target_and_scenario(rt: Runtime, cfg: Config, admin: str) -> None:
    """Point CPQ at ``<ProductOrdering.ApiEndpoint>`` and select scenario ``happy``."""
    base = cfg.cpq_sim_url
    status, config = _api_call(rt, "GET", f"{base}/config", token=admin)
    expect(
        status == 200 and isinstance(config, Mapping),
        "cpq simulator config readable",
        f"HTTP {status} — {_safe_body(config)}",
        "design D1",
    )
    target = cfg.product_ordering_api_url
    if config.get("targetUrl") != target:
        put_status, updated = _api_call(
            rt, "PUT", f"{base}/config", token=admin, body={"targetUrl": target}
        )
        expect(
            put_status == 200,
            "cpq simulator targetUrl set",
            f"HTTP {put_status} — {_safe_body(updated)}",
            "design D1",
        )
    else:
        check(
            "cpq simulator targetUrl",
            True,
            "already points at product-ordering",
            "design D1",
        )
    scenario_status, scenario_body = _api_call(
        rt, "PUT", f"{base}/scenario", token=admin, body={"scenario": "happy"}
    )
    expect(
        scenario_status == 200,
        "cpq simulator scenario happy",
        f"HTTP {scenario_status} — {_safe_body(scenario_body)}",
        "design D1",
    )


def ensure_registry(rt: Runtime, cfg: Config, state: dict[str, Any]) -> None:
    """Idempotently ensure secrets, ``cosmos``/``oso`` entries and 12 mappings, simulator
    callback URLs, the pre-run reset and the CPQ target/scenario (design D1)."""
    admin = _require_token(state, "admin_token", "admin token")
    resolved: dict[str, dict[str, str]] = {}
    for sys_id in SYSTEM_IDS:
        api_key_arn = _ensure_api_key_arn(rt, sys_id)
        callback_arn = _ensure_callback_hmac_arn(rt, sys_id)
        resolved[sys_id] = {
            "api_key_arn": api_key_arn,
            "callback_hmac_arn": callback_arn,
        }
        entry = _registry_entry_body(cfg, sys_id, api_key_arn, callback_arn)
        _ensure_registry_entry(rt, cfg, admin, sys_id, entry)
        _ensure_mappings(rt, cfg, admin, sys_id, _mapping_bodies(sys_id))
        _ensure_callback_url(rt, cfg, admin, sys_id)
    for sys_id in SYSTEM_IDS:
        _reset_simulator(rt, admin, sys_id, _simulator_control_url(cfg, sys_id))
    _reset_simulator(rt, admin, "cpq", cfg.cpq_sim_url)
    _ensure_cpq_target_and_scenario(rt, cfg, admin)
    state["registry_secret_arns"] = resolved
    check(
        "registration complete",
        True,
        "cosmos and oso entries with 4 operations and 6 mappings each; callback URLs set",
        "design D1",
    )


# ---------------------------------------------------------------------------
# Stage: hub listener and CPQ template alignment (task 2.2)
# ---------------------------------------------------------------------------


def _hub_rows(payload: Any) -> list[Mapping[str, Any]]:
    rows: Any = None
    if isinstance(payload, list):
        rows = payload
    elif isinstance(payload, Mapping):
        rows = payload.get("hub")
    if not isinstance(rows, list):
        return []
    return [row for row in rows if isinstance(row, Mapping)]


def ensure_hub_listener(rt: Runtime, cfg: Config, admin: str) -> dict[str, Any]:
    """Ensure the active ``sqs:walking-skeleton-demo`` listener (design D8).

    ``POST /hub`` with an ``Idempotency-Key``; ``409 AlreadyRegistered`` reuses the
    active registration whose ``consumerId`` and ``query`` match. Returns the Hub.
    """
    status, created = _api_call(
        rt,
        "POST",
        f"{cfg.event_hub_url}/hub",
        token=admin,
        body={
            "callback": HUB_LISTENER_CALLBACK,
            "query": HUB_LISTENER_QUERY,
        },
        idempotency_key=_idempotency_key("hub-listener"),
    )
    if status == 201:
        listener_id = created.get("id") if isinstance(created, Mapping) else None
        expect(
            isinstance(listener_id, str) and bool(listener_id),
            "hub listener registered",
            f"HTTP 201 id={listener_id}",
            "design D8",
        )
        return dict(created)
    if status != 409:
        expect(
            False,
            "hub listener registered",
            f"HTTP {status} — {_safe_body(created)}",
            "design D8",
        )
    list_status, listing = _api_call(
        rt,
        "GET",
        f"{cfg.event_hub_url}/hub?state=active&limit=100",
        token=admin,
    )
    expect(
        list_status == 200,
        "hub listeners listed",
        f"HTTP {list_status} — {_safe_body(listing)}",
        "design D8",
    )
    rows = _hub_rows(listing)
    match = next(
        (
            row
            for row in rows
            if row.get("consumerId") == HUB_LISTENER_CONSUMER_ID
            and row.get("query") == HUB_LISTENER_QUERY
            and row.get("state", "active") == "active"
        ),
        None,
    )
    if match is None:
        expect(
            False,
            "hub listener reused",
            f"409 {_safe_body(created)}; active={len(rows)} "
            f"consumerId={HUB_LISTENER_CONSUMER_ID} matching=0",
            "design D8",
        )
    listener_id = match.get("id") if isinstance(match, Mapping) else None
    expect(
        isinstance(listener_id, str) and bool(listener_id),
        "hub listener reused",
        f"id={listener_id} consumerId={HUB_LISTENER_CONSUMER_ID} "
        f"query={HUB_LISTENER_QUERY}",
        "design D8",
    )
    return dict(match)


def _cpq_template_origin(template: Any) -> dict[str, str]:
    """The two origin values read from the template's TMF622 ``productOrder``."""
    try:
        order = template["productOrder"]
        spec_id = order["productOrderItem"][0]["product"]["productSpecification"]["id"]
        customer_id = order["relatedParty"][0]["partyOrPartyRole"]["id"]
    except (KeyError, IndexError, TypeError) as exc:
        raise DemoFailed(
            f"cpq template {CPQ_TEMPLATE_ID} has an unexpected shape "
            f"({type(exc).__name__})"
        ) from exc
    if not isinstance(spec_id, str) or not spec_id:
        raise DemoFailed(
            f"cpq template {CPQ_TEMPLATE_ID} has no origin productSpecification.id"
        )
    if not isinstance(customer_id, str) or not customer_id:
        raise DemoFailed(
            f"cpq template {CPQ_TEMPLATE_ID} has no origin relatedParty id"
        )
    return {"spec_id": spec_id, "customer_id": customer_id}


def _update_cpq_template_row(
    rt: Runtime,
    cfg: Config,
    specification_id: str,
    customer_id: str,
) -> None:
    """The one direct data write: set exactly two paths on the CPQ template row (D2)."""
    rt.aws.update_item(
        cfg.cpq_state_table,
        {"pk": {"S": CPQ_TEMPLATE_PK}, "sk": {"S": CPQ_TEMPLATE_SK}},
        CPQ_TEMPLATE_UPDATE_EXPRESSION,
        {":vid": {"S": specification_id}, ":cid": {"S": customer_id}},
    )


def align_cpq_template(
    rt: Runtime,
    cfg: Config,
    state: dict[str, Any],
    spec_id: str,
) -> dict[str, str]:
    """Re-point the CPQ template row at ``spec_id``/``customer-a``; returns the origin for restore."""
    admin = _require_token(state, "admin_token", "admin token")
    url = f"{cfg.cpq_sim_url}/templates/{CPQ_TEMPLATE_ID}"
    status, template = _api_call(rt, "GET", url, token=admin)
    expect(
        status == 200,
        "cpq template read",
        f"{CPQ_TEMPLATE_ID}: HTTP {status} — {_safe_body(template)}",
        "design D2",
    )
    origin = _cpq_template_origin(template)
    state["cpq_template_origin"] = origin
    _update_cpq_template_row(rt, cfg, spec_id, CPQ_TEMPLATE_CUSTOMER_ID)
    check(
        "cpq template aligned",
        True,
        f"specification={spec_id} customer={CPQ_TEMPLATE_CUSTOMER_ID}",
        "design D2",
    )
    return origin


# ---------------------------------------------------------------------------
# Act 1: catalog artifacts (product spec, CFS, pattern, rule; task 2.3)
# ---------------------------------------------------------------------------


def _require_state_value(state: Mapping[str, Any], key: str, label: str) -> str:
    """A value an earlier stage recorded in ``state``; missing means it did not run."""
    value = state.get(key)
    if not isinstance(value, str) or not value:
        raise DemoBlocked(f"missing {label} in state; run the earlier stage first")
    return value


def _catalog_names(run_id: str) -> dict[str, str]:
    """Run-suffixed names for the Act 1 catalog artifacts (D13: fresh per run)."""
    return {
        "product_spec": f"{PRODUCT_SPEC_BASE_NAME} {run_id}",
        "product_family": f"{PRODUCT_FAMILY_PREFIX}-{run_id}",
        "draft_spec": f"{PRODUCT_SPEC_DRAFT_NAME} {run_id}",
        "draft_family": f"{PRODUCT_DRAFT_FAMILY_PREFIX}-{run_id}",
        "cfs_spec": f"{CFS_SPEC_BASE_NAME} {run_id}",
        "pattern": f"{PATTERN_BASE_NAME} {run_id}",
    }


def _archetype_declaration() -> dict[str, Any]:
    """The ``add-archetype-registry`` declaration: ``pure-service`` and its modifiers."""
    return {
        "archetype": ARCHETYPE_CODE,
        "modifiers": [
            {"modifier": "billingModel", "value": "flatRecurring"},
            {"modifier": "quantitySeat", "minimum": 1, "maximum": 50},
            {"modifier": "highAvailability", "value": "no"},
        ],
    }


def _characteristic_definitions() -> list[dict[str, Any]]:
    """The three shared product/CFS characteristic definitions (design D9)."""
    return [
        {
            "name": "bandwidthMbps",
            "valueType": "integer",
            "required": True,
            "constraints": {"minValue": 10, "maxValue": 1000},
        },
        {"name": "vendor", "valueType": "string", "required": False},
        {"name": "country", "valueType": "string", "required": False},
    ]


def _product_specification_body(run_id: str, *, draft: bool = False) -> dict[str, Any]:
    """``ProductSpecificationCreate`` body for the active family or the draft refusal spec."""
    names = _catalog_names(run_id)
    if draft:
        name = names["draft_spec"]
        family_name = names["draft_family"]
        description = (
            f"Walking-skeleton demo draft product specification (run {run_id}); "
            "left in draft for the refusal leg."
        )
    else:
        name = names["product_spec"]
        family_name = names["product_family"]
        description = f"Walking-skeleton demo product specification (run {run_id})."
    return {
        **_archetype_declaration(),
        "name": name,
        "description": description,
        "familyName": family_name,
        "characteristics": _characteristic_definitions(),
    }


def _cfs_specification_body(run_id: str) -> dict[str, Any]:
    """``ServiceSpecificationCreate`` body for the run-suffixed CFS."""
    return {
        "name": _catalog_names(run_id)["cfs_spec"],
        "description": f"Walking-skeleton demo CFS specification (run {run_id}).",
        "serviceRole": CFS_SERVICE_ROLE,
        "characteristics": _characteristic_definitions(),
    }


def _pattern_steps() -> list[dict[str, Any]]:
    """The four ``callSystem``-only pattern steps (design D9, C-2: no other step kind)."""
    return [
        {
            "id": "pilot-check",
            "kind": "callSystem",
            "system": "cosmos",
            "operation": "listWork",
            "completionMode": "sync",
            "dependsOn": [],
            "retryPolicy": dict(SYNC_STEP_RETRY_POLICY),
            "timeout": PATTERN_TIMEOUT,
            "ponr": False,
        },
        {
            "id": "cosmos-activate",
            "kind": "callSystem",
            "system": "cosmos",
            "operation": "activateWork",
            "completionMode": "callback",
            "pollInterval": PATTERN_POLL_INTERVAL,
            "dependsOn": ["pilot-check"],
            "retryPolicy": dict(ACTIVATE_STEP_RETRY_POLICY),
            "timeout": PATTERN_TIMEOUT,
            "jeopardyAfter": PATTERN_JEOPARDY_AFTER,
            "ponr": False,
        },
        {
            "id": "oso-activate",
            "kind": "callSystem",
            "system": "oso",
            "operation": "activateWork",
            "completionMode": "callback",
            "pollInterval": PATTERN_POLL_INTERVAL,
            "dependsOn": ["pilot-check"],
            "retryPolicy": dict(ACTIVATE_STEP_RETRY_POLICY),
            "timeout": PATTERN_TIMEOUT,
            "jeopardyAfter": PATTERN_JEOPARDY_AFTER,
            "ponr": False,
        },
        {
            "id": "service-live",
            "name": "Service live",
            "kind": "callSystem",
            "system": "cosmos",
            "operation": "listWork",
            "completionMode": "sync",
            "dependsOn": ["oso-activate"],
            "retryPolicy": dict(SYNC_STEP_RETRY_POLICY),
            "timeout": PATTERN_TIMEOUT,
            "ponr": True,
        },
    ]


def _fulfillment_pattern_body(run_id: str, cfs_id: str) -> dict[str, Any]:
    """``FulfillmentPatternCreate`` body attached to the run-suffixed CFS."""
    return {
        "name": _catalog_names(run_id)["pattern"],
        "description": (
            f"Walking-skeleton demo callSystem-only fulfillment pattern (run {run_id})."
        ),
        "serviceSpecification": {"id": cfs_id},
        "dslVersion": "1.0",
        "steps": _pattern_steps(),
    }


def _pattern_dry_run_body(spec_id: str) -> dict[str, Any]:
    """``DryRunRequest`` sample: one order item, bandwidthMbps 1000, three sites."""
    return {
        "sampleOrderItem": {
            "productSpecificationVersionId": spec_id,
            "characteristics": {"bandwidthMbps": 1000},
            "sites": [{"id": "site-a"}, {"id": "site-b"}, {"id": "site-c"}],
        }
    }


def _decomposition_rule_body(spec_id: str, cfs_id: str) -> dict[str, Any]:
    """``DecompositionRuleCreate`` body: between 100 and 1000, ``perSite`` CFS target."""
    return {
        "productSpecificationVersionId": spec_id,
        "condition": [
            {
                "characteristic": RULE_CONDITION_CHARACTERISTIC,
                "op": "between",
                "value": {"min": RULE_CONDITION_MIN, "max": RULE_CONDITION_MAX},
            }
        ],
        "targets": [
            {
                "serviceSpecificationId": cfs_id,
                "serviceRole": CFS_SERVICE_ROLE,
                "multiplicity": RULE_MULTIPLICITY,
                "characteristicMappings": [
                    {"from": "bandwidthMbps", "to": "bandwidthMbps"},
                    {"from": "vendor", "to": "vendor"},
                    {"from": "country", "to": "country"},
                ],
            }
        ],
    }


def _patch_lifecycle(
    rt: Runtime,
    url: str,
    admin: str,
    target: str,
    name: str,
    ref: str,
) -> Any:
    """Merge-patch one ``lifecycleStatus`` transition and assert the observed state."""
    key_slug = name.lower().replace(" ", "-")
    status, body = _api_call(
        rt,
        "PATCH",
        url,
        token=admin,
        body={"lifecycleStatus": target},
        content_type="application/merge-patch+json",
        idempotency_key=_idempotency_key(f"lifecycle-{key_slug}-{target}"),
    )
    observed = body.get("lifecycleStatus") if isinstance(body, Mapping) else None
    expect(
        status == 200 and observed == target,
        f"{name} {target}",
        f"HTTP {status} lifecycleStatus={observed}",
        ref,
    )
    return body


def _expect_created(
    status: int,
    created: Any,
    name: str,
    label: str,
    ref: str,
) -> tuple[str, Mapping[str, Any]]:
    """Assert a ``201`` create response with an ``id`` in the ``draft`` state."""
    body = created if isinstance(created, Mapping) else {}
    entity_id = body.get("id")
    lifecycle = body.get("lifecycleStatus")
    ok = (
        status == 201
        and isinstance(entity_id, str)
        and bool(entity_id)
        and lifecycle == "draft"
    )
    detail = (
        f"HTTP {status} id={entity_id} lifecycleStatus={lifecycle} name={label}"
        if ok
        else f"HTTP {status} — {_safe_body(created)}"
    )
    expect(ok, name, detail, ref)
    return str(entity_id), body


def _assert_plan_preview(preview: Any) -> None:
    """Assert the dry-run ``PlanPreview``: 4 items, no site, edges, PONR only on service-live."""
    preview_detail = (
        "keys=" + ",".join(sorted(str(key) for key in preview))
        if isinstance(preview, Mapping)
        else f"unexpected body {_safe_body(preview)}"
    )
    expect(
        isinstance(preview, Mapping),
        "fulfillment pattern dry run",
        preview_detail,
        "design D9",
    )
    raw_items = preview.get("items")
    rows = [item for item in raw_items if isinstance(item, Mapping)] if isinstance(raw_items, list) else []
    expect(
        preview.get("itemCount") == 4 and len(rows) == 4,
        "fulfillment pattern dry run item count",
        f"itemCount={preview.get('itemCount')} items={len(rows)}",
        "design D9",
    )
    step_ids = [str(item.get("stepId")) for item in rows]
    expect(
        step_ids == list(PATTERN_STEP_IDS),
        "fulfillment pattern dry run order",
        f"steps={step_ids}",
        "design D9",
    )
    site_ids = [item.get("siteId") for item in rows]
    expect(
        all(site_id is None for site_id in site_ids),
        "fulfillment pattern dry run siteId null",
        f"siteIds={_short_value(site_ids)}",
        "design D9",
    )
    expected_edges = {
        "pilot-check": [],
        "cosmos-activate": ["pilot-check"],
        "oso-activate": ["pilot-check"],
        "service-live": ["oso-activate"],
    }
    observed_edges = {
        str(item.get("stepId")): [str(dep) for dep in (item.get("dependsOn") or [])]
        for item in rows
    }
    expect(
        observed_edges == expected_edges,
        "fulfillment pattern dry run dependsOn",
        f"dependsOn={_short_value(observed_edges)}",
        "design D9",
    )
    ponr_steps = [str(item.get("stepId")) for item in rows if item.get("ponr") is True]
    expect(
        ponr_steps == ["service-live"],
        "fulfillment pattern dry run ponr",
        f"ponrOn={_short_value(ponr_steps)}",
        "design D9",
    )
    kinds = sorted({str(item.get("kind")) for item in rows})
    expect(
        kinds == ["callSystem"],
        "fulfillment pattern dry run callSystem-only",
        f"kinds={_short_value(kinds)}",
        "design D9",
    )
    expected_modes = {
        "pilot-check": "sync",
        "cosmos-activate": "callback",
        "oso-activate": "callback",
        "service-live": "sync",
    }
    observed_modes = {
        str(item.get("stepId")): item.get("completionMode") for item in rows
    }
    expect(
        observed_modes == expected_modes,
        "fulfillment pattern dry run completion modes",
        f"completionMode={_short_value(observed_modes)}",
        "design D9",
    )


def act1_catalog(rt: Runtime, cfg: Config, state: dict[str, Any]) -> dict[str, Any]:
    """Act 1: create the run-suffixed product spec, CFS, pattern and rule (design D9, D13).

    Ordering: product spec (draft -> test -> active), CFS (draft -> test -> active),
    pattern (draft -> test -> dry run -> published), attach pattern (fulfillable),
    decomposition rule (draft -> active), and the throwaway draft refusal spec.
    Stores the ids in ``state`` and returns them.
    """
    admin = _require_token(state, "admin_token", "admin token")
    run_id = _require_state_value(state, "run_id", "run id")
    names = _catalog_names(run_id)
    pc = cfg.product_catalog_url
    sc = cfg.service_catalog_url

    # -- product specification: draft -> test -> active --------------------
    status, created = _api_call(
        rt,
        "POST",
        f"{pc}/productSpecification",
        token=admin,
        body=_product_specification_body(run_id),
        idempotency_key=_idempotency_key("product-spec"),
    )
    spec_id, _ = _expect_created(
        status, created, "product specification created", names["product_spec"], "design D9"
    )
    spec_url = f"{pc}/productSpecification/{spec_id}"
    _patch_lifecycle(rt, spec_url, admin, "test", "product specification", "design D9")
    _patch_lifecycle(rt, spec_url, admin, "active", "product specification", "design D9")

    # -- CFS specification: draft -> test -> active ------------------------
    status, created = _api_call(
        rt,
        "POST",
        f"{sc}/serviceSpecification",
        token=admin,
        body=_cfs_specification_body(run_id),
        idempotency_key=_idempotency_key("cfs-spec"),
    )
    cfs_id, _ = _expect_created(
        status, created, "CFS specification created", names["cfs_spec"], "design D9"
    )
    cfs_url = f"{sc}/serviceSpecification/{cfs_id}"
    _patch_lifecycle(rt, cfs_url, admin, "test", "CFS specification", "design D9")
    _patch_lifecycle(rt, cfs_url, admin, "active", "CFS specification", "design D9")

    # -- fulfillment pattern: draft -> test -> dry run -> published --------
    status, created = _api_call(
        rt,
        "POST",
        f"{sc}/fulfillmentPattern",
        token=admin,
        body=_fulfillment_pattern_body(run_id, cfs_id),
        idempotency_key=_idempotency_key("fulfillment-pattern"),
    )
    pattern_id, _ = _expect_created(
        status, created, "fulfillment pattern created", names["pattern"], "design D9"
    )
    pattern_url = f"{sc}/fulfillmentPattern/{pattern_id}"
    _patch_lifecycle(rt, pattern_url, admin, "test", "fulfillment pattern", "design D9")

    dry_status, preview = _api_call(
        rt,
        "POST",
        f"{pattern_url}/dryRun",
        token=admin,
        body=_pattern_dry_run_body(spec_id),
        idempotency_key=_idempotency_key("pattern-dry-run"),
    )
    expect(
        dry_status == 200 and isinstance(preview, Mapping),
        "fulfillment pattern dry run accepted",
        f"HTTP {dry_status} — {_safe_body(preview)}",
        "design D9",
    )
    _assert_plan_preview(preview)

    pub_status, published = _api_call(
        rt,
        "PATCH",
        pattern_url,
        token=admin,
        body={"lifecycleStatus": "published"},
        content_type="application/merge-patch+json",
        idempotency_key=_idempotency_key("lifecycle-fulfillment-pattern-published"),
    )
    published_state = published.get("lifecycleStatus") if isinstance(published, Mapping) else None
    validated = published.get("dryRunValidated") if isinstance(published, Mapping) else None
    expect(
        pub_status == 200 and published_state == "published" and validated is True,
        "fulfillment pattern published",
        f"HTTP {pub_status} lifecycleStatus={published_state} dryRunValidated={validated}",
        "design D9",
    )

    # -- attach the published pattern to the active CFS --------------------
    attach_status, attached = _api_call(
        rt,
        "PUT",
        f"{cfs_url}/fulfillmentPatternRef",
        token=admin,
        body={"id": pattern_id},
        idempotency_key=_idempotency_key("pattern-attach"),
    )
    fulfillable = attached.get("fulfillable") if isinstance(attached, Mapping) else None
    ref = attached.get("fulfillmentPatternRef") if isinstance(attached, Mapping) else None
    ref_id = ref.get("id") if isinstance(ref, Mapping) else None
    expect(
        attach_status == 200 and fulfillable is True and ref_id == pattern_id,
        "CFS specification fulfillable",
        f"HTTP {attach_status} fulfillable={fulfillable} pattern={ref_id}",
        "design D9",
    )

    # -- decomposition rule: draft -> active -------------------------------
    status, created = _api_call(
        rt,
        "POST",
        f"{sc}/decompositionRule",
        token=admin,
        body=_decomposition_rule_body(spec_id, cfs_id),
        idempotency_key=_idempotency_key("decomposition-rule"),
    )
    rule_id, _ = _expect_created(
        status, created, "decomposition rule created", f"spec={spec_id} cfs={cfs_id}", "design D9"
    )
    _patch_lifecycle(
        rt,
        f"{sc}/decompositionRule/{rule_id}",
        admin,
        "active",
        "decomposition rule",
        "design D9",
    )

    # -- throwaway draft spec for the refusal leg (left in draft) ----------
    status, created = _api_call(
        rt,
        "POST",
        f"{pc}/productSpecification",
        token=admin,
        body=_product_specification_body(run_id, draft=True),
        idempotency_key=_idempotency_key("product-spec-draft"),
    )
    draft_spec_id, _ = _expect_created(
        status,
        created,
        "draft product specification created",
        names["draft_spec"],
        "design D9",
    )

    ids = {
        "spec_id": spec_id,
        "draft_spec_id": draft_spec_id,
        "cfs_id": cfs_id,
        "pattern_id": pattern_id,
        "rule_id": rule_id,
    }
    state.update(ids)
    check(
        "act 1 complete",
        True,
        f"spec={spec_id} draft={draft_spec_id} cfs={cfs_id} pattern={pattern_id} rule={rule_id}",
        "design D9",
    )
    return ids


# ---------------------------------------------------------------------------
# Act 2: CPQ intake, duplicate, draft-reference refusal (task 2.3)
# ---------------------------------------------------------------------------


def _cpq_submission_body(run_id: str, leg: str) -> dict[str, Any]:
    """``SubmissionCreate`` body with an explicit target identity (leg-suffixed)."""
    return {
        "channel": CPQ_SUBMISSION_CHANNEL,
        "externalId": f"wsk-{run_id}-{leg}",
        "idempotencyKey": f"wsk-key-{run_id}-{leg}",
    }


def _refusal_error_detail(record: Mapping[str, Any]) -> tuple[Any, Any, str]:
    """The TMF ``code``, ``reason`` and ``message`` of a rejected submission record."""
    response_body = record.get("responseBody")
    if not isinstance(response_body, Mapping):
        return None, None, ""
    message = response_body.get("message")
    return response_body.get("code"), response_body.get("reason"), str(message or "")


def act2_intake(
    rt: Runtime,
    cfg: Config,
    state: dict[str, Any],
    order_state: dict[str, Any],
) -> dict[str, Any]:
    """Act 2: CPQ scenario happy; main submission; duplicate; draft-reference refusal.

    The CPQ template row is re-pointed at the created active product specification
    (the origin is recorded once through the read-only control API), then the
    refusal leg points it at the draft spec, submits, asserts the target's
    ``400 InvalidInput`` naming the draft state and restores the recorded origin.
    Returns ``order_state`` (``main_order_id``, submission ids and identities).
    """
    admin = _require_token(state, "admin_token", "admin token")
    run_id = _require_state_value(state, "run_id", "run id")
    spec_id = _require_state_value(state, "spec_id", "active product specification id")
    draft_spec_id = _require_state_value(
        state, "draft_spec_id", "draft product specification id"
    )

    origin = state.get("cpq_template_origin")
    if not (
        isinstance(origin, Mapping)
        and isinstance(origin.get("spec_id"), str)
        and origin["spec_id"]
        and isinstance(origin.get("customer_id"), str)
        and origin["customer_id"]
    ):
        origin = align_cpq_template(rt, cfg, state, spec_id)
    origin_spec = str(origin["spec_id"])
    origin_customer = str(origin["customer_id"])

    cpq = cfg.cpq_sim_url

    # -- CPQ scenario happy (selects tpl-ott-dia-3site for the submissions) --
    scenario_status, scenario_body = _api_call(
        rt,
        "PUT",
        f"{cpq}/scenario",
        token=admin,
        body={"scenario": CPQ_SCENARIO_HAPPY},
        idempotency_key=_idempotency_key("cpq-scenario"),
    )
    expect(
        scenario_status == 200,
        "cpq scenario happy",
        f"HTTP {scenario_status} — {_safe_body(scenario_body)}",
        "design D9",
    )

    # -- submission 1 (sync) -> main order id -------------------------------
    main_body = _cpq_submission_body(run_id, CPQ_MAIN_LEG)
    sub_status, record = _api_call(
        rt,
        "POST",
        f"{cpq}/submissions",
        token=admin,
        body=main_body,
        idempotency_key=_idempotency_key("cpq-submission-main"),
    )
    expect(
        sub_status == 201 and isinstance(record, Mapping),
        "cpq submission main accepted",
        f"HTTP {sub_status} — {_safe_body(record)}",
        "design D9",
    )
    expect(
        record.get("status") == "completed",
        "cpq submission main completed",
        f"status={record.get('status')} responseStatus={record.get('responseStatus')} "
        f"attempts={record.get('attempts')}",
        "design D9",
    )
    main_order_id = record.get("orderId")
    expect(
        isinstance(main_order_id, str) and bool(main_order_id),
        "main order accepted",
        f"orderId={main_order_id} externalId={main_body['externalId']}",
        "design D9",
    )

    # -- the accepted product order is readable through the delivered API ---
    order_status, order = _api_call(
        rt, "GET", f"{cfg.product_ordering_url}/productOrder/{main_order_id}", token=admin
    )
    observed_order_id = order.get("id") if isinstance(order, Mapping) else None
    observed_state = order.get("state") if isinstance(order, Mapping) else None
    expect(
        order_status == 200 and observed_order_id == main_order_id,
        "main product order readable",
        f"HTTP {order_status} id={observed_order_id} state={observed_state}",
        "design D9",
    )

    # -- duplicate submission with the same target identity -> original id --
    dup_status, dup_record = _api_call(
        rt,
        "POST",
        f"{cpq}/submissions",
        token=admin,
        body=main_body,
        idempotency_key=_idempotency_key("cpq-submission-duplicate"),
    )
    expect(
        dup_status == 201 and isinstance(dup_record, Mapping),
        "cpq duplicate submission accepted",
        f"HTTP {dup_status} — {_safe_body(dup_record)}",
        "design D9",
    )
    dup_order_id = dup_record.get("orderId")
    expect(
        dup_record.get("status") == "completed" and dup_order_id == main_order_id,
        "duplicate submission returns the original order",
        f"status={dup_record.get('status')} orderId={dup_order_id} expected={main_order_id}",
        "design D9",
    )

    # -- refusal leg: template -> draft spec; submit; assert 400 InvalidInput -
    refusal_body = _cpq_submission_body(run_id, CPQ_DRAFT_LEG)
    refusal_status = 0
    refusal_record: Any = None
    try:
        _update_cpq_template_row(rt, cfg, draft_spec_id, CPQ_TEMPLATE_CUSTOMER_ID)
        check(
            "cpq template pointed at draft spec",
            True,
            f"specification={draft_spec_id}",
            "design D2",
        )
        refusal_status, refusal_record = _api_call(
            rt,
            "POST",
            f"{cpq}/submissions",
            token=admin,
            body=refusal_body,
            idempotency_key=_idempotency_key("cpq-submission-draft"),
        )
    finally:
        _update_cpq_template_row(rt, cfg, origin_spec, origin_customer)
        check(
            "cpq template restored after refusal leg",
            True,
            f"specification={origin_spec} customer={origin_customer}",
            "design D2",
        )

    expect(
        refusal_status == 201 and isinstance(refusal_record, Mapping),
        "draft-reference submission recorded",
        f"HTTP {refusal_status} — {_safe_body(refusal_record)}",
        "design D9",
    )
    expect(
        refusal_record.get("status") == "rejected",
        "draft-reference submission rejected",
        f"status={refusal_record.get('status')} responseStatus={refusal_record.get('responseStatus')} "
        f"orderId={refusal_record.get('orderId')}",
        "design D9",
    )
    expect(
        refusal_record.get("responseStatus") == 400,
        "draft-reference refused HTTP 400",
        f"responseStatus={refusal_record.get('responseStatus')}",
        "design D9",
    )
    code, reason, message = _refusal_error_detail(refusal_record)
    expect(
        str(code) == "400" and reason == "InvalidInput",
        "draft-reference refused InvalidInput",
        f"code={code} reason={reason}",
        "design D9",
    )
    expect(
        "in state 'draft'" in message,
        "draft-reference message names the draft state",
        f"message={message[:200]}",
        "design D9",
    )
    expect(
        refusal_record.get("orderId") in (None, ""),
        "draft-reference created no order",
        f"orderId={refusal_record.get('orderId')}",
        "design D9",
    )

    order_state.update(
        {
            "main_order_id": main_order_id,
            "main_external_id": main_body["externalId"],
            "main_idempotency_key": main_body["idempotencyKey"],
            "main_submission_id": record.get("id"),
            "duplicate_submission_id": dup_record.get("id"),
            "duplicate_order_id": dup_order_id,
            "refusal_submission_id": refusal_record.get("id"),
            "refusal_external_id": refusal_body["externalId"],
            "refusal_response_status": refusal_record.get("responseStatus"),
            "refusal_reason": reason,
            "refusal_message": message[:200],
        }
    )
    state["main_order_id"] = main_order_id
    state["order_state"] = order_state
    check(
        "act 2 complete",
        True,
        f"mainOrder={main_order_id} duplicateOrder={dup_order_id} "
        f"refusalStatus={refusal_record.get('responseStatus')} reason={reason}",
        "design D9",
    )
    return order_state


# ---------------------------------------------------------------------------
# Act 3 and Act 4: main-order fulfillment (jeopardy, fallout, retry) and
# project/site/milestone projections (task 2.4; design D9(a), D10)
# ---------------------------------------------------------------------------


#: Sentinel distinguishing "no observation in hand" from a real ``None`` value.
_NO_OBSERVATION = object()


def _poll_until(
    rt: Runtime,
    state: Mapping[str, Any],
    fetch: Callable[[], Any],
    predicate: Callable[[Any], bool],
    timeout_s: float,
    label: str,
    ref: str,
    *,
    interval_s: float = POLL_INTERVAL_S,
    start_at: float | None = None,
    initial: Any = _NO_OBSERVATION,
) -> Any:
    """Poll ``fetch`` via ``rt.sleep``/``rt.monotonic`` until ``predicate`` holds.

    Every loop checks the overall ``--timeout`` budget first (an exhausted
    budget raises ``DemoBlocked``, exit 2). A stage deadline expiry records
    ``FAIL`` with the last observed projection and raises ``DemoFailed``
    (exit 1). ``initial`` is an observation already in hand at this instant:
    it is evaluated first and, when it does not satisfy the predicate, the
    first ``fetch`` waits one interval so the same projection is not read
    twice in a row.
    """
    timeout = max(0.0, float(timeout_s))
    interval = max(0.01, float(interval_s))
    origin = rt.monotonic() if start_at is None else float(start_at)
    deadline = origin + timeout
    # Bounded even if an injected clock does not advance on sleep.
    max_attempts = int(timeout / interval) + 3
    last: Any = None
    attempts = 0
    if initial is not _NO_OBSERVATION:
        last = initial
        if predicate(last):
            return last
        ensure_budget(rt, state, ref=ref)
        remaining = deadline - rt.monotonic()
        if remaining <= 0:
            detail = f"timed out after {timeout:g}s; last observed {_short_value(last)}"
            check(label, False, detail, ref)
            raise DemoFailed(f"{label}  — {detail}")
        rt.sleep(min(interval, remaining))
    while True:
        ensure_budget(rt, state, ref=ref)
        attempts += 1
        last = fetch()
        if predicate(last):
            return last
        remaining = deadline - rt.monotonic()
        if remaining <= 0 or attempts >= max_attempts:
            detail = f"timed out after {timeout:g}s; last observed {_short_value(last)}"
            check(label, False, detail, ref)
            raise DemoFailed(f"{label}  — {detail}")
        rt.sleep(min(interval, remaining))


def _collection_rows(payload: Any, key: str) -> list[Mapping[str, Any]]:
    """Rows of a collection body: a bare list or a mapping carrying ``key``."""
    rows: Any = payload
    if isinstance(payload, Mapping):
        rows = payload.get(key)
    if not isinstance(rows, list):
        return []
    return [row for row in rows if isinstance(row, Mapping)]


def _header_int(headers: Mapping[str, str] | None, name: str) -> int | None:
    """An integer response header (case-insensitive), or None when absent/invalid."""
    if not headers:
        return None
    lowered = {str(key).lower(): value for key, value in headers.items()}
    value = lowered.get(name.lower())
    if value is None:
        return None
    try:
        return int(str(value).strip())
    except ValueError:
        return None


def _api_call_with_headers(
    rt: Runtime,
    method: str,
    url: str,
    *,
    token: str | None = None,
    body: Any = None,
    idempotency_key: str | None = None,
    content_type: str = "application/json",
) -> tuple[int, dict[str, str], Any]:
    """Like ``_api_call`` but also returns the response headers (for ``X-Total-Count``)."""
    headers: dict[str, str] = {
        "Accept": "application/json",
        "X-Correlation-Id": _correlation_key(),
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if idempotency_key:
        headers["Idempotency-Key"] = idempotency_key
    data: bytes | None = None
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = content_type
    status, response_headers, raw = rt.http(
        method.upper(), url, headers=headers, data=data
    )
    return int(status), dict(response_headers or {}), _parse_body(raw)


def _configure_simulator(
    rt: Runtime,
    cfg: Config,
    admin: str,
    sys_id: str,
    update: Mapping[str, Any],
    label: str,
    ref: str,
) -> None:
    """Merge-patch one simulator config for a leg and assert the read-back fields."""
    config_url = f"{_simulator_control_url(cfg, sys_id)}/config"
    status, updated = _api_call(rt, "PUT", config_url, token=admin, body=dict(update))
    expect(
        status == 200,
        label,
        f"HTTP {status} — {_safe_body(updated)}",
        ref,
    )
    read_status, readback = _api_call(rt, "GET", config_url, token=admin)
    expect(
        read_status == 200 and isinstance(readback, Mapping),
        f"{sys_id} simulator config readable",
        f"HTTP {read_status} — {_safe_body(readback)}",
        ref,
    )
    mismatches = [
        key for key, expected in update.items() if readback.get(key) != expected
    ]
    observed = {
        "scenario": readback.get("scenario"),
        "seed": readback.get("seed"),
        "callbackDelayMs": readback.get("callbackDelayMs"),
        "callbackUrl": readback.get("callbackUrl"),
    }
    expect(
        not mismatches,
        f"{sys_id} simulator config applied",
        f"mismatches={','.join(sorted(mismatches)) or 'none'} "
        f"scenario={observed['scenario']} seed={observed['seed']} "
        f"callbackDelayMs={observed['callbackDelayMs']} "
        f"callbackUrl={observed['callbackUrl']}",
        ref,
    )


def _plan_jobs(plan: Any) -> list[Mapping[str, Any]]:
    """The embedded ``job[]`` of a processFlow projection."""
    if not isinstance(plan, Mapping):
        return []
    jobs = plan.get("job")
    if not isinstance(jobs, list):
        return []
    return [job for job in jobs if isinstance(job, Mapping)]


def _plan_summary(plan: Any) -> dict[str, Any]:
    """Compact ids/states view of a plan for predicates and timeout details."""
    if not isinstance(plan, Mapping):
        return {"planId": None, "state": None, "jeopardy": None, "jobs": []}
    return {
        "planId": plan.get("id"),
        "state": plan.get("state"),
        "jeopardy": plan.get("jeopardy"),
        "jobs": [
            {
                "id": job.get("id"),
                "siteId": job.get("siteId"),
                "stepId": job.get("stepId"),
                "state": job.get("state"),
                "jeopardy": job.get("jeopardy"),
                "attempt": job.get("attempt"),
            }
            for job in _plan_jobs(plan)
        ],
    }


def _job_at(
    jobs: Sequence[Mapping[str, Any]], site_id: str, step_id: str
) -> Mapping[str, Any] | None:
    """The plan item for one (site, step) pair."""
    return next(
        (
            job
            for job in jobs
            if job.get("siteId") == site_id and job.get("stepId") == step_id
        ),
        None,
    )


def _read_plan(rt: Runtime, cfg: Config, admin: str, plan_id: str) -> Mapping[str, Any]:
    """Read the processFlow projection with its embedded dependency graph."""
    status, plan = _api_call(
        rt, "GET", f"{cfg.orchestration_url}/processFlow/{plan_id}", token=admin
    )
    if status != 200:
        expect(
            False,
            "orchestration plan readable",
            f"HTTP {status} — {_safe_body(plan)}",
            "design D9",
        )
    if not isinstance(plan, Mapping):
        expect(
            False,
            "orchestration plan readable",
            f"unexpected body {_safe_body(plan)}",
            "design D9",
        )
    return plan


def _work_record_count(
    rt: Runtime, cfg: Config, admin: str, sys_id: str
) -> dict[str, Any]:
    """Read a simulator's work-record count (``X-Total-Count`` when present, else rows)."""
    control = _simulator_control_url(cfg, sys_id)
    status, headers, body = _api_call_with_headers(
        rt, "GET", f"{control}/workRecords?limit=100", token=admin
    )
    if status != 200:
        expect(
            False,
            f"{sys_id} work records listed",
            f"HTTP {status} — {_safe_body(body)}",
            "design D9",
        )
    rows = _collection_rows(body, "workRecords")
    header_total = _header_int(headers, "x-total-count")
    count = header_total if header_total is not None else len(rows)
    return {"count": count, "header": header_total, "rows": len(rows)}


def _pm_project_ids(rt: Runtime, cfg: Config, pm: str) -> list[str]:
    """PM-token read of the customer-a projects (``GET customerProject``)."""
    project_query = urllib.parse.urlencode(
        {"customerExternalId": "customer-a", "limit": 100}
    )
    status, projects_body = _api_call(
        rt,
        "GET",
        f"{cfg.project_management_url}/customerProject?{project_query}",
        token=pm,
    )
    if status != 200:
        expect(
            False,
            "customer projects readable",
            f"HTTP {status} — {_safe_body(projects_body)}",
            "design Flow 2",
        )
    return [
        str(project.get("id"))
        for project in _collection_rows(projects_body, "customerProject")
        if isinstance(project.get("id"), str) and project.get("id")
    ]


def _pm_order_milestone(
    rt: Runtime, cfg: Config, pm: str, project_id: str, order_id: str
) -> Mapping[str, Any] | None:
    """PM-token read of one project's milestones; the milestone of ``order_id``."""
    milestone_query = urllib.parse.urlencode(
        {"customerProjectId": project_id, "limit": 100}
    )
    status, milestones_body = _api_call(
        rt,
        "GET",
        f"{cfg.project_management_url}/milestone?{milestone_query}",
        token=pm,
    )
    if status != 200:
        expect(
            False,
            "milestones readable",
            f"HTTP {status} — {_safe_body(milestones_body)}",
            "design Flow 2",
        )
    return next(
        (
            milestone
            for milestone in _collection_rows(milestones_body, "milestone")
            if milestone.get("orderId") == order_id
        ),
        None,
    )


def _pm_milestone_for_order(
    rt: Runtime,
    cfg: Config,
    pm: str,
    state: dict[str, Any],
    order_id: str,
) -> tuple[str | None, Mapping[str, Any] | None]:
    """PM-token projection read: the customer-a project and the order's milestone.

    A project id already observed through the PM token in this run is reused
    so a later milestone poll reads only the milestone projection; the
    milestone itself is always read fresh (a miss falls back to the project
    list).
    """
    candidates: list[str] = []
    cached = state.get("project_id")
    if isinstance(cached, str) and cached:
        candidates.append(cached)
    for project_id in candidates:
        milestone = _pm_order_milestone(rt, cfg, pm, project_id, order_id)
        if isinstance(milestone, Mapping):
            state["project_id"] = project_id
            state["milestone_id"] = milestone.get("id")
            return project_id, milestone
    for project_id in _pm_project_ids(rt, cfg, pm):
        if project_id in candidates:
            continue
        milestone = _pm_order_milestone(rt, cfg, pm, project_id, order_id)
        if isinstance(milestone, Mapping):
            state["project_id"] = project_id
            state["milestone_id"] = milestone.get("id")
            return project_id, milestone
    return None, None


def _poll_pm_milestone(
    rt: Runtime,
    cfg: Config,
    pm: str,
    state: dict[str, Any],
    order_id: str,
    predicate: Callable[[dict[str, Any]], bool],
    timeout_s: float,
    label: str,
    ref: str,
) -> dict[str, Any]:
    """Poll the PM projection until the order's milestone satisfies ``predicate``."""
    def fetch() -> dict[str, Any]:
        project_id, milestone = _pm_milestone_for_order(rt, cfg, pm, state, order_id)
        summary = (
            {
                "id": milestone.get("id"),
                "orderId": milestone.get("orderId"),
                "state": milestone.get("state"),
                "jeopardy": milestone.get("jeopardy"),
                "jeopardyReason": milestone.get("jeopardyReason"),
                "achievedDate": milestone.get("achievedDate"),
            }
            if isinstance(milestone, Mapping)
            else None
        )
        return {"projectId": project_id, "milestone": summary}

    result = _poll_until(rt, state, fetch, predicate, timeout_s, label, ref)
    milestone_view = result.get("milestone")
    if isinstance(milestone_view, Mapping):
        state["project_id"] = result.get("projectId")
        state["milestone_id"] = milestone_view.get("id")
    return result


def act3_main_order(
    rt: Runtime, cfg: Config, state: dict[str, Any], order_id: str
) -> dict[str, Any]:
    """Act 3: configure the simulators, wait for the plan, assert jeopardy and the
    fallout task, drive the retry and assert completion and work-record counts.

    Cosmos runs ``partial-failure`` with seed ``demo-seed-1``, ``callbackUrl``
    null and ``callbackDelayMs`` 500; OSO runs ``late-callback`` with
    ``callbackDelayMs`` 25000 so its callback is due after the ``PT18S`` wait
    timer and the ``PT5S`` poll fallback completes it (design D9(a), D10).
    """
    admin = _require_token(state, "admin_token", "admin token")
    pm = _require_token(state, "pm_token", "PM token")
    _require_state_value(state, "run_id", "run id")
    pattern_id = _require_state_value(state, "pattern_id", "fulfillment pattern id")

    # -- pinned simulator configuration for the main-order leg --------------
    _configure_simulator(
        rt,
        cfg,
        admin,
        "cosmos",
        {
            "scenario": ACT3_COSMOS_SCENARIO,
            "seed": ACT3_COSMOS_SEED,
            "callbackUrl": None,
            "callbackDelayMs": ACT3_COSMOS_CALLBACK_DELAY_MS,
        },
        "cosmos simulator configured (partial-failure, callbacks suppressed)",
        "design D9(a)",
    )
    _configure_simulator(
        rt,
        cfg,
        admin,
        "oso",
        {
            "scenario": ACT3_OSO_SCENARIO,
            "callbackDelayMs": ACT3_OSO_CALLBACK_DELAY_MS,
        },
        "oso simulator configured (late-callback)",
        "design D10",
    )

    # -- plan built (<= 60 s): per-site decomposition into 12 items ----------
    order_query = urllib.parse.urlencode({"orderId": order_id, "limit": 10})
    plans_url = f"{cfg.orchestration_url}/processFlow?{order_query}"

    def fetch_plan_listing() -> dict[str, Any]:
        status, body = _api_call(rt, "GET", plans_url, token=admin)
        if status != 200:
            expect(
                False,
                "orchestration plans listed",
                f"HTTP {status} — {_safe_body(body)}",
                "design D9",
            )
        rows = _collection_rows(body, "processFlow")
        return {
            "plans": [
                {
                    "id": row.get("id"),
                    "state": row.get("state"),
                    "productOrderId": row.get("productOrderId"),
                }
                for row in rows
            ]
        }

    listing = _poll_until(
        rt,
        state,
        fetch_plan_listing,
        lambda value: any(item.get("id") for item in value["plans"]),
        PLAN_BUILT_TIMEOUT_S,
        "orchestration plan built",
        "design D9",
    )
    plan_rows = [item for item in listing["plans"] if item.get("id")]
    matched_rows = [
        item for item in plan_rows if item.get("productOrderId") == order_id
    ]
    plan_row = matched_rows[0] if matched_rows else plan_rows[0]
    plan_id = str(plan_row["id"])
    state["plan_id"] = plan_id
    check(
        "orchestration plan built",
        True,
        f"planId={plan_id} state={plan_row.get('state')} orderId={order_id}",
        "design D9",
    )

    plan = _read_plan(rt, cfg, admin, plan_id)
    jobs = _plan_jobs(plan)
    expect(
        plan.get("state") == "active",
        "orchestration plan active",
        f"planId={plan_id} state={plan.get('state')} jobs={len(jobs)}",
        "design D9",
    )
    expect(
        len(jobs) == MAIN_ORDER_ITEM_COUNT,
        "plan item count 12",
        f"jobs={len(jobs)} expected={MAIN_ORDER_ITEM_COUNT}",
        "design D9",
    )
    expected_pairs = {
        (site, step) for site in MAIN_ORDER_SITE_LIST for step in PATTERN_STEP_IDS
    }
    observed_pairs = {
        (str(job.get("siteId")), str(job.get("stepId"))) for job in jobs
    }
    expect(
        observed_pairs == expected_pairs,
        "plan decomposition per site",
        f"sites={','.join(sorted({site for site, _ in observed_pairs}))} "
        f"pairs={len(observed_pairs)} expected={len(expected_pairs)}",
        "design D9",
    )
    wrong_pattern = [
        job.get("id")
        for job in jobs
        if job.get("patternId") != pattern_id
        or job.get("patternVersion") != MAIN_ORDER_PATTERN_VERSION
    ]
    expect(
        not wrong_pattern,
        "plan jobs carry patternId and patternVersion 1",
        f"patternId={pattern_id} patternVersion={MAIN_ORDER_PATTERN_VERSION} "
        f"mismatches={len(wrong_pattern)}",
        "design D9",
    )
    observed_states = {str(job.get("state")) for job in jobs}
    invalid_state_jobs = [
        job.get("id")
        for job in jobs
        if job.get("state") not in PLAN_ITEM_STATE_VOCABULARY
    ]
    expect(
        not invalid_state_jobs,
        "plan job states in the item-state vocabulary",
        f"jobs={len(jobs)} states={','.join(sorted(observed_states))} "
        f"invalid={len(invalid_state_jobs)}",
        "design D9",
    )
    failing_job = _job_at(jobs, MAIN_ORDER_FAILING_SITE, MAIN_ORDER_FAILING_STEP)
    failing_job_id = failing_job.get("id") if isinstance(failing_job, Mapping) else None
    expect(
        isinstance(failing_job_id, str) and bool(failing_job_id),
        "site-c cosmos-activate job present",
        f"site={MAIN_ORDER_FAILING_SITE} step={MAIN_ORDER_FAILING_STEP} "
        f"jobId={failing_job_id}",
        "design D9",
    )
    site_c_item_id = str(failing_job_id)
    state["site_c_item_id"] = site_c_item_id
    activate_keys = {
        (site, step)
        for site in MAIN_ORDER_SITE_LIST
        for step in MAIN_ORDER_ACTIVATE_STEPS
    }

    def fetch_plan_summary() -> dict[str, Any]:
        return _plan_summary(_read_plan(rt, cfg, admin, plan_id))

    # -- jeopardy raised on every activate job -------------------------------
    # Read from the audit trail, not from the job view: an item that waits for
    # a callback stays `running` (only manual tasks are `waiting`), and its
    # jeopardy clears as soon as the poll confirms completion, often within a
    # second, so polling the job view can miss it.
    activate_started_at = rt.monotonic()
    activate_ids = {
        str(job.get("id")): (str(job.get("siteId")), str(job.get("stepId")))
        for job in jobs
        if (str(job.get("siteId")), str(job.get("stepId"))) in activate_keys
    }
    jeopardy_query = urllib.parse.urlencode(
        {
            "orderId": order_id,
            "entityType": "planItem",
            "action": "jeopardyRaised",
            "limit": 100,
        }
    )
    jeopardy_url = f"{cfg.orchestration_url}/auditRecord?{jeopardy_query}"

    def fetch_jeopardy() -> dict[str, Any]:
        status, body = _api_call(rt, "GET", jeopardy_url, token=admin)
        if status != 200:
            expect(
                False,
                "jeopardy audit entries listed",
                f"HTTP {status} — {_safe_body(body)}",
                "design D10",
            )
        raised: dict[str, Any] = {}
        for row in _collection_rows(body, "auditRecord"):
            context = row.get("context")
            item_id = str(row.get("entityId"))
            if (
                item_id in activate_ids
                and isinstance(context, Mapping)
                and context.get("reason") == JEOPARDY_WAIT_REASON
            ):
                raised[item_id] = context.get("waitSeconds")
        return {"waitSecondsByItem": raised}

    jeopardy_view = _poll_until(
        rt,
        state,
        fetch_jeopardy,
        lambda value: set(value["waitSecondsByItem"]) == set(activate_ids),
        JEOPARDY_RAISE_TIMEOUT_S,
        "jeopardy raised on activate jobs",
        "design D10",
        interval_s=JEOPARDY_POLL_INTERVAL_S,
        start_at=activate_started_at,
    )
    raised_waits = jeopardy_view["waitSecondsByItem"]
    expect(
        len(raised_waits) == len(activate_keys)
        and all(wait == JEOPARDY_WAIT_S for wait in raised_waits.values()),
        "jeopardy raised",
        f"activateJobs={len(activate_keys)} raised={len(raised_waits)} "
        f"waitSeconds={sorted({str(wait) for wait in raised_waits.values()})} "
        f"expected={JEOPARDY_WAIT_S}",
        "design D10",
    )

    # -- fallout task readable (<= 60 s) via the poll-driven timeout ---------
    fallout_query = urllib.parse.urlencode(
        {"state": "open", "orderId": order_id, "limit": 100}
    )
    fallout_url = f"{cfg.orchestration_url}/falloutTask?{fallout_query}"

    def fetch_fallout() -> dict[str, Any]:
        status, body = _api_call(rt, "GET", fallout_url, token=admin)
        if status != 200:
            expect(
                False,
                "fallout tasks listed",
                f"HTTP {status} — {_safe_body(body)}",
                "design D9",
            )
        rows = _collection_rows(body, "falloutTask")
        return {
            "tasks": [
                {
                    "id": row.get("id"),
                    "state": row.get("state"),
                    "planId": row.get("planId"),
                    "itemId": row.get("itemId"),
                    "productOrderId": row.get("productOrderId"),
                    "failureReason": row.get("failureReason"),
                    "attempts": row.get("attempts"),
                    "lastAction": row.get("lastAction"),
                }
                for row in rows
            ]
        }

    fallout_listing = _poll_until(
        rt,
        state,
        fetch_fallout,
        lambda value: any(
            task.get("state") == "open" and task.get("itemId") == site_c_item_id
            for task in value["tasks"]
        ),
        FALLOUT_READY_TIMEOUT_S,
        "fallout task readable",
        "design D9",
        interval_s=FALLOUT_POLL_INTERVAL_S,
        start_at=activate_started_at,
        initial={"tasks": []},
    )
    open_tasks = [
        task for task in fallout_listing["tasks"] if task.get("state") == "open"
    ]
    expect(
        len(open_tasks) == 1,
        "exactly one open fallout task",
        f"open={len(open_tasks)} "
        f"taskIds={','.join(str(task.get('id')) for task in open_tasks) or 'none'}",
        "design D9",
    )
    fallout_task = open_tasks[0]
    task_id = fallout_task.get("id")
    expect(
        isinstance(task_id, str) and bool(task_id),
        "fallout task id present",
        f"taskId={task_id} itemId={fallout_task.get('itemId')}",
        "design D9",
    )
    task_id = str(task_id)
    state["fallout_task_id"] = task_id
    expect(
        fallout_task.get("itemId") == site_c_item_id,
        "fallout task is the site-c cosmos-activate item",
        f"taskId={task_id} itemId={fallout_task.get('itemId')} "
        f"expected={site_c_item_id}",
        "design D9",
    )
    expect(
        fallout_task.get("planId") == plan_id,
        "fallout task names the main plan",
        f"taskId={task_id} planId={fallout_task.get('planId')} expected={plan_id}",
        "design D9",
    )
    expect(
        fallout_task.get("productOrderId") == order_id,
        "fallout task names the main order",
        f"taskId={task_id} productOrderId={fallout_task.get('productOrderId')} "
        f"expected={order_id}",
        "design D9",
    )
    expect(
        fallout_task.get("failureReason") == FALLOUT_FAILURE_REASON,
        "fallout from the polling fallback",
        f"taskId={task_id} failureReason={fallout_task.get('failureReason')} "
        f"expected={FALLOUT_FAILURE_REASON}",
        "design D9",
    )
    expect(
        fallout_task.get("attempts") == MAIN_ORDER_FIRST_ATTEMPT,
        "fallout task at attempt 1",
        f"taskId={task_id} attempts={fallout_task.get('attempts')} "
        f"expected={MAIN_ORDER_FIRST_ATTEMPT}",
        "design D9",
    )

    # -- the site-c item is in fallout (after its wait timed out) ------------
    plan = _read_plan(rt, cfg, admin, plan_id)
    pre_retry_summary = _plan_summary(plan)
    failing_now = _job_at(
        _plan_jobs(plan), MAIN_ORDER_FAILING_SITE, MAIN_ORDER_FAILING_STEP
    )
    failing_state = failing_now.get("state") if isinstance(failing_now, Mapping) else None
    failing_attempt = (
        failing_now.get("attempt") if isinstance(failing_now, Mapping) else None
    )
    expect(
        failing_state == "fallout",
        "site-c cosmos-activate item in fallout",
        f"itemId={site_c_item_id} state={failing_state} attempt={failing_attempt}",
        "design D9(a)",
    )
    expect(
        site_c_item_id in raised_waits,
        "site-c item passed through jeopardy",
        f"itemId={site_c_item_id} waitSeconds={raised_waits.get(site_c_item_id)}",
        "design D10",
    )

    # -- PM projection: milestone jeopardy while the item is in fallout ------
    milestone_view = _poll_pm_milestone(
        rt,
        cfg,
        pm,
        state,
        order_id,
        lambda value: isinstance(value.get("milestone"), Mapping)
        and value["milestone"].get("jeopardy") is True,
        PROJECTION_REFRESH_TIMEOUT_S,
        "milestone jeopardy raised",
        "design D9(a)",
    )
    milestone = milestone_view["milestone"]
    expect(
        milestone.get("jeopardyReason") == MAIN_ORDER_JEOPARDY_REASON,
        "milestone jeopardy names the order item",
        f"milestoneId={milestone.get('id')} jeopardy={milestone.get('jeopardy')} "
        f"reason={milestone.get('jeopardyReason')}",
        "design D9(a)",
    )

    # -- retry: cosmos back to happy-path, signed callback at the hub --------
    _configure_simulator(
        rt,
        cfg,
        admin,
        "cosmos",
        {
            "scenario": RETRY_COSMOS_SCENARIO,
            "callbackDelayMs": RETRY_COSMOS_CALLBACK_DELAY_MS,
            "callbackUrl": f"{cfg.integration_hub_url}/callbacks/cosmos",
        },
        "cosmos simulator configured for the retry",
        "design D9(a)",
    )
    action_status, resolved = _api_call(
        rt,
        "POST",
        f"{cfg.orchestration_url}/falloutTask/{task_id}/actions",
        token=admin,
        body={"action": FALLOUT_RETRY_ACTION, "comment": FALLOUT_RETRY_COMMENT},
        idempotency_key=_idempotency_key("fallout-retry"),
    )
    resolved_id = resolved.get("id") if isinstance(resolved, Mapping) else None
    resolved_state = resolved.get("state") if isinstance(resolved, Mapping) else None
    resolved_action = (
        resolved.get("lastAction") if isinstance(resolved, Mapping) else None
    )
    expect(
        action_status == 200
        and resolved_id == task_id
        and resolved_state == "resolved"
        and resolved_action == FALLOUT_RETRY_ACTION,
        "fallout retry accepted",
        f"HTTP {action_status} taskId={resolved_id} state={resolved_state} "
        f"lastAction={resolved_action}",
        "design D9(a)",
    )
    retry_started_at = rt.monotonic()

    # -- the retried item completes on attempt 2 (<= 90 s after the action) --
    def retry_item_completed(summary: dict[str, Any]) -> bool:
        item = next(
            (
                job
                for job in summary["jobs"]
                if job["siteId"] == MAIN_ORDER_FAILING_SITE
                and job["stepId"] == MAIN_ORDER_FAILING_STEP
            ),
            None,
        )
        return (
            item is not None
            and item["state"] == "completed"
            and item["attempt"] == MAIN_ORDER_RETRY_ATTEMPT
        )

    retry_summary = _poll_until(
        rt,
        state,
        fetch_plan_summary,
        retry_item_completed,
        RETRY_COMPLETE_TIMEOUT_S,
        "site-c item completed on attempt 2",
        "design D9(a)",
        interval_s=RETRY_POLL_INTERVAL_S,
        start_at=retry_started_at,
        initial=pre_retry_summary,
    )
    check(
        "site-c item completed on attempt 2",
        True,
        f"itemId={site_c_item_id} attempt={MAIN_ORDER_RETRY_ATTEMPT}",
        "design D9(a)",
    )

    # -- completion: all 12 items, plan, orderStatus, product order (<= 60 s) -
    completion_started_at = rt.monotonic()
    order_status_url = f"{cfg.orchestration_url}/orderStatus/{order_id}"

    def fetch_completion() -> dict[str, Any]:
        plan_view = _read_plan(rt, cfg, admin, plan_id)
        status, order_status = _api_call(rt, "GET", order_status_url, token=admin)
        if status != 200:
            expect(
                False,
                "order status projection readable",
                f"HTTP {status} — {_safe_body(order_status)}",
                "design D9",
            )
        status_body = order_status if isinstance(order_status, Mapping) else {}
        return {
            "plan": _plan_summary(plan_view),
            "orderStatus": {
                "productOrderId": status_body.get("productOrderId"),
                "planId": status_body.get("planId"),
                "state": status_body.get("state"),
                "jeopardy": status_body.get("jeopardy"),
                "itemsCompleted": status_body.get("itemsCompleted"),
                "itemsTotal": status_body.get("itemsTotal"),
                "itemsFailed": status_body.get("itemsFailed"),
            },
        }

    def order_completed(value: dict[str, Any]) -> bool:
        jobs_view = value["plan"]["jobs"]
        status_view = value["orderStatus"]
        if not isinstance(status_view, Mapping):
            return False
        return (
            value["plan"]["state"] == "completed"
            and len(jobs_view) == MAIN_ORDER_ITEM_COUNT
            and all(job["state"] == "completed" for job in jobs_view)
            and status_view.get("state") == "completed"
            and status_view.get("jeopardy") is False
            and status_view.get("itemsCompleted") == MAIN_ORDER_ITEMS_COMPLETED
        )

    completion = _poll_until(
        rt,
        state,
        fetch_completion,
        order_completed,
        ORDER_COMPLETION_TIMEOUT_S,
        "order completed and jeopardy cleared",
        "design D9(a)",
        interval_s=COMPLETION_POLL_INTERVAL_S,
        start_at=completion_started_at,
        initial={"plan": retry_summary, "orderStatus": None},
    )
    final_jobs = completion["plan"]["jobs"]
    completed_count = sum(1 for job in final_jobs if job["state"] == "completed")
    expect(
        len(final_jobs) == MAIN_ORDER_ITEM_COUNT
        and completed_count == MAIN_ORDER_ITEM_COUNT,
        "all 12 plan items completed",
        f"jobs={len(final_jobs)} completed={completed_count} "
        f"expected={MAIN_ORDER_ITEM_COUNT}",
        "design D9(a)",
    )
    expect(
        completion["plan"]["state"] == "completed",
        "orchestration plan completed",
        f"planId={plan_id} state={completion['plan']['state']}",
        "design D9(a)",
    )
    still_jeopardy = [
        (job["siteId"], job["stepId"])
        for job in final_jobs
        if job["stepId"] in MAIN_ORDER_ACTIVATE_STEPS
        and job["jeopardy"] is True
    ]
    expect(
        not still_jeopardy,
        "jeopardy cleared on activate jobs",
        f"activateJobs={len(activate_keys)} stillInJeopardy={len(still_jeopardy)}",
        "design D10",
    )
    status_view = completion["orderStatus"]
    expect(
        status_view["jeopardy"] is False,
        "order status jeopardy cleared",
        f"orderId={order_id} state={status_view['state']} "
        f"jeopardy={status_view['jeopardy']} itemsCompleted={status_view['itemsCompleted']}",
        "design D9(a)",
    )
    expect(
        status_view["itemsCompleted"] == MAIN_ORDER_ITEMS_COMPLETED,
        "order status itemsCompleted 12",
        f"orderId={order_id} itemsCompleted={status_view['itemsCompleted']} "
        f"expected={MAIN_ORDER_ITEMS_COMPLETED}",
        "design D9(a)",
    )

    product_order_url = f"{cfg.product_ordering_url}/productOrder/{order_id}"

    def fetch_product_order() -> dict[str, Any]:
        status, body = _api_call(rt, "GET", product_order_url, token=admin)
        if status != 200:
            expect(
                False,
                "product order readable",
                f"HTTP {status} — {_safe_body(body)}",
                "design D9",
            )
        row = body if isinstance(body, Mapping) else {}
        return {"id": row.get("id"), "state": row.get("state")}

    product_order = _poll_until(
        rt,
        state,
        fetch_product_order,
        lambda value: value["state"] == "completed",
        PROJECTION_REFRESH_TIMEOUT_S,
        "product order completed",
        "design D9(a)",
    )
    expect(
        product_order["state"] == "completed",
        "product order completed",
        f"orderId={order_id} state={product_order['state']}",
        "design D9(a)",
    )

    cosmos_records = _work_record_count(rt, cfg, admin, "cosmos")
    oso_records = _work_record_count(rt, cfg, admin, "oso")
    expect(
        cosmos_records["count"] == COSMOS_WORK_RECORD_COUNT,
        "cosmos work-record count 4",
        f"count={cosmos_records['count']} header={cosmos_records['header']} "
        f"rows={cosmos_records['rows']} expected={COSMOS_WORK_RECORD_COUNT}",
        "design D9(a)",
    )
    expect(
        oso_records["count"] == OSO_WORK_RECORD_COUNT,
        "oso work-record count 3",
        f"count={oso_records['count']} header={oso_records['header']} "
        f"rows={oso_records['rows']} expected={OSO_WORK_RECORD_COUNT}",
        "design D9(a)",
    )
    state["cosmos_work_records"] = cosmos_records["count"]
    state["oso_work_records"] = oso_records["count"]

    ids = {
        "plan_id": plan_id,
        "site_c_item_id": site_c_item_id,
        "fallout_task_id": task_id,
    }
    state.update(ids)
    check(
        "act 3 complete",
        True,
        f"planId={plan_id} falloutTask={task_id} siteCItem={site_c_item_id} "
        f"cosmosWorkRecords={cosmos_records['count']} "
        f"osoWorkRecords={oso_records['count']} orderId={order_id}",
        "design D9(a)",
    )
    return ids


def act4_projections(
    rt: Runtime, cfg: Config, state: dict[str, Any], order_id: str
) -> dict[str, Any]:
    """Act 4: assert the project, site and milestone projections with the PM token.

    Reads only projections (``GET customerProject``, ``GET milestone``,
    ``GET projectSite``) as ``galaxy-pm``; prints the Studio order link and the
    Portal project status link (ids and links only).
    """
    pm = _require_token(state, "pm_token", "PM token")
    milestone_view = _poll_pm_milestone(
        rt,
        cfg,
        pm,
        state,
        order_id,
        lambda value: isinstance(value.get("milestone"), Mapping)
        and value["milestone"].get("state") == "achieved"
        and value["milestone"].get("jeopardy") is False
        and bool(value["milestone"].get("achievedDate")),
        PROJECTION_REFRESH_TIMEOUT_S,
        "milestone achieved and jeopardy cleared",
        "design Flow 2",
    )
    project_id = milestone_view.get("projectId")
    expect(
        isinstance(project_id, str) and bool(project_id),
        "customer project found",
        f"projectId={project_id} customer=customer-a",
        "design Flow 2",
    )
    milestone_raw = milestone_view.get("milestone")
    milestone = milestone_raw if isinstance(milestone_raw, Mapping) else {}
    expect(
        milestone.get("orderId") == order_id,
        "order milestone readable",
        f"milestoneId={milestone.get('id')} orderId={milestone.get('orderId')} "
        f"expected={order_id}",
        "design Flow 2",
    )
    expect(
        milestone.get("state") == "achieved",
        "milestone achieved",
        f"milestoneId={milestone.get('id')} state={milestone.get('state')} "
        f"achievedDate={milestone.get('achievedDate')}",
        "design Flow 2",
    )
    expect(
        bool(milestone.get("achievedDate")),
        "milestone achievedDate set",
        f"milestoneId={milestone.get('id')} "
        f"achievedDate={milestone.get('achievedDate')}",
        "design Flow 2",
    )
    expect(
        milestone.get("jeopardy") is False,
        "milestone jeopardy cleared",
        f"milestoneId={milestone.get('id')} jeopardy={milestone.get('jeopardy')}",
        "design D10",
    )

    site_query = urllib.parse.urlencode(
        {"customerProjectId": project_id, "limit": 100}
    )
    sites_status, sites_body = _api_call(
        rt,
        "GET",
        f"{cfg.project_management_url}/projectSite?{site_query}",
        token=pm,
    )
    expect(
        sites_status == 200,
        "project sites readable",
        f"HTTP {sites_status} — {_safe_body(sites_body)}",
        "design Flow 2",
    )
    sites = _collection_rows(sites_body, "projectSite")
    site_codes = {
        str(site.get("siteCode"))
        for site in sites
        if site.get("siteCode") is not None
    }
    missing_sites = [site for site in MAIN_ORDER_SITE_LIST if site not in site_codes]
    expect(
        not missing_sites,
        "project sites include site-a, site-b, site-c",
        f"siteCodes={','.join(sorted(site_codes)) or 'none'} "
        f"missing={','.join(missing_sites) or 'none'}",
        "design Flow 2",
    )
    site_a = next((site for site in sites if site.get("siteCode") == "site-a"), None)
    raw_services = site_a.get("services") if isinstance(site_a, Mapping) else None
    services = (
        [row for row in raw_services if isinstance(row, Mapping)]
        if isinstance(raw_services, list)
        else []
    )
    order_services = [row for row in services if row.get("orderId") == order_id]
    statuses = [row.get("fulfillmentStatus") for row in order_services]
    expect(
        bool(order_services) and all(status == "completed" for status in statuses),
        "site-a service for the order completed",
        f"site=site-a orderId={order_id} services={len(order_services)} "
        f"fulfillmentStatus={','.join(str(status) for status in statuses) or 'none'}",
        "design Flow 2",
    )

    studio_link = _guarded_link_url(f"{cfg.studio_url}/operations/orders/{order_id}")
    portal_link = _guarded_link_url(f"{cfg.portal_url}/projects/{project_id}/status")
    print(f"link  studio order   — {studio_link}", flush=True)
    print(f"link  portal project — {portal_link}", flush=True)
    check(
        "project deep links",
        True,
        f"studio={studio_link} portal={portal_link}",
        "design Flow 2",
    )
    state["project_id"] = project_id
    state["milestone_id"] = milestone.get("id")
    state["studio_order_link"] = studio_link
    state["portal_status_link"] = portal_link
    result = {
        "project_id": project_id,
        "milestone_id": milestone.get("id"),
        "studio_order_link": studio_link,
        "portal_status_link": portal_link,
    }
    check(
        "act 4 complete",
        True,
        f"projectId={project_id} milestoneId={milestone.get('id')} "
        f"state={milestone.get('state')} jeopardy={milestone.get('jeopardy')}",
        "design Flow 2",
    )
    return result


# ---------------------------------------------------------------------------
# Compensation probe, dead-letter leg and restoration (task 2.5; design D8,
# D9(b), D11, D12)
# ---------------------------------------------------------------------------


def _probe_product_order_body(run_id: str, spec_id: str) -> dict[str, Any]:
    """The TMF622 ``ProductOrder`` body for the single-site compensation probe."""
    return {
        "@type": "ProductOrder",
        "externalId": [
            {
                "@type": "ExternalIdentifier",
                "owner": "walking-skeleton-demo",
                "externalIdentifierType": "ProductOrder",
                "id": f"{PROBE_EXTERNAL_ID_PREFIX}-{run_id}",
            }
        ],
        "productOrderItem": [
            {
                "id": "1",
                "action": "add",
                "product": {
                    "@type": "Product",
                    "name": "Walking Skeleton probe service",
                    "productSpecification": {
                        "@type": "ProductSpecificationRef",
                        "id": spec_id,
                        "version": PROBE_SPEC_VERSION,
                    },
                    "productCharacteristic": [
                        {
                            "name": RULE_CONDITION_CHARACTERISTIC,
                            "valueType": "integer",
                            "value": PROBE_BANDWIDTH_MBPS,
                        }
                    ],
                },
            }
        ],
        "place": [
            {
                "@type": "GeographicSite",
                "name": PROBE_SITE_NAME,
                "code": PROBE_SITE_CODE,
                "status": "active",
            }
        ],
        "relatedParty": [
            {
                "role": "customer",
                "partyOrPartyRole": {
                    "@type": "PartyRef",
                    "id": PROBE_CUSTOMER_ID,
                    "name": PROBE_CUSTOMER_NAME,
                },
            }
        ],
        "requestedCompletionDate": PROBE_COMPLETION_DATE,
    }


def probe_compensation(
    rt: Runtime, cfg: Config, state: dict[str, Any]
) -> dict[str, Any]:
    """Compensation probe: TMF622 probe order, fallout, ``compensate`` -> cancelled/partial.

    Cosmos runs ``rejection-after-accept`` with ``callbackUrl`` null (callbacks
    suppressed) so the single failed leaf ``cosmos-activate`` reaches fallout
    through the wait timeout and poll fallback; OSO runs ``happy-path`` so
    ``oso-activate`` and ``service-live`` complete. The empty saga sets the item
    ``cancelled`` and rolls the probe plan up ``partial``; the probe product
    order stays ``inProgress`` (design D9(b)).
    """
    admin = _require_token(state, "admin_token", "admin token")
    run_id = _require_state_value(state, "run_id", "run id")
    spec_id = _require_state_value(state, "spec_id", "active product specification id")

    # -- pinned simulator configuration for the probe leg --------------------
    _configure_simulator(
        rt,
        cfg,
        admin,
        "cosmos",
        {"scenario": PROBE_COSMOS_SCENARIO, "callbackUrl": None},
        "cosmos simulator configured (rejection-after-accept, callbacks suppressed)",
        "design D9(b)",
    )
    _configure_simulator(
        rt,
        cfg,
        admin,
        "oso",
        {"scenario": PROBE_OSO_SCENARIO, "callbackDelayMs": PROBE_OSO_CALLBACK_DELAY_MS},
        "oso simulator configured (happy-path)",
        "design D9(b)",
    )

    # -- single-site probe order through the delivered TMF622 API ------------
    probe_body = _probe_product_order_body(run_id, spec_id)
    order_status, order = _api_call(
        rt,
        "POST",
        f"{cfg.product_ordering_url}/productOrder",
        token=admin,
        body=probe_body,
        idempotency_key=_idempotency_key("probe-product-order"),
    )
    order_map = order if isinstance(order, Mapping) else {}
    probe_order_id = order_map.get("id")
    expect(
        order_status == 201
        and isinstance(probe_order_id, str)
        and bool(probe_order_id),
        "probe product order accepted",
        f"HTTP {order_status} orderId={probe_order_id} state={order_map.get('state')}",
        "design D9(b)",
    )
    probe_order_id = str(probe_order_id)
    probe_accepted_at = rt.monotonic()
    state["probe_order_id"] = probe_order_id

    # -- probe plan built: 4 items on site-probe (<= 60 s) -------------------
    order_query = urllib.parse.urlencode({"orderId": probe_order_id, "limit": 10})
    plans_url = f"{cfg.orchestration_url}/processFlow?{order_query}"

    def fetch_probe_plan() -> dict[str, Any]:
        list_status, listing = _api_call(rt, "GET", plans_url, token=admin)
        if list_status != 200:
            expect(
                False,
                "probe orchestration plans listed",
                f"HTTP {list_status} — {_safe_body(listing)}",
                "design D9(b)",
            )
        rows = _collection_rows(listing, "processFlow")
        matched = next(
            (
                row
                for row in rows
                if row.get("productOrderId") == probe_order_id and row.get("id")
            ),
            next((row for row in rows if row.get("id")), None),
        )
        if matched is None:
            return {"planId": None, "state": None, "jobs": []}
        summary = _plan_summary(_read_plan(rt, cfg, admin, str(matched["id"])))
        summary["planId"] = summary.get("planId") or str(matched["id"])
        return summary

    expected_pairs = {(PROBE_SITE_CODE, step) for step in PATTERN_STEP_IDS}

    def probe_plan_ready(summary: Mapping[str, Any]) -> bool:
        jobs = summary.get("jobs") or []
        pairs = {
            (str(job.get("siteId")), str(job.get("stepId"))) for job in jobs
        }
        return (
            bool(summary.get("planId"))
            and len(jobs) == PROBE_ITEM_COUNT
            and pairs == expected_pairs
        )

    plan_summary = _poll_until(
        rt,
        state,
        fetch_probe_plan,
        probe_plan_ready,
        PLAN_BUILT_TIMEOUT_S,
        "probe plan built with 4 items on site-probe",
        "design D9(b)",
    )
    probe_plan_id = str(plan_summary["planId"])
    state["probe_plan_id"] = probe_plan_id
    probe_jobs = list(plan_summary.get("jobs") or [])
    check(
        "probe plan built",
        True,
        f"planId={probe_plan_id} items={len(probe_jobs)} site={PROBE_SITE_CODE} "
        f"steps={','.join(step for _, step in sorted(expected_pairs))}",
        "design D9(b)",
    )
    probe_cosmos = _job_at(probe_jobs, PROBE_SITE_CODE, MAIN_ORDER_FAILING_STEP)
    probe_cosmos_id = (
        probe_cosmos.get("id") if isinstance(probe_cosmos, Mapping) else None
    )
    expect(
        isinstance(probe_cosmos_id, str) and bool(probe_cosmos_id),
        "probe cosmos-activate job present",
        f"site={PROBE_SITE_CODE} step={MAIN_ORDER_FAILING_STEP} "
        f"jobId={probe_cosmos_id}",
        "design D9(b)",
    )
    probe_cosmos_id = str(probe_cosmos_id)
    state["probe_item_id"] = probe_cosmos_id

    def fetch_probe_summary() -> dict[str, Any]:
        return _plan_summary(_read_plan(rt, cfg, admin, probe_plan_id))

    def completed_probe_steps(summary: Mapping[str, Any]) -> set[str]:
        return {
            str(job.get("stepId"))
            for job in (summary.get("jobs") or [])
            if job.get("siteId") == PROBE_SITE_CODE
            and job.get("state") == "completed"
        }

    # -- oso-activate and service-live complete ------------------------------
    def probe_oso_complete(summary: Mapping[str, Any]) -> bool:
        done = completed_probe_steps(summary)
        return all(step in done for step in PROBE_COMPLETED_STEPS)

    _poll_until(
        rt,
        state,
        fetch_probe_summary,
        probe_oso_complete,
        PROBE_OSO_COMPLETE_TIMEOUT_S,
        "probe oso-activate and service-live completed",
        "design D9(b)",
        interval_s=PROBE_POLL_INTERVAL_S,
        initial=plan_summary,
    )
    check(
        "probe oso-activate and service-live completed",
        True,
        f"steps={','.join(PROBE_COMPLETED_STEPS)} state=completed",
        "design D9(b)",
    )

    # -- cosmos-activate reaches fallout: one open task for the probe order ---
    fallout_query = urllib.parse.urlencode(
        {"state": FALLOUT_TASK_OPEN_STATE, "orderId": probe_order_id, "limit": 100}
    )
    fallout_url = f"{cfg.orchestration_url}/falloutTask?{fallout_query}"

    def fetch_probe_fallout() -> dict[str, Any]:
        status, body = _api_call(rt, "GET", fallout_url, token=admin)
        if status != 200:
            expect(
                False,
                "probe fallout tasks listed",
                f"HTTP {status} — {_safe_body(body)}",
                "design D9(b)",
            )
        rows = _collection_rows(body, "falloutTask")
        return {
            "tasks": [
                {
                    "id": row.get("id"),
                    "state": row.get("state"),
                    "planId": row.get("planId"),
                    "itemId": row.get("itemId"),
                    "productOrderId": row.get("productOrderId"),
                    "failureReason": row.get("failureReason"),
                    "attempts": row.get("attempts"),
                    "lastAction": row.get("lastAction"),
                }
                for row in rows
            ]
        }

    probe_fallout_listing = _poll_until(
        rt,
        state,
        fetch_probe_fallout,
        lambda value: any(
            task.get("state") == FALLOUT_TASK_OPEN_STATE
            and task.get("itemId") == probe_cosmos_id
            for task in value["tasks"]
        ),
        FALLOUT_READY_TIMEOUT_S,
        "probe fallout task readable",
        "design D9(b)",
        interval_s=PROBE_FALLOUT_POLL_INTERVAL_S,
        start_at=probe_accepted_at,
        initial={"tasks": []},
    )
    open_probe_tasks = [
        task
        for task in probe_fallout_listing["tasks"]
        if task.get("state") == FALLOUT_TASK_OPEN_STATE
    ]
    expect(
        len(open_probe_tasks) == 1,
        "exactly one open probe fallout task",
        f"open={len(open_probe_tasks)} "
        f"taskIds={','.join(str(task.get('id')) for task in open_probe_tasks) or 'none'}",
        "design D9(b)",
    )
    probe_task = open_probe_tasks[0]
    probe_task_id = probe_task.get("id")
    expect(
        isinstance(probe_task_id, str) and bool(probe_task_id),
        "probe fallout task id present",
        f"taskId={probe_task_id} itemId={probe_task.get('itemId')}",
        "design D9(b)",
    )
    probe_task_id = str(probe_task_id)
    state["probe_fallout_task_id"] = probe_task_id
    expect(
        probe_task.get("itemId") == probe_cosmos_id,
        "probe fallout task is the cosmos-activate item",
        f"taskId={probe_task_id} itemId={probe_task.get('itemId')} "
        f"expected={probe_cosmos_id}",
        "design D9(b)",
    )
    expect(
        probe_task.get("planId") == probe_plan_id,
        "probe fallout task names the probe plan",
        f"taskId={probe_task_id} planId={probe_task.get('planId')} "
        f"expected={probe_plan_id}",
        "design D9(b)",
    )
    expect(
        probe_task.get("productOrderId") == probe_order_id,
        "probe fallout task names the probe order",
        f"taskId={probe_task_id} productOrderId={probe_task.get('productOrderId')} "
        f"expected={probe_order_id}",
        "design D9(b)",
    )
    expect(
        probe_task.get("failureReason") == FALLOUT_FAILURE_REASON,
        "probe fallout from the polling fallback",
        f"taskId={probe_task_id} failureReason={probe_task.get('failureReason')} "
        f"expected={FALLOUT_FAILURE_REASON}",
        "design D9(b)",
    )

    fallout_plan = fetch_probe_summary()
    probe_cosmos_now = next(
        (
            job
            for job in (fallout_plan.get("jobs") or [])
            if job.get("siteId") == PROBE_SITE_CODE
            and job.get("stepId") == MAIN_ORDER_FAILING_STEP
        ),
        None,
    )
    probe_cosmos_state = probe_cosmos_now.get("state") if probe_cosmos_now else None
    expect(
        probe_cosmos_state == "fallout",
        "probe cosmos-activate item in fallout",
        f"itemId={probe_cosmos_id} state={probe_cosmos_state}",
        "design D9(b)",
    )

    # -- compensate: empty saga -> item cancelled, no cancelWork invocation ---
    action_status, task_after = _api_call(
        rt,
        "POST",
        f"{cfg.orchestration_url}/falloutTask/{probe_task_id}/actions",
        token=admin,
        body={"action": PROBE_COMPENSATE_ACTION},
        idempotency_key=_idempotency_key("fallout-compensate"),
    )
    task_after_map = task_after if isinstance(task_after, Mapping) else {}
    last_action = task_after_map.get("lastAction")
    expect(
        action_status == 200 and last_action == PROBE_COMPENSATE_ACTION,
        "probe fallout compensate accepted",
        f"HTTP {action_status} taskId={task_after_map.get('id')} "
        f"state={task_after_map.get('state')} lastAction={last_action}",
        "design D9(b)",
    )
    compensate_started_at = rt.monotonic()

    # -- probe plan partial (3 completed, 1 cancelled) <= 30 s after action ---
    def probe_plan_partial(summary: Mapping[str, Any]) -> bool:
        jobs = summary.get("jobs") or []
        if summary.get("state") != PROBE_PLAN_STATE or len(jobs) != PROBE_ITEM_COUNT:
            return False
        cosmos_job = next(
            (
                job
                for job in jobs
                if job.get("siteId") == PROBE_SITE_CODE
                and job.get("stepId") == MAIN_ORDER_FAILING_STEP
            ),
            None,
        )
        if cosmos_job is None or cosmos_job.get("state") != "cancelled":
            return False
        return (
            sum(1 for job in jobs if job.get("state") == "completed")
            == PROBE_ITEM_COUNT - 1
            and sum(1 for job in jobs if job.get("state") == "cancelled") == 1
        )

    partial = _poll_until(
        rt,
        state,
        fetch_probe_summary,
        probe_plan_partial,
        PROBE_PARTIAL_TIMEOUT_S,
        "probe plan partial after compensate",
        "design D9(b)",
        interval_s=PROBE_PARTIAL_POLL_INTERVAL_S,
        start_at=compensate_started_at,
        initial=fallout_plan,
    )
    partial_jobs = list(partial.get("jobs") or [])
    cancelled_item = next(
        (
            job
            for job in partial_jobs
            if job.get("siteId") == PROBE_SITE_CODE
            and job.get("stepId") == MAIN_ORDER_FAILING_STEP
        ),
        None,
    )
    cancelled_state = cancelled_item.get("state") if cancelled_item else None
    expect(
        cancelled_state == "cancelled",
        "probe cosmos-activate item cancelled",
        f"itemId={probe_cosmos_id} state={cancelled_state}",
        "design D9(b)",
    )
    completed_count = sum(1 for job in partial_jobs if job.get("state") == "completed")
    cancelled_count = sum(1 for job in partial_jobs if job.get("state") == "cancelled")
    expect(
        partial.get("state") == PROBE_PLAN_STATE
        and len(partial_jobs) == PROBE_ITEM_COUNT
        and completed_count == PROBE_ITEM_COUNT - 1
        and cancelled_count == 1,
        "probe plan partial",
        f"planId={probe_plan_id} state={partial.get('state')} "
        f"items={len(partial_jobs)} completed={completed_count} "
        f"cancelled={cancelled_count}",
        "design D9(b)",
    )

    # -- the probe product order stays inProgress ----------------------------
    probe_order_url = f"{cfg.product_ordering_url}/productOrder/{probe_order_id}"

    def fetch_probe_order() -> dict[str, Any]:
        status, body = _api_call(rt, "GET", probe_order_url, token=admin)
        if status != 200:
            expect(
                False,
                "probe product order readable",
                f"HTTP {status} — {_safe_body(body)}",
                "design D9(b)",
            )
        row = body if isinstance(body, Mapping) else {}
        return {"id": row.get("id"), "state": row.get("state")}

    probe_order_view = _poll_until(
        rt,
        state,
        fetch_probe_order,
        lambda value: value["state"] == PROBE_ORDER_STATE,
        PROBE_ORDER_STATE_TIMEOUT_S,
        "probe product order inProgress",
        "design D9(b)",
    )
    expect(
        probe_order_view["state"] == PROBE_ORDER_STATE,
        "probe product order inProgress",
        f"orderId={probe_order_id} state={probe_order_view['state']} "
        f"expected={PROBE_ORDER_STATE}",
        "design D9(b)",
    )

    # -- no cancelWork invocation: no cancel work record on either simulator --
    cosmos_cancel = _work_record_kind_count(rt, cfg, admin, "cosmos", "cancel")
    oso_cancel = _work_record_kind_count(rt, cfg, admin, "oso", "cancel")
    expect(
        cosmos_cancel["count"] == 0 and oso_cancel["count"] == 0,
        "no cancelWork invocation",
        f"cosmosCancelRecords={cosmos_cancel['count']} "
        f"osoCancelRecords={oso_cancel['count']}",
        "design D9(b)",
    )

    ids = {
        "probe_order_id": probe_order_id,
        "probe_plan_id": probe_plan_id,
        "probe_item_id": probe_cosmos_id,
        "probe_fallout_task_id": probe_task_id,
        "probe_plan_state": partial.get("state"),
        "probe_order_state": probe_order_view["state"],
    }
    state.update(ids)
    check(
        "compensation probe complete",
        True,
        f"probeOrder={probe_order_id} probePlan={probe_plan_id} "
        f"state={partial.get('state')} completed={completed_count} "
        f"cancelled={cancelled_count} orderState={probe_order_view['state']} "
        f"cancelWork=0",
        "design D9(b)",
    )
    return ids


def _work_record_kind_count(
    rt: Runtime, cfg: Config, admin: str, sys_id: str, kind: str
) -> dict[str, Any]:
    """Count a simulator's work records of one ``kind`` (e.g. ``cancel``)."""
    control = _simulator_control_url(cfg, sys_id)
    query = urllib.parse.urlencode({"kind": kind, "limit": 100})
    status, headers, body = _api_call_with_headers(
        rt, "GET", f"{control}/workRecords?{query}", token=admin
    )
    if status != 200:
        expect(
            False,
            f"{sys_id} work records listed",
            f"HTTP {status} — {_safe_body(body)}",
            "design D9(b)",
        )
    rows = _collection_rows(body, "workRecords")
    header_total = _header_int(headers, "x-total-count")
    count = header_total if header_total is not None else len(rows)
    return {"count": count, "header": header_total, "rows": len(rows)}


def _rfc3339_utc(value: datetime) -> str:
    """An RFC3339 UTC timestamp (``Z`` suffix) for the seeded event."""
    if value.tzinfo is None:
        # timezone.utc (not datetime.UTC) keeps the script runnable on the
        # operator's system python3 (3.9) as well as the 3.13 uv environment.
        value = value.replace(tzinfo=timezone.utc)  # noqa: UP017
    return value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")  # noqa: UP017


def _seeded_event_body(
    *,
    order_id: str,
    item_id: str,
    fallout_task_id: str,
    event_id: str,
    correlation_id: str,
    timestamp: str,
) -> dict[str, Any]:
    """The one seeded EventBridge/CloudEvents message for the DLQ (ids/states only)."""
    detail: dict[str, Any] = {
        "specversion": "1.0",
        "id": event_id,
        "source": SEEDED_EVENT_SOURCE,
        "type": SEEDED_EVENT_DETAIL_TYPE,
        "subject": item_id,
        "datacontenttype": "application/json",
        "time": timestamp,
        "correlationid": correlation_id,
        "orderid": order_id,
        "data": {
            "eventId": event_id,
            "eventTime": timestamp,
            "eventType": SEEDED_EVENT_TYPE_NAME,
            "correlationId": correlation_id,
            "event": {
                "planItem": {
                    "id": item_id,
                    "state": "fallout",
                    "productOrderId": order_id,
                    "stepId": MAIN_ORDER_FAILING_STEP,
                    "siteId": MAIN_ORDER_FAILING_SITE,
                },
                "falloutTask": {
                    "id": fallout_task_id,
                    "state": FALLOUT_TASK_OPEN_STATE,
                    "failureReason": FALLOUT_FAILURE_REASON,
                },
            },
        },
    }
    return {
        "version": SEEDED_EVENT_VERSION,
        "id": event_id,
        "detail-type": SEEDED_EVENT_DETAIL_TYPE,
        "source": SEEDED_EVENT_SOURCE,
        "time": timestamp,
        "region": REGION,
        "resources": [],
        "detail": detail,
    }


def _dead_letter_url(cfg: Config, message_id: str | None = None) -> str:
    base = f"{cfg.event_hub_url}/deadLetter"
    if message_id is None:
        return base
    return f"{base}/{urllib.parse.quote(message_id, safe='')}"


def _list_dead_letter_rows(
    rt: Runtime, cfg: Config, admin: str
) -> list[Mapping[str, Any]]:
    """One ``GET /deadLetter?limit=100``; the collection is a bare array."""
    status, body = _api_call(
        rt,
        "GET",
        f"{_dead_letter_url(cfg)}?limit={DEAD_LETTER_LIST_LIMIT}",
        token=admin,
    )
    if status != 200:
        expect(
            False,
            "dead-letter queue listed",
            f"HTTP {status} — {_safe_body(body)}",
            "design D8",
        )
    rows: Any = body if isinstance(body, list) else None
    if rows is None and isinstance(body, Mapping):
        rows = body.get("deadLetter") or body.get("items")
    if not isinstance(rows, list):
        return []
    return [row for row in rows if isinstance(row, Mapping)]


def _dead_letter_summary(rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Compact ids/consumer view of the dead-letter list for predicates and timeouts."""
    return {
        "messages": [
            {
                "messageId": row.get("messageId"),
                "consumerId": row.get("consumerId"),
                "receiveCount": row.get("approximateReceiveCount"),
            }
            for row in rows
        ],
        "count": len(rows),
    }


def dead_letter_leg(
    rt: Runtime, cfg: Config, state: dict[str, Any], order_id: str
) -> dict[str, Any]:
    """Dead-letter leg: listener, one seeded DLQ message, list, inspect, redrive.

    Default mode redrives through ``POST /deadLetter/{id}/redrive`` with an
    ``Idempotency-Key`` and no body, asserts the ``RedriveResult`` and that the
    message leaves the list, then re-submits with the same key and asserts the
    original 200. ``--hold-dead-letter`` prints the local Studio link and waits
    (bounded by ``--hold-timeout``) for the operator's confirmed redrive instead
    (design D8, D11).
    """
    admin = _require_token(state, "admin_token", "admin token")
    item_id = _require_state_value(state, "site_c_item_id", "site-c plan item id")
    fallout_task_id = _require_state_value(state, "fallout_task_id", "fallout task id")

    # -- the listener that owns the queue and DLQ (idempotent) ---------------
    listener = ensure_hub_listener(rt, cfg, admin)
    listener_id = listener.get("id") if isinstance(listener, Mapping) else None
    expect(
        isinstance(listener_id, str) and bool(listener_id),
        "hub listener active for the dead-letter leg",
        f"id={listener_id} consumerId={DEAD_LETTER_CONSUMER_ID} "
        f"query={HUB_LISTENER_QUERY}",
        "design D8",
    )
    state["hub_listener_id"] = listener_id

    # -- seed one well-formed EventBridge/CloudEvents message into the DLQ ---
    event_id = str(uuid.uuid4())
    correlation_id = str(uuid.uuid4())
    timestamp = _rfc3339_utc(rt.now_utc())
    seeded_body = _seeded_event_body(
        order_id=order_id,
        item_id=item_id,
        fallout_task_id=fallout_task_id,
        event_id=event_id,
        correlation_id=correlation_id,
        timestamp=timestamp,
    )
    queue_url = rt.aws.get_queue_url(DEAD_LETTER_QUEUE_NAME)
    sent = rt.aws.send_message(
        queue_url, json.dumps(seeded_body, separators=(",", ":"))
    )
    seeded_id = sent.get("MessageId") if isinstance(sent, Mapping) else None
    expect(
        isinstance(seeded_id, str) and bool(seeded_id),
        "dead-letter message seeded",
        f"queue={DEAD_LETTER_QUEUE_NAME} messageId={seeded_id} "
        f"eventId={event_id} orderId={order_id}",
        "design D8",
    )
    seeded_id = str(seeded_id)
    state["seeded_message_id"] = seeded_id
    state["seeded_event_id"] = event_id

    # -- list: the seeded message is present for the demo consumer -----------
    def fetch_list() -> dict[str, Any]:
        return _dead_letter_summary(_list_dead_letter_rows(rt, cfg, admin))

    listed = _poll_until(
        rt,
        state,
        fetch_list,
        lambda summary: any(
            message.get("messageId") == seeded_id
            for message in summary.get("messages", [])
        ),
        DEAD_LETTER_LIST_TIMEOUT_S,
        "dead-letter message listed",
        "design D8",
    )
    seeded_row = next(
        (
            message
            for message in listed.get("messages", [])
            if message.get("messageId") == seeded_id
        ),
        None,
    )
    expect(
        seeded_row is not None
        and seeded_row.get("consumerId") == DEAD_LETTER_CONSUMER_ID,
        "dead-letter message listed for the demo consumer",
        f"messageId={seeded_id} "
        f"consumerId={seeded_row.get('consumerId') if seeded_row else None} "
        f"receiveCount={seeded_row.get('receiveCount') if seeded_row else None} "
        f"listed={listed.get('count')}",
        "design D8",
    )

    # -- inspect: body.detail.type and body.detail.orderid --------------------
    detail_status, detail = _api_call(
        rt, "GET", _dead_letter_url(cfg, seeded_id), token=admin
    )
    detail_map = detail if isinstance(detail, Mapping) else {}
    expect(
        detail_status == 200 and isinstance(detail, Mapping),
        "dead-letter message readable",
        f"HTTP {detail_status} messageId={detail_map.get('messageId')} "
        f"consumerId={detail_map.get('consumerId')}",
        "design D8",
    )
    expect(
        detail_map.get("messageId") == seeded_id
        and detail_map.get("consumerId") == DEAD_LETTER_CONSUMER_ID,
        "dead-letter detail names the seeded message and consumer",
        f"messageId={detail_map.get('messageId')} "
        f"consumerId={detail_map.get('consumerId')}",
        "design D8",
    )
    envelope = detail_map.get("body")
    envelope_map = envelope if isinstance(envelope, Mapping) else {}
    cloudevents = envelope_map.get("detail")
    cloudevents_map = cloudevents if isinstance(cloudevents, Mapping) else {}
    expect(
        cloudevents_map.get("type") == SEEDED_EVENT_DETAIL_TYPE,
        "dead-letter detail event type",
        f"body.detail.type={cloudevents_map.get('type')}",
        "design D8",
    )
    expect(
        cloudevents_map.get("orderid") == order_id,
        "dead-letter detail names the main order",
        f"body.detail.orderid={cloudevents_map.get('orderid')} expected={order_id}",
        "design D8",
    )
    data_map = cloudevents_map.get("data")
    seeded_event_id = data_map.get("eventId") if isinstance(data_map, Mapping) else None
    expect(
        seeded_event_id == event_id,
        "dead-letter detail event id matches the seeded envelope",
        f"body.detail.data.eventId={seeded_event_id} expected={event_id}",
        "design D8",
    )

    hold = bool(state.get("hold_dead_letter"))
    base_link = _guarded_link_url(DEAD_LETTER_VIEW_URL)
    hold_link = _guarded_link_url(
        f"{DEAD_LETTER_VIEW_URL}?{urllib.parse.urlencode({'messageId': seeded_id})}"
    )
    if hold:
        print(f"hold  local Studio dead letter — {hold_link}", flush=True)
    else:
        print(f"link  local Studio dead letter — {base_link}", flush=True)
    state["local_studio_dead_letter_link"] = hold_link if hold else base_link

    if hold:
        # -- operator confirms the redrive in the local Studio; bounded wait ---
        hold_timeout = float(state.get("hold_timeout") or 120.0)

        def seeded_absent(summary: Mapping[str, Any]) -> bool:
            return seeded_id not in {
                message.get("messageId")
                for message in summary.get("messages", [])
            }

        held = _poll_until(
            rt,
            state,
            fetch_list,
            seeded_absent,
            hold_timeout,
            "dead-letter redrive confirmed in the local Studio",
            "design D11",
        )
        expect(
            seeded_absent(held),
            "dead-letter message left the list (Studio redrive)",
            f"messageId={seeded_id} confirmed absent within {hold_timeout:g}s",
            "design D11",
        )
        state["dead_letter_redrive_mode"] = "studio"
        result = {
            "seeded_message_id": seeded_id,
            "seeded_event_id": event_id,
            "mode": "studio",
        }
        check(
            "dead-letter leg complete",
            True,
            f"mode=studio messageId={seeded_id} orderId={order_id}",
            "design D11",
        )
        return result

    # -- redrive with an Idempotency-Key and no body --------------------------
    redrive_url = f"{_dead_letter_url(cfg, seeded_id)}/redrive"
    redrive_key = _idempotency_key("dead-letter-redrive")
    redrive_status, result_body = _api_call(
        rt, "POST", redrive_url, token=admin, idempotency_key=redrive_key
    )
    result_map = result_body if isinstance(result_body, Mapping) else {}
    redriven_at = result_map.get("redrivenAt")
    expect(
        redrive_status == 200 and isinstance(result_body, Mapping),
        "dead-letter redrive accepted",
        f"HTTP {redrive_status} messageId={result_map.get('messageId')} "
        f"consumerId={result_map.get('consumerId')} "
        f"eventId={result_map.get('eventId')}",
        "design D8",
    )
    expect(
        result_map.get("messageId") == seeded_id
        and result_map.get("consumerId") == DEAD_LETTER_CONSUMER_ID
        and result_map.get("eventId") == event_id
        and isinstance(redriven_at, str)
        and bool(redriven_at),
        "dead-letter redrive result names the message and event",
        f"messageId={result_map.get('messageId')} "
        f"consumerId={result_map.get('consumerId')} "
        f"eventId={result_map.get('eventId')} redrivenAt={redriven_at}",
        "design D8",
    )
    remaining = {
        row.get("messageId") for row in _list_dead_letter_rows(rt, cfg, admin)
    }
    expect(
        seeded_id not in remaining,
        "dead-letter message left the list",
        f"messageId={seeded_id} absent={seeded_id not in remaining} "
        f"remaining={len(remaining)}",
        "design D8",
    )

    # -- the same key replays the original 200 and redrives nothing again -----
    replay_status, replay_body = _api_call(
        rt, "POST", redrive_url, token=admin, idempotency_key=redrive_key
    )
    replay_map = replay_body if isinstance(replay_body, Mapping) else {}
    expect(
        replay_status == 200
        and replay_map.get("messageId") == result_map.get("messageId")
        and replay_map.get("consumerId") == result_map.get("consumerId")
        and replay_map.get("eventId") == result_map.get("eventId")
        and isinstance(replay_map.get("redrivenAt"), str)
        and bool(replay_map.get("redrivenAt")),
        "dead-letter redrive repeated with the same key replays the original 200",
        f"HTTP {replay_status} messageId={replay_map.get('messageId')} "
        f"consumerId={replay_map.get('consumerId')} "
        f"eventId={replay_map.get('eventId')} "
        f"sameResult={replay_map.get('messageId') == result_map.get('messageId')}",
        "design D8",
    )
    remaining_replay = {
        row.get("messageId") for row in _list_dead_letter_rows(rt, cfg, admin)
    }
    expect(
        seeded_id not in remaining_replay,
        "dead-letter message still absent after the repeated key",
        f"messageId={seeded_id} absent={seeded_id not in remaining_replay} "
        f"remaining={len(remaining_replay)}",
        "design D8",
    )
    state["dead_letter_redrive_mode"] = "api"
    result = {
        "seeded_message_id": seeded_id,
        "seeded_event_id": event_id,
        "mode": "api",
    }
    check(
        "dead-letter leg complete",
        True,
        f"mode=api messageId={seeded_id} orderId={order_id} "
        f"redrivenAt={redriven_at}",
        "design D8",
    )
    return result


def restore_all(rt: Runtime, cfg: Config, state: dict[str, Any]) -> int:
    """Reset simulators, re-set callback URLs and restore the CPQ template row.

    Runs in ``main``'s ``finally``; every attempt is independent and a failure
    is recorded (never raised) so the remaining restores still run. Returns the
    number of failed restore attempts; ``main`` turns any failure into exit 1
    with ``RESTORE FAILED`` naming the failing call and the runbook command.
    """
    failures: list[dict[str, str]] = []
    admin = state.get("admin_token")
    if not isinstance(admin, str) or not admin:
        state["restore_failures"] = failures
        return 0

    def attempt(
        label: str,
        call: str,
        runbook: str,
        action: Callable[[], tuple[bool, str]],
    ) -> None:
        try:
            ok, detail = action()
        except Exception as exc:  # noqa: BLE001 - restore continues after any failure
            ok = False
            detail = f"{type(exc).__name__}: {str(exc)[:120]}"
        ok = bool(ok)
        check(label, ok, detail, "design D12")
        if not ok:
            failures.append(
                {"call": call, "detail": detail[:120], "runbook": runbook}
            )

    # -- reset cpq, cosmos and oso to the seeded defaults ---------------------
    reset_targets = (
        ("cpq", cfg.cpq_sim_url),
        ("cosmos", _simulator_control_url(cfg, "cosmos")),
        ("oso", _simulator_control_url(cfg, "oso")),
    )
    for sys_id, control in reset_targets:

        def do_reset(control_url: str = control) -> tuple[bool, str]:
            status, body = _api_call(rt, "POST", f"{control_url}/reset", token=admin)
            return status == 200, f"HTTP {status} — {_safe_body(body)}"

        attempt(
            f"restore {sys_id} simulator reset",
            f"POST /_sim/{sys_id}/reset",
            f"POST /_sim/{sys_id}/reset",
            do_reset,
        )

    # -- re-set callbackUrl on cosmos and OSO and assert the read-back --------
    for sys_id in SYSTEM_IDS:
        control = _simulator_control_url(cfg, sys_id)
        desired = f"{cfg.integration_hub_url}/callbacks/{sys_id}"

        def do_callback(
            control_url: str = control,
            sys_name: str = sys_id,
            target: str = desired,
        ) -> tuple[bool, str]:
            put_status, updated = _api_call(
                rt,
                "PUT",
                f"{control_url}/config",
                token=admin,
                body={"callbackUrl": target},
            )
            if put_status != 200:
                return False, f"PUT HTTP {put_status} — {_safe_body(updated)}"
            read_status, readback = _api_call(
                rt, "GET", f"{control_url}/config", token=admin
            )
            observed = (
                readback.get("callbackUrl") if isinstance(readback, Mapping) else None
            )
            detail = (
                f"PUT HTTP {put_status} read-back HTTP {read_status} "
                f"callbackUrl matches={observed == target}"
            )
            return read_status == 200 and observed == target, detail

        attempt(
            f"restore {sys_id} callbackUrl",
            f'PUT /_sim/{sys_id}/config {{"callbackUrl": "{desired}"}}',
            'PUT /_sim/<sys>/config {"callbackUrl": '
            '"<IntegrationHub.ApiUrl>/callbacks/<sys>"}',
            do_callback,
        )

    # -- restore the CPQ template row from the recorded origin ----------------
    origin = state.get("cpq_template_origin")

    def do_template() -> tuple[bool, str]:
        if not (
            isinstance(origin, Mapping)
            and isinstance(origin.get("spec_id"), str)
            and origin["spec_id"]
            and isinstance(origin.get("customer_id"), str)
            and origin["customer_id"]
        ):
            return True, "no CPQ template alignment recorded; nothing to restore"
        _update_cpq_template_row(
            rt, cfg, str(origin["spec_id"]), str(origin["customer_id"])
        )
        return (
            True,
            f"specification={origin['spec_id']} customer={origin['customer_id']}",
        )

    attempt(
        "restore cpq template row",
        f"dynamodb:UpdateItem pk={CPQ_TEMPLATE_PK} sk={CPQ_TEMPLATE_SK}",
        "aws dynamodb update-item --profile aws-toolkit --region us-east-2 "
        f"--table-name <CpqSimulator.StateTableName> pk/sk "
        f"{CPQ_TEMPLATE_PK}/{CPQ_TEMPLATE_SK} with the origin :vid/:cid values",
        do_template,
    )
    state["restore_failures"] = failures
    return len(failures)


# ---------------------------------------------------------------------------
# Dry-run document
# ---------------------------------------------------------------------------


def _dry_run_uuid(label: str) -> str:
    """Deterministic schema-valid UUID placeholder for ``--dry-run`` (zero network calls)."""
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"galaxy:walking-skeleton-demo:{label}"))


def planned_bodies(cfg: Config, args: argparse.Namespace) -> dict[str, Any]:
    """Planned request bodies for ``--dry-run`` (zero network calls).

    Task 2.2 adds ``integrationSystems`` (the two entry bodies) and ``mappings``
    (12 ``MappingCreate`` bodies); task 2.3 adds the Act 1 catalog/pattern/rule
    bodies and the Act 2 CPQ submission bodies; task 2.5 adds the probe and
    seeded-event bodies.
    """
    run_id = args.run_id
    integration_systems = [
        _registry_entry_body(
            cfg,
            sys_id,
            _dry_run_secret_arn(sys_id, "api-key"),
            _dry_run_secret_arn(sys_id, "callback-hmac"),
        )
        for sys_id in SYSTEM_IDS
    ]
    mappings = [
        mapping
        for sys_id in SYSTEM_IDS
        for mapping in _mapping_bodies(sys_id)
    ]
    spec_placeholder = _dry_run_uuid("product-specification")
    cfs_placeholder = _dry_run_uuid("service-specification")
    return {
        "integrationSystems": integration_systems,
        "mappings": mappings,
        "productSpecification": _product_specification_body(run_id),
        "productSpecificationDraft": _product_specification_body(run_id, draft=True),
        "serviceSpecification": _cfs_specification_body(run_id),
        "fulfillmentPattern": _fulfillment_pattern_body(run_id, cfs_placeholder),
        "patternDryRun": _pattern_dry_run_body(spec_placeholder),
        "decompositionRule": _decomposition_rule_body(spec_placeholder, cfs_placeholder),
        "cpqScenario": {"scenario": CPQ_SCENARIO_HAPPY},
        "cpqSubmissions": {
            "main": _cpq_submission_body(run_id, CPQ_MAIN_LEG),
            "duplicate": _cpq_submission_body(run_id, CPQ_MAIN_LEG),
            "draftRefusal": _cpq_submission_body(run_id, CPQ_DRAFT_LEG),
        },
        "cpqTemplateAlignment": {
            "key": {"pk": CPQ_TEMPLATE_PK, "sk": CPQ_TEMPLATE_SK},
            "updateExpression": CPQ_TEMPLATE_UPDATE_EXPRESSION,
            "paths": {
                "productOrder.productOrderItem[0].product.productSpecification.id": spec_placeholder,
                "productOrder.relatedParty[0].partyOrPartyRole.id": CPQ_TEMPLATE_CUSTOMER_ID,
            },
        },
        "probeProductOrder": _probe_product_order_body(run_id, spec_placeholder),
        "seededEvent": _seeded_event_body(
            order_id=_dry_run_uuid("main-order"),
            item_id=_dry_run_uuid("site-c-cosmos-activate-item"),
            fallout_task_id=_dry_run_uuid("fallout-task"),
            event_id=_dry_run_uuid("seeded-event"),
            correlation_id=_dry_run_uuid("seeded-event-correlation"),
            timestamp=SEEDED_EVENT_DRY_RUN_TIME,
        ),
    }


def build_dry_run_document(cfg: Config, args: argparse.Namespace) -> dict[str, Any]:
    """Assemble the ``--dry-run`` JSON document; makes no network call."""
    document: dict[str, Any] = {
        "dryRun": True,
        "runId": args.run_id,
        "timeoutSeconds": args.timeout,
        "holdDeadLetter": bool(args.hold_dead_letter),
        "holdTimeoutSeconds": args.hold_timeout,
    }
    document.update(planned_bodies(cfg, args))
    return document


_DRY_RUN_META_KEYS = frozenset(
    {"dryRun", "runId", "timeoutSeconds", "holdDeadLetter", "holdTimeoutSeconds"}
)


def _print_dry_run_summary(document: Mapping[str, Any]) -> None:
    """Readable dry-run summary on stderr; stdout stays the single JSON document."""
    planned = sorted(key for key in document if key not in _DRY_RUN_META_KEYS)
    hold = "on" if document["holdDeadLetter"] else "off"
    print(
        f"dry run — run id {document['runId']}, timeout {document['timeoutSeconds']:g}s, "
        f"hold-dead-letter {hold} (hold-timeout {document['holdTimeoutSeconds']:g}s)",
        file=sys.stderr,
        flush=True,
    )
    print(
        "planned bodies: "
        + (", ".join(planned) if planned else "(none in this foundation)"),
        file=sys.stderr,
        flush=True,
    )


# ---------------------------------------------------------------------------
# Stage list, restoration hook and entry point
# ---------------------------------------------------------------------------

StageFn = Callable[[Runtime, Config, argparse.Namespace, dict[str, Any]], None]


def _stage_preflight(
    rt: Runtime, cfg: Config, args: argparse.Namespace, state: dict[str, Any]
) -> None:
    """Stage: preflight (sign in, run suffix, overall timer)."""
    state.update(stage_preflight(rt, cfg, args))


def _stage_registry(
    rt: Runtime, cfg: Config, args: argparse.Namespace, state: dict[str, Any]
) -> None:
    """Stage: idempotent registration (entries, mappings, callback URLs, CPQ target)."""
    ensure_registry(rt, cfg, state)


def _stage_listener(
    rt: Runtime, cfg: Config, args: argparse.Namespace, state: dict[str, Any]
) -> None:
    """Stage: hub listener (``sqs:walking-skeleton-demo``, component=orchestration)."""
    admin = _require_token(state, "admin_token", "admin token")
    hub = ensure_hub_listener(rt, cfg, admin)
    state["hub_listener_id"] = hub.get("id")


def _stage_act1(
    rt: Runtime, cfg: Config, args: argparse.Namespace, state: dict[str, Any]
) -> None:
    """Stage: Act 1 catalog artifacts (spec, draft spec, CFS, pattern, rule)."""
    act1_catalog(rt, cfg, state)


def _stage_template_alignment(
    rt: Runtime, cfg: Config, args: argparse.Namespace, state: dict[str, Any]
) -> None:
    """Stage: align the CPQ template row to the active spec (origin recorded)."""
    spec_id = _require_state_value(state, "spec_id", "active product specification id")
    align_cpq_template(rt, cfg, state, spec_id)


def _stage_act2(
    rt: Runtime, cfg: Config, args: argparse.Namespace, state: dict[str, Any]
) -> None:
    """Stage: Act 2 CPQ intake (main order, duplicate, draft refusal)."""
    order_state = state.get("order_state")
    if not isinstance(order_state, dict):
        order_state = {}
        state["order_state"] = order_state
    act2_intake(rt, cfg, state, order_state)


def _stage_act3(
    rt: Runtime, cfg: Config, args: argparse.Namespace, state: dict[str, Any]
) -> None:
    """Stage: Act 3 main order (jeopardy, fallout, retry, completion)."""
    order_id = _require_state_value(state, "main_order_id", "main order id")
    act3_main_order(rt, cfg, state, order_id)


def _stage_act4(
    rt: Runtime, cfg: Config, args: argparse.Namespace, state: dict[str, Any]
) -> None:
    """Stage: Act 4 project/site/milestone projections."""
    order_id = _require_state_value(state, "main_order_id", "main order id")
    act4_projections(rt, cfg, state, order_id)


def _stage_probe(
    rt: Runtime, cfg: Config, args: argparse.Namespace, state: dict[str, Any]
) -> None:
    """Stage: compensation probe."""
    probe_compensation(rt, cfg, state)


def _stage_dead_letter(
    rt: Runtime, cfg: Config, args: argparse.Namespace, state: dict[str, Any]
) -> None:
    """Stage: dead-letter leg."""
    order_id = _require_state_value(state, "main_order_id", "main order id")
    dead_letter_leg(rt, cfg, state, order_id)


#: Stages run in order by ``main`` (design › Handlers and modules; task 2.5).
STAGES: list[StageFn] = [
    _stage_preflight,
    _stage_registry,
    _stage_listener,
    _stage_act1,
    _stage_template_alignment,
    _stage_act2,
    _stage_act3,
    _stage_act4,
    _stage_probe,
    _stage_dead_letter,
]


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="demo-walking-skeleton.py",
        description=(
            "Walking-skeleton demo for Galaxy 2.0: configures the dev stack through "
            "the delivered management APIs and drives Acts 1-4 plus the dead-letter leg."
        ),
        epilog=(
            "Dependencies: Python standard library only; boto3 and "
            "tests/integration/cognito_auth.py are imported lazily after argument "
            "parsing, so --help and --dry-run work offline.\n\n"
            "Exit codes: 0 every assertion held; 1 an assertion or restore failed "
            "(RESTORE FAILED names the failing call and the runbook command); "
            "2 configuration, prerequisite or overall --timeout error.\n\n"
            "AWS_PROFILE=aws-toolkit, region us-east-2. The script never prints a secret."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--outputs",
        metavar="PATH",
        default=DEFAULT_OUTPUTS,
        help=f"stack outputs JSON (default: {DEFAULT_OUTPUTS})",
    )
    parser.add_argument(
        "--timeout",
        metavar="SECONDS",
        type=float,
        default=480.0,
        help="overall wall-clock budget in seconds (default: 480); exceeded exits 2",
    )
    parser.add_argument(
        "--run-id",
        metavar="RUN_ID",
        default=None,
        help="alphanumeric run suffix for catalog artifacts (default: random 8 hex chars)",
    )
    parser.add_argument(
        "--allow-url",
        action="store_true",
        help=(
            "local self-check only: accept loopback hosts (localhost, 127.0.0.1, [::1]) "
            "over https and without userinfo in place of the execute-api host check; "
            "http, userinfo and non-loopback hosts are still refused"
        ),
    )
    parser.add_argument(
        "--hold-dead-letter",
        action="store_true",
        help=(
            "after seeding the dead-letter message, wait for the operator to confirm "
            "the redrive in the local Studio"
        ),
    )
    parser.add_argument(
        "--hold-timeout",
        metavar="SECONDS",
        type=float,
        default=120.0,
        help="bounded wait for --hold-dead-letter in seconds (default: 120)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help=(
            "print one JSON document of the planned request bodies (summary on stderr) "
            "and exit 0 with zero network calls"
        ),
    )
    return parser


def _print_summary(state: Mapping[str, Any]) -> None:
    """Print the summary: run id, checks counts, run ids and deep links only.

    Uses an explicit allow-list of id/link state keys; tokens, passwords and
    secrets are never in the printed set.
    """
    passed = sum(1 for item in CHECKS if item["ok"])
    failed = len(CHECKS) - passed
    print(
        f"summary: run id {state.get('run_id', '')} — "
        f"checks passed {passed}, failed {failed}",
        flush=True,
    )
    artifact_keys = (
        ("spec", "spec_id"),
        ("draftSpec", "draft_spec_id"),
        ("cfs", "cfs_id"),
        ("pattern", "pattern_id"),
        ("rule", "rule_id"),
        ("listener", "hub_listener_id"),
        ("mainOrder", "main_order_id"),
        ("plan", "plan_id"),
        ("falloutTask", "fallout_task_id"),
        ("probeOrder", "probe_order_id"),
        ("probePlan", "probe_plan_id"),
        ("probeFalloutTask", "probe_fallout_task_id"),
        ("seededMessageId", "seeded_message_id"),
        ("project", "project_id"),
    )
    artifacts = [
        f"{label}={state[key]}"
        for label, key in artifact_keys
        if isinstance(state.get(key), str) and state.get(key)
    ]
    if artifacts:
        print("run artifacts: " + ", ".join(artifacts), flush=True)
    link_keys = (
        ("studio", "studio_order_link"),
        ("portal", "portal_status_link"),
        ("deadLetter", "local_studio_dead_letter_link"),
    )
    links = [
        f"{label}={state[key]}"
        for label, key in link_keys
        if isinstance(state.get(key), str) and state.get(key)
    ]
    if links:
        print("links: " + ", ".join(links), flush=True)


def main(
    argv: Sequence[str] | None = None,
    *,
    runtime: Runtime | None = None,
    config: Config | None = None,
) -> int:
    """Entry point: parse args, run the stages, restore in ``finally``; returns the exit code."""
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else EXIT_BLOCKED
    run_id = args.run_id if args.run_id is not None else uuid.uuid4().hex[:8]
    args.run_id = str(run_id).strip()
    if not re.fullmatch(r"[A-Za-z0-9]+", args.run_id):
        print(
            "configuration error: --run-id must be alphanumeric (A-Z, a-z, 0-9)",
            file=sys.stderr,
            flush=True,
        )
        return EXIT_BLOCKED
    if not math.isfinite(args.timeout) or args.timeout <= 0:
        print(
            "configuration error: --timeout must be a positive number of seconds",
            file=sys.stderr,
            flush=True,
        )
        return EXIT_BLOCKED
    if not math.isfinite(args.hold_timeout) or args.hold_timeout <= 0:
        print(
            "configuration error: --hold-timeout must be a positive number of seconds",
            file=sys.stderr,
            flush=True,
        )
        return EXIT_BLOCKED

    rt = runtime if runtime is not None else Runtime()
    CHECKS.clear()
    state: dict[str, Any] = {"run_id": args.run_id}
    cfg: Config | None = config
    code = EXIT_OK
    try:
        if cfg is None:
            outputs = load_outputs(args.outputs)
            cfg = load_config(outputs, args.allow_url)
        if args.dry_run:
            document = build_dry_run_document(cfg, args)
            print(json.dumps(document, indent=2, sort_keys=True), flush=True)
            _print_dry_run_summary(document)
            return EXIT_OK
        state["deadline"] = rt.monotonic() + float(args.timeout)
        state["allow_url"] = bool(args.allow_url)
        state["hold_dead_letter"] = bool(args.hold_dead_letter)
        state["hold_timeout"] = float(args.hold_timeout)
        ensure_budget(rt, state)
        for stage in STAGES:
            stage(rt, cfg, args, state)
            ensure_budget(rt, state)
    except DemoBlocked as exc:
        print(f"BLOCKED  — {exc}", flush=True)
        code = EXIT_BLOCKED
    except DemoFailed as exc:
        print(f"FAILED  — {exc}", flush=True)
        code = EXIT_FAILED
    finally:
        if cfg is not None and not args.dry_run:
            restore_failures = restore_all(rt, cfg, state)
            if restore_failures:
                failures = state.get("restore_failures") or []
                named = "; ".join(
                    f"{item.get('call', 'unknown')} "
                    f"(runbook: {item.get('runbook', RESTORE_RUNBOOK)})"
                    for item in failures
                    if isinstance(item, Mapping)
                )
                print(
                    f"RESTORE FAILED  —  {restore_failures} restore call(s) failed"
                    + (f": {named}" if named else "")
                    + f"; see {RESTORE_RUNBOOK}",
                    flush=True,
                )
                code = EXIT_FAILED
    if cfg is not None and not args.dry_run:
        _print_summary(state)
    return code


if __name__ == "__main__":
    sys.exit(main())

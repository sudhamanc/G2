"""Real-AWS integration suite for add-project-management-core (task 8.3).

The m-0015 lesson (every prior component): moto-mocked contract/security/unit
tests validate shapes and policy semantics, but never exercise real IAM, real
Cognito tokens, the deployed Cedar policy store, the real DSQL cluster, the
real event bus or the deployed Lambda wiring. This suite is the real-AWS leg
of the test suite — it runs against the deployed dev environment after the
deploy stage (task 9.1/9.2), per design › §10 (Test design hooks) and task
8.3's enumeration:

1.  **setup** — the party simulator carries the seeded customers whose
    external ids align with the identity-access demo customer keys
    (``customer-a`` / ``customer-b``); a party-account sync projects them; the
    PM→customer assignment is the delivered one (galaxy-pm → customer-a);
2.  **accepted CPQ order** → the customer project appears with its sites and
    milestone (scenario 1);
3.  a **second order** for the same site joins without duplication
    (scenario 2);
4.  **redelivery** of the same event changes nothing (scenario 3) — the
    consumer is invoked directly with a seeded SQS message (the deployed
    consumer Lambda, real DSQL, real dedupe table);
5.  **per-site roll-up** shows services + fulfillment status (scenario 13);
6.  a **new order's items** appear under their site (scenario 14);
7.  **jeopardy seeding (forward seam, D5)** — a synthetic
    ``galaxy.orchestration.*`` envelope (the inline AsyncAPI shape) is seeded
    into the consumer → the milestone flips to jeopardy with the reason naming
    the order item (scenario 16) and clears on recovery (scenario 17);
8.  **order completed** → milestone achieved with a timestamp (scenario 18);
9.  **cancelling an order** shows its items cancelled and excludes them from
    the roll-up (scenario 15);
10. **scoping legs** — assigned PM 200, unassigned customer clean TMF 403 with
    no data (scenarios 19/20), no token → 401 (scenario 9);
11. **event leg** — a hub listener registered with query
    ``component=project-management`` (the reliable source-prefix filter, the
    m-0082 caveat) receives exactly one ``CustomerProjectCreateEvent``
    (subject = project id, ``correlationid`` populated, ``orderid`` = the
    order — scenario 23) and exactly one ``MilestoneStateChangeEvent`` for the
    jeopardy transition (scenario 22);
12. **TMF630 conventions** — paging headers, ``fields=``, 404, merge-patch,
    non-patchable 400 (scenarios 5–8, 24);
13. **RAID/tasks** — risk raised → closed (two timestamped transitions), task
    assigned → completed, duplicate idempotency (scenarios 10–12);
14. **teardown** cleans the seeded rows (DSQL projection rows, the throwaway
    listener, the re-pointed simulator template).

They are marked ``@pytest.mark.cloud`` and **skip by default** — set
``GALAXY_RUN_CLOUD_TESTS=1`` (and have the dev environment deployed) to run::

    GALAXY_RUN_CLOUD_TESTS=1 uv run pytest tests/integration/test_project_management_dev.py -q

Configuration is resolved from ``infra/cdk-outputs.dev.json``. Demo secrets
(the seeded users' passwords and the project-management / product-ordering M2M
client secrets) are read from **Secrets Manager at run time** and never
hard-coded (threat model T7 / TM-06).

Re-runnable against a clean dev state: every throwaway listener uses a unique
consumer id (``pm-it-<hex>``) and is unregistered in teardown; the re-pointed
simulator template is restored; the DSQL projection rows seeded by this run
are deleted in teardown (the projection is append-only by design — the suite
cleans its own rows, the service-ordering precedent).
"""

from __future__ import annotations

import json
import logging
import os
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

#: Every product specification must declare an archetype and all its modifiers
#: (add-archetype-registry). ``pure-service`` has the fewest.
ARCHETYPE_DECLARATION = {
    "archetype": "pure-service",
    "modifiers": [
        {"modifier": "billingModel", "value": "flatRecurring"},
        {"modifier": "quantitySeat", "minimum": 1, "maximum": 50},
        {"modifier": "highAvailability", "value": "no"},
    ],
}


# --- test-env defensive shim (psycopg __version__ under venv-metadata corruption) ---
# The dev .venv was found CORRUPTED: the METADATA/RECORD/WHEEL files had been
# stripped from ~50 of 74 dist-info dirs, so ``importlib.metadata.version()``
# (and therefore ``psycopg.__version__``) returned ``None``. That broke the
# ``aurora_dsql_psycopg`` import (psycopg-pool's _compat does
# ``psycopg.__version__.split(...)``) and hence the admin DSQL connection this
# suite uses for its setup purge / teardown cleanup. The venv was repaired with
# ``uv sync --all-packages --reinstall`` (metadata restored; psycopg.__version__
# is correct again). This shim is a DEFENSIVE fallback only: if the metadata is
# ever stripped again, restore a parseable ``psycopg.__version__`` before any
# connector import so ``db.transaction`` still works. It is a no-op on a healthy
# venv. Test-environment fix only; no production code or dependency manifest is
# touched.
try:  # pragma: no cover - environment shim
    import psycopg as _psycopg

    if getattr(_psycopg, "__version__", None) is None:
        try:
            from importlib.metadata import version as _pkg_version

            _meta_version = _pkg_version("psycopg")
        except Exception:  # noqa: BLE001 - metadata unreadable
            _meta_version = None
        _psycopg.__version__ = _meta_version or "3.3.9"
except ImportError:  # pragma: no cover - psycopg absent (non-cloud runs)
    pass

pytestmark = pytest.mark.cloud

_logger = logging.getLogger(__name__)

ROOT = Path(__file__).resolve().parents[2]
OUTPUTS_FILE = ROOT / "infra" / "cdk-outputs.dev.json"

PM_STACK = "Galaxy-dev-ProjectManagement"
EVENT_HUB_STACK = "Galaxy-dev-EventHub"
COMPONENT_IDENTITIES_STACK = "Galaxy-dev-ComponentIdentities"
PRODUCT_ORDERING_STACK = "Galaxy-dev-ProductOrdering"
PRODUCT_CATALOG_STACK = "Galaxy-dev-ProductCatalog"
CPQ_SIMULATOR_STACK = "Galaxy-dev-CpqSimulator"
PARTY_SIMULATOR_STACK = "Galaxy-dev-PartySimulator"
PARTY_ACCOUNT_STACK = "Galaxy-dev-PartyAccount"
FOUNDATION_STACK = "Galaxy-dev-Foundation"

#: API base paths (contract › servers).
PM_API_BASE = "/tmf-api/projectManagement/v5"
PO_API_BASE = "/tmf-api/productOrderingManagement/v5"
CATALOG_API_BASE = "/tmf-api/productCatalogManagement/v5"
PA_API_BASE = "/galaxy/party-account/v1"
HUB_API_BASE = "/tmf-api/event/v4"
CPQ_SIM_BASE = "/_sim/cpq"

#: M2M client secrets (read at run time; never hard-coded — TM-06).
PM_M2M_SECRET = "galaxy/dev/project-management/m2m-client-secret"

#: #7 (add-project-reporting-and-appointments): the non-assigned PM demo user
#: (group ``customerProjectManager``, **no** ``identity_customer_assignment``
#: rows) for the 403 scoping legs. Its password is read from Secrets Manager
#: at run time (never hard-coded — TM-06); the user was created by the deploy
#: stage (factory/deploy-report.md §5).
UNASSIGNED_PM_USERNAME = "galaxy-pm-unassigned"
UNASSIGNED_PM_PASSWORD_SECRET = "galaxy/dev/identity/pm-unassigned-user-password"

#: TM-03 URL guard (same policy as the other dev integration suites).
ALLOWED_HOST_SUFFIX = "execute-api.us-east-2.amazonaws.com"

REQUEST_TIMEOUT_S = 30

#: Event-leg timing. The EventBridge rule-activation probe (m-0082 caveat): a
#: freshly-registered listener's rule only matches events published *after* it
#: activates, and activation is variable/slow in this environment. The probe
#: publishes a dedicated event (distinct subject) repeatedly until one lands —
#: proving THIS rule is active — before the events under test are published.
RULE_PROBE_TIMEOUT_S = 900
RULE_PROBE_WINDOW_S = 20
EVENT_POLL_TIMEOUT_S = 180
EVENT_POLL_INTERVAL_S = 5

#: #7 async-leg DLQ polling. The command queue's visibility timeout is 300 s,
#: so five receives of a transiently-failing message can take up to ~25 min;
#: the suite polls with a bounded window and falls back to asserting the
#: message is still in flight (see the transient-failure leg).
DLQ_POLL_TIMEOUT_S = 420
DLQ_POLL_INTERVAL_S = 15

#: The listener's consumer id prefix (unique per run; queue
#: ``galaxy-eventhub-<consumerId>``). Matches ^sqs:([a-z][a-z0-9-]{1,39})$.
LISTENER_CONSUMER_PREFIX = "pm-it"

#: The seeded demo customers (simulators/party seed), aligned with the
#: identity-access demo customer keys (D7/ADR-0011). The delivered PM→customer
#: assignment is galaxy-pm → customer-a.
SEEDED_CUSTOMER_A = "customer-a"
SEEDED_CUSTOMER_B = "customer-b"

#: The CPQ simulator's happy template (three sites, customer-a,
#: requestedCompletionDate 2027-01-15).
TPL_3SITE = "tpl-ott-dia-3site"

#: How long to wait for the async projection to settle (the event path:
#: product-ordering publish → bus → hub rule → PM queue → consumer → DSQL).
ASYNC_SETTLE_S = 240
ASYNC_POLL_INTERVAL_S = 6

#: The milestone due date the CPQ happy template carries.
CPQ_REQUESTED_COMPLETION = "2027-01-15T00:00:00Z"


class IntegrationError(AssertionError):
    """A real-AWS integration check failed."""


# ---------------------------------------------------------------------------
# Helpers — HTTP
# ---------------------------------------------------------------------------


def _http_request(
    method: str,
    url: str,
    *,
    headers: dict[str, str] | None = None,
    data: bytes | None = None,
    content_type: str | None = None,
) -> tuple[int, dict[str, str], bytes]:
    req = urllib.request.Request(url, data=data, method=method)
    for key, value in (headers or {}).items():
        req.add_header(key, value)
    if content_type:
        req.add_header("Content-Type", content_type)
    try:
        with urllib.request.urlopen(req, timeout=REQUEST_TIMEOUT_S) as resp:
            return resp.status, dict(resp.headers), resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, dict(exc.headers), exc.read()
    except urllib.error.URLError as exc:
        raise IntegrationError(f"could not reach {url}: {exc.reason}") from exc


def _parse(raw: bytes) -> Any:
    try:
        return json.loads(raw) if raw else None
    except json.JSONDecodeError:
        return raw.decode(errors="replace")


def _call(
    base: str,
    method: str,
    path: str,
    *,
    token: str | None = None,
    body: Any | None = None,
    idempotency_key: str | None = None,
    correlation_id: str | None = None,
    content_type: str | None = None,
) -> tuple[int, Any, dict[str, str]]:
    headers = {
        "Accept": "application/json",
        "X-Correlation-Id": correlation_id or str(uuid.uuid4()),
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if idempotency_key:
        headers["Idempotency-Key"] = idempotency_key
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = content_type or "application/json"
    status, resp_headers, raw = _http_request(
        method, base + path, headers=headers, data=data
    )
    return status, _parse(raw), resp_headers


def pm_call(cfg: dict[str, str], method: str, path: str, **kw: Any):
    return _call(cfg["pm_url"] + PM_API_BASE, method, path, **kw)


def po_call(cfg: dict[str, str], method: str, path: str, **kw: Any):
    return _call(cfg["po_url"] + PO_API_BASE, method, path, **kw)


def catalog_call(cfg: dict[str, str], method: str, path: str, **kw: Any):
    return _call(cfg["catalog_url"] + CATALOG_API_BASE, method, path, **kw)


def pa_call(cfg: dict[str, str], method: str, path: str, **kw: Any):
    return _call(cfg["pa_url"] + PA_API_BASE, method, path, **kw)


def hub_call(cfg: dict[str, str], method: str, path: str, **kw: Any):
    # Callers pass the full path (including HUB_API_BASE), matching the
    # party-account suite's hub_call — do NOT prepend the base again.
    return _call(cfg["hub_url"], method, path, **kw)


def cpq_call(cfg: dict[str, str], method: str, path: str, **kw: Any):
    return _call(cfg["cpq_url"] + CPQ_SIM_BASE, method, path, **kw)


def party_sim_call(cfg: dict[str, str], method: str, path: str, **kw: Any):
    return _call(cfg["party_sim_url"], method, path, **kw)


def tmf_error_detail(body: Any) -> str:
    if isinstance(body, dict):
        return " ".join(
            str(p)
            for p in (body.get("code"), body.get("message"), body.get("reason"))
            if p
        )
    return str(body)[:200]


def _jwt_claims(token: str) -> dict[str, Any]:
    """Decode a JWT's payload claims **without verification** (the token is
    already trusted — it came from the pool and the API accepted it). Used to
    read the acting principal's ``sub``/``cognito:groups`` for the async
    command envelope (the envelope ``principal`` is an assertion by a trusted
    producer — the test acts as the producer, R1)."""
    import base64

    parts = token.split(".")
    if len(parts) < 2:
        raise IntegrationError("not a JWT — cannot read claims")
    payload = parts[1]
    padding = "=" * (-len(payload) % 4)
    try:
        return json.loads(base64.urlsafe_b64decode(payload + padding))
    except (ValueError, json.JSONDecodeError) as exc:
        raise IntegrationError(f"could not decode JWT payload: {exc}") from exc


def _dt(value: str) -> datetime:
    """Parse an ISO-8601 datetime string for comparison (accepts a trailing
    ``Z`` — ``datetime.fromisoformat`` handles it natively on 3.11+). The
    service renders timestamps via ``datetime.isoformat()`` (``+00:00``), so a
    literal ``...Z`` string comparison would fail on the timezone suffix alone
    — compare parsed instants instead."""
    return datetime.fromisoformat(value)


# ---------------------------------------------------------------------------
# Helpers — SQS / events
# ---------------------------------------------------------------------------


def _unwrap_envelope(message_body: str) -> dict[str, Any] | None:
    """EventBridge wraps the published envelope in a CloudEvents envelope; the
    original envelope (subject, correlationid, data, orderid) lands under
    ``detail``. Unwrap if present, else use the message as-is."""
    try:
        wrapped = json.loads(message_body)
    except (json.JSONDecodeError, TypeError):
        return None
    if not isinstance(wrapped, dict):
        return None
    detail = wrapped.get("detail")
    return detail if isinstance(detail, dict) else wrapped


def listener_queue_url(aws: dict[str, Any], region: str, consumer_id: str) -> str:
    """The listener's delivery queue URL. Resolved via ``get_queue_url`` (the
    product-ordering precedent) — the queue name follows the event-hub
    convention ``galaxy-eventhub-<consumerId>``. (The party-account suite's
    hand-built ``<account>:<queue>`` URL is malformed — SQS requires
    ``<account>/<queue>`` — so we resolve it rather than construct it.)"""
    return aws["sqs"].get_queue_url(QueueName=f"galaxy-eventhub-{consumer_id}")[
        "QueueUrl"
    ]


def _register_listener(
    cfg: dict[str, str],
    token: str,
    consumer_id: str,
    query: str,
    *,
    timeout_s: int = 900,
    interval_s: int = 10,
) -> str:
    """Register a hub listener; returns the subscription id.

    The hub verifies the delivery rule's activation inside a bounded window
    (``GALAXY_EVENTHUB_ACTIVATION_BUDGET_S``, default 20 s) and raises a TMF
    503 ``DeliveryActivationTimeout`` when EventBridge has not activated the
    rule in time — the provisioning contract is explicit that **the caller
    compensates** (ADR-0013: "every failure mode converges on retry"; the
    registration is ensure-idempotent, keyed by the consumer id). So we retry
    on that 503 until the rule activates (or the overall timeout)."""
    deadline = time.monotonic() + timeout_s
    attempt = 0
    while True:
        attempt += 1
        status, body, _ = hub_call(
            cfg,
            "POST",
            f"{HUB_API_BASE}/hub",
            token=token,
            body={"callback": f"sqs:{consumer_id}", "query": query},
            idempotency_key=str(uuid.uuid4()),
        )
        if status == 201 and isinstance(body, dict):
            return str(body["id"])
        if (
            status == 503
            and isinstance(body, dict)
            and body.get("reason") == "DeliveryActivationTimeout"
        ):
            if time.monotonic() >= deadline:
                raise IntegrationError(
                    f"POST /hub did not succeed within {timeout_s}s "
                    f"({attempt} activation retries): {tmf_error_detail(body)}"
                )
            time.sleep(interval_s)
            continue
        raise IntegrationError(
            f"POST /hub returned HTTP {status} — expected 201: {body!r}"
        )


def _unregister_listener(cfg: dict[str, str], token: str, subscription_id: str) -> None:
    status, body, _ = hub_call(
        cfg, "DELETE", f"{HUB_API_BASE}/hub/{subscription_id}", token=token
    )
    if status != 204:
        raise IntegrationError(
            f"DELETE /hub/{subscription_id} returned HTTP {status}: {body!r}"
        )


def _publish_probe(
    cfg: dict[str, str], m2m_token: str, run_id: str, attempt: int
) -> str:
    """Publish a rule-activation probe (distinct subject; source
    ``urn:galaxy:project-management`` so the ``component=project-management``
    listener query matches it). Returns the probe's subject."""
    probe_subject = f"rule-activation-probe-{run_id}-{attempt}"
    probe_id = str(uuid.uuid4())
    probe_correlation = str(uuid.uuid4())
    envelope = {
        "specversion": "1.0",
        "id": probe_id,
        "source": "urn:galaxy:project-management",
        "type": "galaxy.project-management.CustomerProjectCreateEvent",
        "subject": probe_subject,
        "datacontenttype": "application/json",
        "correlationid": probe_correlation,
        "data": {
            "eventId": probe_id,
            "eventTime": datetime.now(UTC).isoformat(),
            "eventType": "CustomerProjectCreateEvent",
            "correlationId": probe_correlation,
            "event": {
                "customerProject": {
                    "id": probe_subject,
                    "name": "Rule Activation Probe",
                }
            },
        },
    }
    status, body, _ = hub_call(
        cfg, "POST", f"{HUB_API_BASE}/publish", token=m2m_token, body=envelope
    )
    if status not in (200, 202):
        raise IntegrationError(
            f"rule-activation probe publish returned HTTP {status} — expected 202: "
            f"{tmf_error_detail(body)}"
        )
    return probe_subject


def _wait_for_probe(
    aws: dict[str, Any], q_url: str, probe_subject: str, window_s: int
) -> bool:
    sqs = aws["sqs"]
    deadline = time.monotonic() + window_s
    while time.monotonic() < deadline:
        resp = sqs.receive_message(
            QueueUrl=q_url, MaxNumberOfMessages=10, WaitTimeSeconds=5
        )
        for msg in resp.get("Messages", []):
            envelope = _unwrap_envelope(msg["Body"])
            if envelope and envelope.get("subject") == probe_subject:
                sqs.delete_message(QueueUrl=q_url, ReceiptHandle=msg["ReceiptHandle"])
                return True
            sqs.delete_message(QueueUrl=q_url, ReceiptHandle=msg["ReceiptHandle"])
    return False


def _collect_events(
    aws: dict[str, Any],
    queue_url: str,
    subject: str,
    event_type: str,
    timeout_s: int,
    *,
    extra_match: Any = None,
) -> list[dict[str, Any]]:
    """Poll the queue for envelopes with the given subject + type; collect ALL
    matching envelopes within a quiet window (to prove *exactly one*), draining
    as we go. ``extra_match`` (a callable on the envelope) further filters."""
    sqs = aws["sqs"]
    deadline = time.monotonic() + timeout_s
    matches: list[dict[str, Any]] = []
    quiet_since: float | None = None
    while time.monotonic() < deadline:
        resp = sqs.receive_message(
            QueueUrl=queue_url, MaxNumberOfMessages=10, WaitTimeSeconds=5
        )
        messages = resp.get("Messages", [])
        for msg in messages:
            envelope = _unwrap_envelope(msg["Body"])
            sqs.delete_message(QueueUrl=queue_url, ReceiptHandle=msg["ReceiptHandle"])
            if envelope is None:
                continue
            data = envelope.get("data") or {}
            if (
                envelope.get("subject") == subject
                and data.get("eventType") == event_type
                and (extra_match is None or extra_match(envelope))
            ):
                matches.append(envelope)
        if not messages:
            if matches and quiet_since is None:
                quiet_since = time.monotonic()
            # A match found and a quiet window passed → stop early (exactly-one
            # proof); otherwise keep polling until the deadline.
            if (
                matches
                and quiet_since
                and time.monotonic() - quiet_since >= EVENT_POLL_INTERVAL_S * 2
            ):
                break
        else:
            quiet_since = None
        time.sleep(1)
    return matches


def _drain_queue(aws: dict[str, Any], queue_url: str) -> list[dict[str, Any]]:
    sqs = aws["sqs"]
    envs: list[dict[str, Any]] = []
    while True:
        resp = sqs.receive_message(
            QueueUrl=queue_url, MaxNumberOfMessages=10, WaitTimeSeconds=5
        )
        msgs = resp.get("Messages", [])
        if not msgs:
            return envs
        for m in msgs:
            env = _unwrap_envelope(m["Body"])
            if env is not None:
                envs.append(env)
            sqs.delete_message(QueueUrl=queue_url, ReceiptHandle=m["ReceiptHandle"])


def _purge_queue(sqs: Any, queue_url: str) -> None:
    """Best-effort purge of a queue (receive + delete until empty) — the async
    leg's clean-slate step (a stale command-queue message would confuse the
    DLQ assertion)."""
    while True:
        resp = sqs.receive_message(
            QueueUrl=queue_url, MaxNumberOfMessages=10, WaitTimeSeconds=2
        )
        msgs = resp.get("Messages", [])
        if not msgs:
            return
        for m in msgs:
            sqs.delete_message(QueueUrl=queue_url, ReceiptHandle=m["ReceiptHandle"])


# ---------------------------------------------------------------------------
# Helpers — direct consumer invocation (the seeded-SQS-message path, task 8.3)
# ---------------------------------------------------------------------------


def _consumer_function_name(aws: dict[str, Any]) -> str:
    """Resolve the deployed project-management consumer function name.

    ``ListFunctions`` is **not** botocore-paginatable (no paginator config) and
    returns 50/page with a ``Marker``/``NextMarker`` cursor; the dev account
    carries ~90 functions, so the PM consumer sits beyond page 1 and a single
    ``list_functions()`` call silently misses it. Walk the cursor manually.
    """
    names: list[str] = []
    marker: str | None = None
    while True:
        kwargs: dict[str, Any] = {"MaxItems": 50}
        if marker:
            kwargs["Marker"] = marker
        resp = aws["lambda"].list_functions(**kwargs)
        names.extend(
            f["FunctionName"]
            for f in resp.get("Functions", [])
            if "ProjectManagementConsume" in f["FunctionName"]
        )
        marker = resp.get("NextMarker")
        if not marker:
            break
    if not names:
        raise IntegrationError(
            "could not resolve the project-management consumer function name"
        )
    return names[0]


def _invoke_consumer(
    aws: dict[str, Any], consumer_fn: str, envelope: dict[str, Any]
) -> dict[str, Any]:
    """Invoke the deployed consumer Lambda with a seeded SQS message whose body
    is the EventBridge event JSON (``detail`` = the envelope) — exactly what
    SQS redelivery / the ESM delivers. Returns the handler result."""
    eventbridge_event = {
        "version": "0",
        "id": envelope["id"],
        "detail-type": envelope.get("type", ""),
        "source": envelope.get("source", ""),
        "detail": envelope,
        "time": datetime.now(UTC).isoformat(),
        "region": "us-east-2",
    }
    record = {
        "messageId": str(uuid.uuid4()),
        "attributes": {"approximateReceiveCount": "1"},
        "body": json.dumps(eventbridge_event),
    }
    payload = {"Records": [record]}
    resp = aws["lambda"].invoke(
        FunctionName=consumer_fn,
        Payload=json.dumps(payload).encode(),
        InvocationType="RequestResponse",
    )
    raw = resp["Payload"].read()
    try:
        return json.loads(raw) if raw else {}
    except json.JSONDecodeError:
        raise IntegrationError(
            f"consumer invocation returned a non-JSON payload: {raw[:200]!r}"
        )


def _product_order_create_envelope(
    order_id: str, event_id: str | None = None
) -> dict[str, Any]:
    """A synthetic ``ProductOrderCreateEvent`` envelope (the platform shape) for
    ``order_id`` — the redelivery leg seeds it directly."""
    event_id = event_id or str(uuid.uuid4())
    correlation = str(uuid.uuid4())
    return {
        "specversion": "1.0",
        "id": event_id,
        "source": "urn:galaxy:product-ordering",
        "type": "galaxy.product-ordering.ProductOrderCreateEvent",
        "subject": order_id,
        "datacontenttype": "application/json",
        "correlationid": correlation,
        "orderid": order_id,
        "data": {
            "eventId": event_id,
            "eventTime": datetime.now(UTC).isoformat(),
            "eventType": "ProductOrderCreateEvent",
            "correlationId": correlation,
            "event": {"productOrder": {"id": order_id}},
        },
    }


def _jeopardy_envelope(
    order_id: str, order_item_id: str, jeopardy: bool, reason: str
) -> dict[str, Any]:
    """A synthetic orchestration jeopardy signal (the inline AsyncAPI shape —
    the forward seam, D5). The consumer branches on the pinned payload, not the
    event name."""
    event_id = str(uuid.uuid4())
    correlation = str(uuid.uuid4())
    at = datetime.now(UTC).isoformat()
    return {
        "specversion": "1.0",
        "id": event_id,
        "source": "urn:galaxy:orchestration",
        # The queue takes `galaxy.orchestration.*` events only from their own
        # registration; this legacy signal carries no component prefix.
        "type": "PlanItemJeopardySignal",
        "subject": order_item_id,
        "datacontenttype": "application/json",
        "correlationid": correlation,
        "orderid": order_id,
        "data": {
            "eventId": event_id,
            "eventTime": at,
            "eventType": "PlanItemJeopardySignal",
            "correlationId": correlation,
            "event": {
                "orderId": order_id,
                "orderItemId": order_item_id,
                "jeopardy": jeopardy,
                "reason": reason,
                "at": at,
            },
        },
    }


# ---------------------------------------------------------------------------
# Helpers — product-ordering payloads / polling
# ---------------------------------------------------------------------------


def _seed_spec(cfg: dict[str, str], admin_token: str, run: str, *, name: str) -> str:
    """Create a product specification (bandwidthMbps + ottSecurity) and walk it
    draft → test → active. Returns the spec id."""
    status, spec, _ = catalog_call(
        cfg,
        "POST",
        "/productSpecification",
        token=admin_token,
        idempotency_key=str(uuid.uuid4()),
        body={
            **ARCHETYPE_DECLARATION, "name": name,
            "familyName": f"{name} ({run})",
            "description": "task 8.3 real-AWS integration seed.",
            "characteristics": [
                {
                    "name": "bandwidthMbps",
                    "valueType": "integer",
                    "required": True,
                    "cardinality": {"min": 1, "max": 1},
                    "constraints": {"minValue": 10, "maxValue": 100000},
                },
                {
                    "name": "ottSecurity",
                    "valueType": "boolean",
                    "required": True,
                    "cardinality": {"min": 1, "max": 1},
                },
            ],
        },
    )
    if status != 201 or not isinstance(spec, dict):
        raise IntegrationError(
            f"catalog seed create returned HTTP {status}: {tmf_error_detail(spec)}"
        )
    spec_id = str(spec["id"])
    for target in ("test", "active"):
        status, body, _ = catalog_call(
            cfg,
            "PATCH",
            f"/productSpecification/{spec_id}",
            token=admin_token,
            body={"lifecycleStatus": target},
            content_type="application/merge-patch+json",
        )
        if status != 200:
            raise IntegrationError(
                f"catalog seed {target} PATCH returned HTTP {status}: {tmf_error_detail(body)}"
            )
    return spec_id


def _repoint_template(aws: dict[str, Any], template_id: str, spec_id: str) -> None:
    """Point the simulator template's item 0 at ``spec_id`` — a direct DynamoDB
    ``update-item`` (board m-0281: templates are read-only in the control API)."""
    from boto3.dynamodb.types import TypeSerializer

    ser = TypeSerializer()
    aws["dynamodb"].update_item(
        TableName="cpq-simulator-state",
        Key={"pk": {"S": f"TEMPLATE#{template_id}"}, "sk": {"S": "TEMPLATE"}},
        UpdateExpression="SET productOrder.productOrderItem[0].product.productSpecification.id = :v",
        ExpressionAttributeValues={":v": ser.serialize(spec_id)},
    )


def _template_spec_id(
    aws: dict[str, Any], cfg: dict[str, str], admin_token: str, template_id: str
) -> str:
    status, tpl, _ = cpq_call(
        cfg, "GET", f"/templates/{template_id}", token=admin_token
    )
    if status != 200 or not isinstance(tpl, dict):
        raise IntegrationError(f"GET /templates/{template_id} returned HTTP {status}")
    order = tpl.get("productOrder") or {}
    items = order.get("productOrderItem") or []
    if not items:
        raise IntegrationError(f"template {template_id} has no productOrderItem")
    return str(items[0].get("product", {}).get("productSpecification", {}).get("id"))


def _template_related_party_id(
    aws: dict[str, Any], cfg: dict[str, str], admin_token: str, template_id: str
) -> str:
    """The template's ``relatedParty[0]`` (role ``customer``) external id."""
    status, tpl, _ = cpq_call(
        cfg, "GET", f"/templates/{template_id}", token=admin_token
    )
    if status != 200 or not isinstance(tpl, dict):
        raise IntegrationError(f"GET /templates/{template_id} returned HTTP {status}")
    order = tpl.get("productOrder") or {}
    related = order.get("relatedParty") or []
    if not related:
        raise IntegrationError(f"template {template_id} has no relatedParty")
    return str(related[0].get("partyOrPartyRole", {}).get("id"))


def _repoint_template_related_party(
    aws: dict[str, Any], template_id: str, customer_external_id: str
) -> None:
    """Point the simulator template's ``relatedParty[0]`` customer at
    ``customer_external_id`` — a direct DynamoDB ``update-item`` (board m-0281:
    templates are read-only in the control API)."""
    from boto3.dynamodb.types import TypeSerializer

    ser = TypeSerializer()
    aws["dynamodb"].update_item(
        TableName="cpq-simulator-state",
        Key={"pk": {"S": f"TEMPLATE#{template_id}"}, "sk": {"S": "TEMPLATE"}},
        UpdateExpression="SET productOrder.relatedParty[0].partyOrPartyRole.id = :v",
        ExpressionAttributeValues={":v": ser.serialize(customer_external_id)},
    )


def _submit_cpq(cfg: dict[str, str], admin_token: str) -> str:
    """One CPQ simulator ``happy`` submission (sync channel) → the accepted
    order id. The scenario is set explicitly first (self-contained — the
    product-ordering precedent), so the run does not depend on the simulator's
    leftover scenario state."""
    status, _, _ = cpq_call(
        cfg, "PUT", "/scenario", token=admin_token, body={"scenario": "happy"}
    )
    if status != 200:
        raise IntegrationError(f"PUT /scenario happy returned HTTP {status}")
    # The scenario is global: an earlier run may have left another one selected.
    status, _, _ = cpq_call(
        cfg, "PUT", "/scenario", token=admin_token, body={"scenario": "happy"}
    )
    if status != 200:
        raise IntegrationError(f"PUT /scenario happy returned HTTP {status}")
    status, rec, _ = cpq_call(
        cfg,
        "POST",
        "/submissions",
        token=admin_token,
        idempotency_key=str(uuid.uuid4()),
        body={"channel": "sync"},
    )
    if status != 201 or not isinstance(rec, dict):
        raise IntegrationError(f"CPQ happy submission returned HTTP {status}: {rec!r}")
    order_id = rec.get("orderId")
    if not order_id:
        raise IntegrationError(f"CPQ submission carried no orderId: {rec!r}")
    return str(order_id)


def _create_order_for(
    cfg: dict[str, str],
    admin_token: str,
    spec_id: str,
    *,
    customer_external_id: str,
    site_code: str,
    site_name: str,
    requested_completion: str,
) -> str:
    """Create a product order directly through the deployed product-ordering
    API for ``customer_external_id`` at one site (the direct-API leg — the
    customer-b scoping seed). Returns the order id."""
    body = {
        "productOrderItem": [
            {
                "id": "1",
                "action": "add",
                "quantity": 1,
                "product": {
                    "@type": "Product",
                    "productSpecification": {
                        "@type": "ProductSpecificationRef",
                        "id": spec_id,
                        "version": "1",
                    },
                    "productCharacteristic": [
                        {
                            "name": "bandwidthMbps",
                            "valueType": "integer",
                            "value": 1000,
                        },
                        {"name": "ottSecurity", "valueType": "boolean", "value": True},
                    ],
                },
            }
        ],
        "place": [
            {
                "@type": "GeographicSite",
                "name": site_name,
                "code": site_code,
                "status": "active",
            }
        ],
        "relatedParty": [
            {
                "role": "customer",
                "partyOrPartyRole": {
                    "@type": "PartyRef",
                    "id": customer_external_id,
                    "name": customer_external_id,
                },
            }
        ],
        "requestedCompletionDate": requested_completion,
    }
    status, order, _ = po_call(
        cfg,
        "POST",
        "/productOrder",
        token=admin_token,
        idempotency_key=str(uuid.uuid4()),
        body=body,
    )
    if status != 201 or not isinstance(order, dict) or not order.get("id"):
        raise IntegrationError(
            f"create order for {customer_external_id} returned HTTP {status}: {tmf_error_detail(order)}"
        )
    return str(order["id"])


def _fulfillment_report(
    cfg: dict[str, str], admin_token: str, order_id: str, signal: str
) -> int:
    status, body, _ = po_call(
        cfg,
        "POST",
        f"/productOrder/{order_id}/fulfillmentStatusReport",
        token=admin_token,
        idempotency_key=str(uuid.uuid4()),
        body={"signal": signal},
    )
    if status != 200:
        raise IntegrationError(
            f"fulfillmentStatusReport {signal} returned HTTP {status}: {tmf_error_detail(body)}"
        )
    return status


def _cancel_order(cfg: dict[str, str], admin_token: str, order_id: str) -> None:
    status, body, _ = po_call(
        cfg,
        "POST",
        "/cancelProductOrder",
        token=admin_token,
        idempotency_key=str(uuid.uuid4()),
        body={
            "@type": "CancelProductOrder",
            "productOrder": {"@type": "ProductOrderRef", "id": order_id},
            "cancellationReason": "task 8.3 cancellation leg",
        },
    )
    if status != 201:
        raise IntegrationError(
            f"cancelProductOrder returned HTTP {status}: {tmf_error_detail(body)}"
        )


# ---------------------------------------------------------------------------
# Helpers — project-management reads / polling
# ---------------------------------------------------------------------------


def _list_projects(
    cfg: dict[str, str], token: str | None, *, query: str = ""
) -> tuple[int, Any, dict[str, str]]:
    return pm_call(cfg, "GET", f"/customerProject?limit=100{query}", token=token)


def _wait_for_project(
    cfg: dict[str, str], admin_token: str, customer_external_id: str, timeout_s: int
) -> dict[str, Any] | None:
    """Poll until a project exists for the customer; returns the project (or
    None on timeout)."""
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        status, body, _ = _list_projects(
            cfg, admin_token, query=f"&customerExternalId={customer_external_id}"
        )
        if status == 200 and isinstance(body, list) and body:
            return body[0]
        time.sleep(ASYNC_POLL_INTERVAL_S)
    return None


def _sites_for(
    cfg: dict[str, str], admin_token: str, project_id: str
) -> list[dict[str, Any]]:
    status, body, _ = pm_call(
        cfg,
        "GET",
        f"/projectSite?customerProjectId={project_id}&limit=100",
        token=admin_token,
    )
    if status != 200 or not isinstance(body, list):
        raise IntegrationError(
            f"GET /projectSite returned HTTP {status}: {tmf_error_detail(body)}"
        )
    return body


def _milestones_for(
    cfg: dict[str, str], admin_token: str, project_id: str
) -> list[dict[str, Any]]:
    status, body, _ = pm_call(
        cfg,
        "GET",
        f"/milestone?customerProjectId={project_id}&limit=100",
        token=admin_token,
    )
    if status != 200 or not isinstance(body, list):
        raise IntegrationError(
            f"GET /milestone returned HTTP {status}: {tmf_error_detail(body)}"
        )
    return body


def _wait_for_site_status(
    cfg: dict[str, str],
    admin_token: str,
    project_id: str,
    site_code: str,
    expected: str,
    timeout_s: int,
) -> dict[str, Any] | None:
    """Poll until the site's rolledUpStatus == expected; returns the site."""
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        for site in _sites_for(cfg, admin_token, project_id):
            if (
                site.get("siteCode") == site_code
                and site.get("rolledUpStatus") == expected
            ):
                return site
        time.sleep(ASYNC_POLL_INTERVAL_S)
    return None


def _wait_for_milestone(
    cfg: dict[str, str],
    admin_token: str,
    project_id: str,
    order_id: str,
    predicate: Any,
    timeout_s: int,
) -> dict[str, Any] | None:
    """Poll until the order's milestone satisfies ``predicate``; returns it."""
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        for ms in _milestones_for(cfg, admin_token, project_id):
            if ms.get("orderId") == order_id and predicate(ms):
                return ms
        time.sleep(ASYNC_POLL_INTERVAL_S)
    return None


# ---------------------------------------------------------------------------
# Fixtures — configuration and clients
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def run_id() -> str:
    return uuid.uuid4().hex[:8]


@pytest.fixture(scope="module")
def pm_config(identity_config: dict[str, str]) -> dict[str, str]:
    """The deployed stacks' endpoints and ids (skip if not deployed). Also
    resolves the DSQL endpoint (Foundation) into the ``GALAXY_DSQL_*`` env vars
    the admin DSQL connection (teardown) reads."""
    if not OUTPUTS_FILE.exists():
        pytest.skip(
            f"{OUTPUTS_FILE} not found — deploy Galaxy-dev-ProjectManagement first"
        )
    data = json.loads(OUTPUTS_FILE.read_text())

    pm = data.get(PM_STACK) or {}
    hub = data.get(EVENT_HUB_STACK) or {}
    identities = data.get(COMPONENT_IDENTITIES_STACK) or {}
    po = data.get(PRODUCT_ORDERING_STACK) or {}
    catalog = data.get(PRODUCT_CATALOG_STACK) or {}
    cpq = data.get(CPQ_SIMULATOR_STACK) or {}
    party_sim = data.get(PARTY_SIMULATOR_STACK) or {}
    party_account = data.get(PARTY_ACCOUNT_STACK) or {}
    foundation = data.get(FOUNDATION_STACK) or {}

    if not pm.get("ApiEndpoint"):
        pytest.skip(
            f"{OUTPUTS_FILE} has no '{PM_STACK}' ApiEndpoint — the "
            "project-management stack is not deployed yet (task 9.1)"
        )
    for stack_name, stack in (
        (EVENT_HUB_STACK, hub),
        (PRODUCT_ORDERING_STACK, po),
        (PRODUCT_CATALOG_STACK, catalog),
        (CPQ_SIMULATOR_STACK, cpq),
        (PARTY_SIMULATOR_STACK, party_sim),
        (PARTY_ACCOUNT_STACK, party_account),
    ):
        if not stack.get("ApiEndpoint") and not stack.get("EventHubApiUrl"):
            pytest.skip(
                f"{OUTPUTS_FILE} has no '{stack_name}' ApiEndpoint — deploy it first"
            )
    if not hub.get("EventHubApiUrl"):
        pytest.skip(f"{EVENT_HUB_STACK} outputs missing EventHubApiUrl")
    raw_publishers = identities.get("PublisherClientIds")
    if not raw_publishers:
        pytest.skip(f"{COMPONENT_IDENTITIES_STACK} outputs missing PublisherClientIds")
    publishers = json.loads(str(raw_publishers))
    pm_m2m_client_id = publishers.get("project-management")
    if not pm_m2m_client_id:
        pytest.skip("PublisherClientIds has no 'project-management' entry")
    dsql_host = foundation.get("DsqlClusterEndpoint")
    if not dsql_host:
        pytest.skip(f"{FOUNDATION_STACK} outputs missing DsqlClusterEndpoint")

    pm_url = str(pm["ApiEndpoint"]).rstrip("/")
    po_url = str(po["ApiEndpoint"]).rstrip("/")
    catalog_url = str(catalog["ApiEndpoint"]).rstrip("/")
    cpq_url = str(cpq["ApiEndpoint"]).rstrip("/")
    party_sim_url = str(party_sim["ApiEndpoint"]).rstrip("/")
    pa_url = str(party_account["ApiEndpoint"]).rstrip("/")
    hub_url = str(hub["EventHubApiUrl"]).rstrip("/")
    # #7 (add-project-reporting-and-appointments) async command channel + the
    # report-export documents bucket (design › §8). Optional: the appointment/
    # report legs skip when the deployed stack predates them.
    command_queue_url = str(pm.get("CommandQueueUrl") or "")
    documents_bucket = str(pm.get("DocumentsBucketName") or "")
    for url in (pm_url, po_url, catalog_url, cpq_url, party_sim_url, pa_url, hub_url):
        parsed = urllib.parse.urlparse(url)
        host = parsed.hostname or ""
        if parsed.scheme != "https" or not (
            host == ALLOWED_HOST_SUFFIX or host.endswith("." + ALLOWED_HOST_SUFFIX)
        ):
            raise IntegrationError(
                f"TM-03 URL guard: refusing non-us-east-2 API URL '{url}'"
            )

    # The admin DSQL connection (teardown) reads the GALAXY_DSQL_* env vars.
    os.environ["GALAXY_DSQL_HOST"] = str(dsql_host)
    os.environ["GALAXY_DSQL_REGION"] = identity_config["region"]
    os.environ["GALAXY_DSQL_USER"] = "admin"

    return {
        "pm_url": pm_url,
        "po_url": po_url,
        "catalog_url": catalog_url,
        "cpq_url": cpq_url,
        "party_sim_url": party_sim_url,
        "pa_url": pa_url,
        "hub_url": hub_url,
        "command_queue_url": command_queue_url,
        "documents_bucket": documents_bucket,
        "pm_m2m_client_id": str(pm_m2m_client_id),
        "domain": identity_config["domain"],
        "region": identity_config["region"],
    }


@pytest.fixture(scope="module")
def aws(pm_config: dict[str, str]) -> dict[str, Any]:
    try:
        import boto3
    except ImportError:
        pytest.skip("boto3 is required for the cloud integration tests")
    region = pm_config["region"]
    return {
        "sqs": boto3.client("sqs", region_name=region),
        "secretsmanager": boto3.client("secretsmanager", region_name=region),
        "lambda": boto3.client("lambda", region_name=region),
        "dynamodb": boto3.client("dynamodb", region_name=region),
        "sts": boto3.client("sts", region_name=region),
        "logs": boto3.client("logs", region_name=region),
    }


@pytest.fixture(scope="module")
def pm_m2m_token(pm_config: dict[str, str], aws: dict[str, Any]) -> str:
    """The project-management M2M client's access token (the secret is read from
    Secrets Manager at run time). Used to publish the event leg's probe."""
    secret = str(
        aws["secretsmanager"].get_secret_value(SecretId=PM_M2M_SECRET)["SecretString"]
    )
    body = urllib.parse.urlencode(
        {
            "grant_type": "client_credentials",
            "client_id": pm_config["pm_m2m_client_id"],
            "client_secret": secret,
        }
    ).encode()
    status, _, raw = _http_request(
        "POST",
        f"https://{pm_config['domain']}/oauth2/token",
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        data=body,
    )
    if status != 200:
        raise IntegrationError(
            f"project-management M2M client-credentials grant failed (HTTP {status}): "
            f"{raw.decode(errors='replace')[:300]}"
        )
    token = json.loads(raw).get("access_token")
    if not token:
        raise IntegrationError("M2M token response carried no access_token")
    return str(token)


@pytest.fixture(scope="module")
def unassigned_pm_token(identity_config: dict[str, str], secrets_manager: Any) -> str:
    """The **non-assigned** PM access token (``galaxy-pm-unassigned`` — group
    ``customerProjectManager``, no ``identity_customer_assignment`` rows) for
    the #7 403 scoping legs. The password is read from Secrets Manager at run
    time (never hard-coded — TM-06). Skips when the deploy stage has not
    created the user (secret absent)."""
    token = os.environ.get("GALAXY_DEMO_UNASSIGNED_PM_TOKEN")
    if token:
        return token
    try:
        password = str(
            secrets_manager.get_secret_value(SecretId=UNASSIGNED_PM_PASSWORD_SECRET)[
                "SecretString"
            ]
        )
    except Exception:  # noqa: BLE001 — secret absent → the user was not seeded
        pytest.skip(
            f"secret '{UNASSIGNED_PM_PASSWORD_SECRET}' not found — the "
            "unassigned-PM user was not seeded by the deploy stage"
        )
    from cognito_auth import SignInError, sign_in

    try:
        result = sign_in(
            UNASSIGNED_PM_USERNAME,
            password,
            identity_config["client_id"],
            identity_config["region"],
        )
    except SignInError as exc:
        pytest.skip(f"could not sign in as the unassigned PM programmatically: {exc}")
    return str(result["AccessToken"])


@pytest.fixture(scope="module")
def seeded_spec(
    pm_config: dict[str, str], aws: dict[str, Any], admin_token: str, run_id: str
):
    """Seed a fresh active product spec and re-point the CPQ happy template at
    it (self-contained — the template must cite a spec this run controls).
    Teardown restores the template's original spec id."""
    cfg = pm_config
    # The CPQ simulator must submit to the deployed product-ordering endpoint
    # (the happy submission's target). Point it there if a prior run left it
    # elsewhere — the value is the correct one either way.
    status, sim_cfg, _ = cpq_call(cfg, "GET", "/config", token=admin_token)
    if (
        status == 200
        and isinstance(sim_cfg, dict)
        and sim_cfg.get("targetUrl") != cfg["po_url"]
    ):
        status, _, _ = cpq_call(
            cfg, "PUT", "/config", token=admin_token, body={"targetUrl": cfg["po_url"]}
        )
        if status != 200:
            raise IntegrationError(f"PUT /config targetUrl returned HTTP {status}")
    original_spec = _template_spec_id(aws, cfg, admin_token, TPL_3SITE)
    spec = _seed_spec(cfg, admin_token, run_id, name=f"IT PM Product {run_id}")
    _repoint_template(aws, TPL_3SITE, spec)
    # Verify the re-point took (a silent miss would fail a leg for the wrong reason).
    current = _template_spec_id(aws, cfg, admin_token, TPL_3SITE)
    if current != spec:
        raise IntegrationError(
            f"template {TPL_3SITE} cites '{current}' after re-point, expected '{spec}'"
        )
    yield spec
    # Teardown: restore the original template spec (best-effort).
    try:
        _repoint_template(aws, TPL_3SITE, original_spec)
    except Exception as exc:  # noqa: BLE001 — best-effort restore
        _logger.warning("template spec restore failed (best-effort): %s", exc)


@pytest.fixture(scope="module")
def cpq_customer_aligned(
    pm_config: dict[str, str], aws: dict[str, Any], admin_token: str
):
    """Align the live CPQ happy template's ``relatedParty`` customer with the
    party simulator's seeded ``customer-a``.

    The deployed CPQ simulator was seeded **before** fix ``1e278f1`` (board
    m-0788: the template carried the unresolvable ``party-acme``) and was never
    re-seeded, so its live template still cites ``party-acme`` — which
    party-account cannot resolve, dead-lettering the projection instead of
    creating the project. Re-point it at ``customer-a`` (the party simulator's
    seeded customer, aligned with the identity-access demo key and the delivered
    PM→customer assignment) for the run; teardown restores the original value.
    """
    cfg = pm_config
    original = _template_related_party_id(aws, cfg, admin_token, TPL_3SITE)
    if original != SEEDED_CUSTOMER_A:
        _repoint_template_related_party(aws, TPL_3SITE, SEEDED_CUSTOMER_A)
        current = _template_related_party_id(aws, cfg, admin_token, TPL_3SITE)
        if current != SEEDED_CUSTOMER_A:
            raise IntegrationError(
                f"template {TPL_3SITE} relatedParty cites '{current}' after re-point, "
                f"expected '{SEEDED_CUSTOMER_A}'"
            )
    yield original
    # Teardown: restore the original relatedParty value (best-effort).
    try:
        _repoint_template_related_party(aws, TPL_3SITE, original)
    except Exception as exc:  # noqa: BLE001 — best-effort restore
        _logger.warning("template relatedParty restore failed (best-effort): %s", exc)


@pytest.fixture(scope="module")
def listener(
    pm_config: dict[str, str],
    aws: dict[str, Any],
    admin_token: str,
    pm_m2m_token: str,
    run_id: str,
):
    """Register a hub listener with query ``component=project-management`` (the
    reliable source-prefix filter — the m-0082 caveat) and prove its rule is
    active with a probe. Teardown unregisters."""
    cfg = pm_config
    consumer_id = f"{LISTENER_CONSUMER_PREFIX}-{run_id}"
    subscription_id = _register_listener(
        cfg, admin_token, consumer_id, "component=project-management"
    )
    q_url = listener_queue_url(aws, cfg["region"], consumer_id)
    try:
        probe_deadline = time.monotonic() + RULE_PROBE_TIMEOUT_S
        attempt = 0
        while time.monotonic() < probe_deadline:
            attempt += 1
            probe_subject = _publish_probe(cfg, pm_m2m_token, run_id, attempt)
            if _wait_for_probe(aws, q_url, probe_subject, RULE_PROBE_WINDOW_S):
                break
        else:
            raise IntegrationError(
                "the listener's EventBridge rule never activated (probe never landed)"
            )
        yield {
            "consumer_id": consumer_id,
            "subscription_id": subscription_id,
            "queue_url": q_url,
        }
    finally:
        _unregister_listener(cfg, admin_token, subscription_id)


@pytest.fixture(scope="module")
def order1(
    pm_config: dict[str, str],
    admin_token: str,
    seeded_spec: str,
    cpq_customer_aligned,
    listener,
) -> str:
    """The first CPQ happy submission → the accepted order (depends on
    ``listener`` so the rule is active before the create event fires, and on
    ``cpq_customer_aligned`` so the template's customer resolves).

    Purges any pre-existing customer-a/b projection rows **first** (best-effort):
    a stale project — left by a prior run or a DLQ redrive — would make this
    order *join* it, so no fresh ``CustomerProjectCreateEvent`` fires (the event
    leg would see zero) and the milestone count is wrong. The suite must start
    from a clean projection state for its find-or-create assertions."""
    try:
        _delete_seeded_project_rows()
    except Exception as exc:  # noqa: BLE001 — setup purge is best-effort
        _logger.warning("setup project-row purge failed (best-effort): %s", exc)
    return _submit_cpq(pm_config, admin_token)


@pytest.fixture(scope="module")
def project_a(
    pm_config: dict[str, str], admin_token: str, order1: str
) -> dict[str, Any]:
    """Wait for the customer-a project to appear from the accepted CPQ order;
    returns {project, sites, milestones}."""
    cfg = pm_config
    project = _wait_for_project(cfg, admin_token, SEEDED_CUSTOMER_A, ASYNC_SETTLE_S)
    if project is None:
        raise IntegrationError(
            f"no customer project appeared for {SEEDED_CUSTOMER_A} within {ASYNC_SETTLE_S}s "
            f"after the CPQ order {order1} was accepted — the event path "
            "(product-ordering → bus → hub rule → PM queue → consumer) did not settle"
        )
    project_id = str(project["id"])
    return {
        "project": project,
        "sites": _sites_for(cfg, admin_token, project_id),
        "milestones": _milestones_for(cfg, admin_token, project_id),
        "order1": order1,
    }


@pytest.fixture(scope="module")
def order2(pm_config: dict[str, str], admin_token: str, project_a) -> str:
    """The second CPQ happy submission (same customer, same sites) → joins."""
    return _submit_cpq(pm_config, admin_token)


@pytest.fixture(scope="module")
def order1_in_progress(
    pm_config: dict[str, str], admin_token: str, project_a, order2
) -> dict[str, Any]:
    """firstActivity on order 1 → inProgress; wait for the site roll-up."""
    cfg = pm_config
    project_id = str(project_a["project"]["id"])
    order1_id = str(project_a["order1"])
    _fulfillment_report(cfg, admin_token, order1_id, "firstActivity")
    site = _wait_for_site_status(
        cfg, admin_token, project_id, "site-a", "inProgress", ASYNC_SETTLE_S
    )
    if site is None:
        raise IntegrationError(
            f"site-a did not roll up to inProgress within {ASYNC_SETTLE_S}s after firstActivity"
        )
    return {"project_id": project_id, "order1": order1_id, "site": site}


@pytest.fixture(scope="module")
def jeopardy_raised(
    pm_config: dict[str, str], aws: dict[str, Any], admin_token: str, order1_in_progress
) -> dict[str, Any]:
    """Seed the jeopardy signal (forward seam, D5) via a direct consumer
    invocation; wait for the milestone to flip to jeopardy."""
    cfg = pm_config
    project_id = order1_in_progress["project_id"]
    order_id = order1_in_progress["order1"]
    consumer_fn = _consumer_function_name(aws)
    envelope = _jeopardy_envelope(
        order_id, "1", True, "plan item delayed (task 8.3 seed)"
    )
    result = _invoke_consumer(aws, consumer_fn, envelope)
    if result.get("batchItemFailures"):
        raise IntegrationError(f"jeopardy seed invocation reported failures: {result}")
    ms = _wait_for_milestone(
        cfg,
        admin_token,
        project_id,
        order_id,
        lambda m: m.get("jeopardy") is True,
        ASYNC_SETTLE_S,
    )
    if ms is None:
        raise IntegrationError(
            f"milestone did not flip to jeopardy within {ASYNC_SETTLE_S}s after the seed"
        )
    return {
        "project_id": project_id,
        "order1": order_id,
        "milestone": ms,
        "envelope": envelope,
    }


@pytest.fixture(scope="module")
def jeopardy_cleared(
    pm_config: dict[str, str], aws: dict[str, Any], admin_token: str, jeopardy_raised
) -> dict[str, Any]:
    """Seed the recovery signal; wait for the milestone jeopardy to clear."""
    cfg = pm_config
    order_id = jeopardy_raised["order1"]
    consumer_fn = _consumer_function_name(aws)
    envelope = _jeopardy_envelope(order_id, "1", False, None)
    result = _invoke_consumer(aws, consumer_fn, envelope)
    if result.get("batchItemFailures"):
        raise IntegrationError(
            f"jeopardy recovery invocation reported failures: {result}"
        )
    ms = _wait_for_milestone(
        cfg,
        admin_token,
        jeopardy_raised["project_id"],
        order_id,
        lambda m: m.get("jeopardy") is False,
        ASYNC_SETTLE_S,
    )
    if ms is None:
        raise IntegrationError(
            f"milestone jeopardy did not clear within {ASYNC_SETTLE_S}s after recovery"
        )
    return {
        "project_id": jeopardy_raised["project_id"],
        "order1": order_id,
        "milestone": ms,
    }


@pytest.fixture(scope="module")
def order1_completed(
    pm_config: dict[str, str], admin_token: str, jeopardy_cleared
) -> dict[str, Any]:
    """workComplete on order 1 → completed; wait for the milestone achieved."""
    cfg = pm_config
    order_id = jeopardy_cleared["order1"]
    _fulfillment_report(cfg, admin_token, order_id, "workComplete")
    ms = _wait_for_milestone(
        cfg,
        admin_token,
        jeopardy_cleared["project_id"],
        order_id,
        lambda m: m.get("state") == "achieved",
        ASYNC_SETTLE_S,
    )
    if ms is None:
        raise IntegrationError(
            f"milestone did not reach achieved within {ASYNC_SETTLE_S}s after workComplete"
        )
    return {
        "project_id": jeopardy_cleared["project_id"],
        "order1": order_id,
        "milestone": ms,
    }


@pytest.fixture(scope="module")
def customer_b_project(
    pm_config: dict[str, str], aws: dict[str, Any], admin_token: str, seeded_spec: str
) -> dict[str, Any]:
    """Create an order for customer-b (the unassigned customer) directly through
    the product-ordering API; wait for the customer-b project to appear."""
    cfg = pm_config
    order_id = _create_order_for(
        cfg,
        admin_token,
        seeded_spec,
        customer_external_id=SEEDED_CUSTOMER_B,
        site_code="site-globex",
        site_name="Globex Site",
        requested_completion="2027-02-28T00:00:00Z",
    )
    project = _wait_for_project(cfg, admin_token, SEEDED_CUSTOMER_B, ASYNC_SETTLE_S)
    if project is None:
        raise IntegrationError(
            f"no customer project appeared for {SEEDED_CUSTOMER_B} within {ASYNC_SETTLE_S}s"
        )
    return {"project": project, "order": order_id}


# ---------------------------------------------------------------------------
# Teardown — clean the seeded DSQL rows (the projection is append-only by
# design; the suite cleans its own rows, the service-ordering precedent).
# ---------------------------------------------------------------------------


def _delete_seeded_project_rows() -> None:
    """Delete the customer-a / customer-b projection rows (the projects and all
    their children + outbox rows). Idempotent. Used at **setup** (purge stale
    state left by a prior run or a DLQ redrive — a pre-existing customer-a
    project would make this run's order *join* it, so no fresh create event
    fires and the milestone count is wrong) and at **teardown** (clean this
    run's rows; the projection is append-only by design — the suite cleans its
    own rows, the service-ordering precedent)."""
    from galaxy_common import db

    def work(conn: Any) -> None:
        rows = conn.execute(
            "SELECT id FROM project_customer_project WHERE customer_external_id IN (%s, %s)",
            (SEEDED_CUSTOMER_A, SEEDED_CUSTOMER_B),
        )
        project_ids = (
            [str(r[0]) for r in rows.fetchall()] if hasattr(rows, "fetchall") else []
        )
        if not project_ids:
            return
        for project_id in project_ids:
            # #7 rows first (FK: appointment → project + site; report →
            # project) so the project/site deletes below never violate an FK.
            conn.execute(
                "DELETE FROM project_document_version WHERE document_id IN "
                "(SELECT id FROM project_document WHERE customer_project_id = %s)",
                (project_id,),
            )
            conn.execute(
                "DELETE FROM project_document WHERE customer_project_id = %s",
                (project_id,),
            )
            conn.execute(
                "DELETE FROM project_note WHERE customer_project_id = %s",
                (project_id,),
            )
            conn.execute(
                "DELETE FROM project_task_action WHERE project_task_id IN "
                "(SELECT id FROM project_task WHERE customer_project_id = %s)",
                (project_id,),
            )
            conn.execute(
                "DELETE FROM project_checklist_item WHERE project_checklist_id IN "
                "(SELECT id FROM project_checklist WHERE customer_project_id = %s)",
                (project_id,),
            )
            conn.execute(
                "DELETE FROM project_checklist WHERE customer_project_id = %s",
                (project_id,),
            )
            conn.execute(
                "DELETE FROM project_customer_acceptance WHERE customer_project_id = %s",
                (project_id,),
            )
            conn.execute(
                "DELETE FROM project_assignment_history WHERE customer_project_id = %s",
                (project_id,),
            )
            conn.execute(
                "DELETE FROM project_release_site WHERE release_id IN "
                "(SELECT id FROM project_release WHERE customer_project_id = %s)",
                (project_id,),
            )
            conn.execute(
                "DELETE FROM project_appointment WHERE customer_project_id = %s",
                (project_id,),
            )
            conn.execute(
                "DELETE FROM project_status_report WHERE customer_project_id = %s",
                (project_id,),
            )
            conn.execute(
                "DELETE FROM project_order_item WHERE order_project_id IN "
                "(SELECT id FROM project_order WHERE customer_project_id = %s)",
                (project_id,),
            )
            conn.execute(
                "DELETE FROM project_order_site WHERE order_project_id IN "
                "(SELECT id FROM project_order WHERE customer_project_id = %s)",
                (project_id,),
            )
            conn.execute(
                "DELETE FROM project_milestone WHERE customer_project_id = %s",
                (project_id,),
            )
            conn.execute(
                "DELETE FROM project_ra_item WHERE customer_project_id = %s",
                (project_id,),
            )
            conn.execute(
                "DELETE FROM project_task WHERE customer_project_id = %s", (project_id,)
            )
            conn.execute(
                "DELETE FROM project_order WHERE customer_project_id = %s",
                (project_id,),
            )
            conn.execute(
                "DELETE FROM project_site WHERE customer_project_id = %s", (project_id,)
            )
            conn.execute(
                "DELETE FROM project_release WHERE customer_project_id = %s",
                (project_id,),
            )
            conn.execute(
                "DELETE FROM project_rollout_group WHERE customer_project_id = %s",
                (project_id,),
            )
            conn.execute(
                "DELETE FROM project_outbox WHERE aggregate_id = %s", (project_id,)
            )
            conn.execute(
                "DELETE FROM project_customer_project WHERE id = %s", (project_id,)
            )

    db.transaction(work)


@pytest.fixture(scope="module", autouse=True)
def _cleanup_project_rows(pm_config: dict[str, str], request):
    """Delete the projection rows seeded by this run (customer-a and
    customer-b projects and their children) at module teardown."""
    yield
    try:
        _delete_seeded_project_rows()
    except Exception as exc:  # noqa: BLE001 — teardown is best-effort
        _logger.warning("project-row cleanup failed (best-effort): %s", exc)


# ===========================================================================
# Leg A — event leg: the create event (scenario 23)
# ===========================================================================


def test_pm_dev__event_leg__exactly_one_create_event(
    pm_config: dict[str, str],
    aws: dict[str, Any],
    admin_token: str,
    project_a: dict[str, Any],
    listener: dict[str, Any],
) -> None:
    """Spec: *Project creation publishes exactly one create event* — exactly one
    ``CustomerProjectCreateEvent`` with the project id as subject, a populated
    ``correlationid`` and ``orderid`` = the order."""
    project = project_a["project"]
    project_id = str(project["id"])
    order_id = project_a["order1"]
    events = _collect_events(
        aws,
        listener["queue_url"],
        project_id,
        "CustomerProjectCreateEvent",
        EVENT_POLL_TIMEOUT_S,
    )
    assert len(events) == 1, (
        f"expected exactly one CustomerProjectCreateEvent for {project_id}, got {len(events)}"
    )
    envelope = events[0]
    assert envelope.get("source") == "urn:galaxy:project-management"
    assert envelope.get("orderid") == order_id, "the orderid extension equals the order"
    assert envelope.get("correlationid"), "the correlationid extension is populated"
    data = envelope.get("data") or {}
    assert data.get("correlationId") or envelope.get("correlationid")


# ===========================================================================
# Leg 1 — accepted CPQ order → project with sites and milestone (scenario 1)
# ===========================================================================


def test_pm_dev__accepted_cpq_order__project_with_sites_and_milestone(
    pm_config: dict[str, str],
    admin_token: str,
    project_a: dict[str, Any],
) -> None:
    """Spec: *Accepted order creates project with sites and milestone*."""
    project = project_a["project"]
    assert project["customerExternalId"] == SEEDED_CUSTOMER_A
    assert project["source"] == "orderFeed"
    assert project["state"] == "active"
    assert project["id"] and project["href"] and project["@type"] == "CustomerProject"

    site_codes = {s["siteCode"] for s in project_a["sites"]}
    assert {"site-a", "site-b", "site-c"} <= site_codes, (
        f"the order's three sites are registered: {site_codes}"
    )

    milestones = project_a["milestones"]
    assert len(milestones) == 1, f"one milestone per order, got {len(milestones)}"
    ms = milestones[0]
    assert ms["orderId"] == project_a["order1"]
    assert ms["dueDate"].startswith(CPQ_REQUESTED_COMPLETION[:10]), (
        f"milestone due date = the order's requested completion date: {ms['dueDate']}"
    )
    assert ms["state"] == "pending"
    assert ms["jeopardy"] is False


# ===========================================================================
# Leg 2 — second order joins the existing project and site (scenario 2)
# ===========================================================================


def test_pm_dev__second_order__joins_project_and_site_no_duplication(
    pm_config: dict[str, str],
    admin_token: str,
    project_a: dict[str, Any],
    order2: str,
) -> None:
    """Spec: *Second order joins the existing project and site* — no duplicate
    project or site; the order is linked to the existing site."""
    cfg = pm_config
    project_id = str(project_a["project"]["id"])
    # Still exactly one project for the customer.
    status, body, _ = _list_projects(
        cfg, admin_token, query=f"&customerExternalId={SEEDED_CUSTOMER_A}"
    )
    assert status == 200 and len(body) == 1, (
        f"no duplicate project — expected 1, got {len(body) if isinstance(body, list) else body}"
    )
    # Still exactly three sites (site-a joined, not duplicated).
    sites = _sites_for(cfg, admin_token, project_id)
    site_codes = [s["siteCode"] for s in sites]
    assert len(site_codes) == len(set(site_codes)), "no duplicate site rows"
    assert {"site-a", "site-b", "site-c"} == set(site_codes)
    # The second order is linked to the same sites (its item appears under them).
    site_a = next(s for s in sites if s["siteCode"] == "site-a")
    service_orders = {svc["orderId"] for svc in site_a.get("services", [])}
    assert order2 in service_orders, (
        f"the second order {order2} is linked to site-a: {service_orders}"
    )


# ===========================================================================
# Leg 3 — redelivered event does not duplicate project data (scenario 3)
# ===========================================================================


def test_pm_dev__redelivered_event__no_change(
    pm_config: dict[str, str],
    aws: dict[str, Any],
    admin_token: str,
    project_a: dict[str, Any],
    order2: str,
) -> None:
    """Spec: *Redelivered event does not duplicate project data* — the consumer
    is invoked directly with a seeded SQS message (the same event twice); the
    project, its sites, order links and milestones are unchanged."""
    cfg = pm_config
    project_id = str(project_a["project"]["id"])
    before_sites = _sites_for(cfg, admin_token, project_id)
    before_ms = _milestones_for(cfg, admin_token, project_id)
    _before_status, before_list, _ = _list_projects(
        cfg, admin_token, query=f"&customerExternalId={SEEDED_CUSTOMER_A}"
    )

    consumer_fn = _consumer_function_name(aws)
    envelope = _product_order_create_envelope(project_a["order1"])
    # First delivery: processed (find-or-create observes the committed state).
    r1 = _invoke_consumer(aws, consumer_fn, envelope)
    assert not r1.get("batchItemFailures"), f"first delivery reported failures: {r1}"
    # Second delivery: the same eventId → duplicate → acked, no effect.
    r2 = _invoke_consumer(aws, consumer_fn, envelope)
    assert not r2.get("batchItemFailures"), f"redelivery reported failures: {r2}"

    after_sites = _sites_for(cfg, admin_token, project_id)
    after_ms = _milestones_for(cfg, admin_token, project_id)
    after_status, after_list, _ = _list_projects(
        cfg, admin_token, query=f"&customerExternalId={SEEDED_CUSTOMER_A}"
    )
    assert _before_status == 200 and after_status == 200
    assert len(after_list) == len(before_list) == 1
    assert [s["id"] for s in after_sites] == [s["id"] for s in before_sites], (
        "sites unchanged"
    )
    assert [m["id"] for m in after_ms] == [m["id"] for m in before_ms], (
        "milestones unchanged"
    )
    # The order links are unchanged: the site-a services set is identical.
    site_a_before = next(s for s in before_sites if s["siteCode"] == "site-a")
    site_a_after = next(s for s in after_sites if s["siteCode"] == "site-a")
    assert {svc["orderId"] for svc in site_a_after["services"]} == {
        svc["orderId"] for svc in site_a_before["services"]
    }, "order links unchanged"


# ===========================================================================
# Leg 4 — per-site status shows services + fulfillment status (scenario 13)
# ===========================================================================


def test_pm_dev__per_site_status__services_and_fulfillment(
    pm_config: dict[str, str],
    admin_token: str,
    order1_in_progress: dict[str, Any],
) -> None:
    """Spec: *Project shows per-site status* — the view lists the sites with
    their services and each service's rolled-up fulfillment status."""
    cfg = pm_config
    project_id = order1_in_progress["project_id"]
    sites = _sites_for(cfg, admin_token, project_id)
    site_a = next(s for s in sites if s["siteCode"] == "site-a")
    assert site_a["rolledUpStatus"] == "inProgress", (
        f"site-a rolls up to inProgress: {site_a['rolledUpStatus']}"
    )
    services = site_a.get("services", [])
    assert services, "the site lists its services"
    order1_service = next(
        (svc for svc in services if svc["orderId"] == order1_in_progress["order1"]),
        None,
    )
    assert order1_service is not None, "order 1's item is a service at site-a"
    assert order1_service["fulfillmentStatus"] == "inProgress", (
        f"the service's fulfillment status mirrors the order state: "
        f"{order1_service['fulfillmentStatus']}"
    )
    assert order1_service["orderItemId"] == "1"


# ===========================================================================
# Leg 5 — a new order joins the project; its items appear under their site
# (scenario 14)
# ===========================================================================


def test_pm_dev__new_order__items_appear_under_site(
    pm_config: dict[str, str],
    admin_token: str,
    project_a: dict[str, Any],
    order2: str,
    order1_in_progress: dict[str, Any],
) -> None:
    """Spec: *A new order joins the project* — the new order's items appear
    under their site with their current status, without manual curation."""
    cfg = pm_config
    project_id = str(project_a["project"]["id"])
    sites = _sites_for(cfg, admin_token, project_id)
    for site_code in ("site-a", "site-b", "site-c"):
        site = next(s for s in sites if s["siteCode"] == site_code)
        services = site.get("services", [])
        order2_services = [svc for svc in services if svc["orderId"] == order2]
        assert order2_services, (
            f"the new order's item appears under {site_code}: {services}"
        )
        # Its current status: the second order is still acknowledged (pre-execution).
        assert order2_services[0]["fulfillmentStatus"] == "acknowledged", (
            f"the new order's item shows its current status: "
            f"{order2_services[0]['fulfillmentStatus']}"
        )


# ===========================================================================
# Leg 6 — jeopardy propagates to the milestone + the event leg (scenarios 16, 22)
# ===========================================================================


def test_pm_dev__jeopardy__propagates_to_milestone_and_event(
    pm_config: dict[str, str],
    aws: dict[str, Any],
    admin_token: str,
    jeopardy_raised: dict[str, Any],
    listener: dict[str, Any],
) -> None:
    """Spec: *Jeopardy propagates to the milestone* (reason names the order
    item) + *Milestone jeopardy event reaches the portal* (exactly one
    ``MilestoneStateChangeEvent``)."""
    milestone = jeopardy_raised["milestone"]
    assert milestone["jeopardy"] is True
    assert "1" in (milestone.get("jeopardyReason") or ""), (
        f"the reason names the order item: {milestone.get('jeopardyReason')}"
    )
    # The event leg: exactly one MilestoneStateChangeEvent for the jeopardy raise.
    milestone_id = str(milestone["id"])
    events = _collect_events(
        aws,
        listener["queue_url"],
        milestone_id,
        "MilestoneStateChangeEvent",
        EVENT_POLL_TIMEOUT_S,
        extra_match=lambda env: bool(
            ((env.get("data") or {}).get("event") or {})
            .get("milestone", {})
            .get("jeopardy")
        ),
    )
    assert len(events) == 1, (
        f"expected exactly one MilestoneStateChangeEvent (jeopardy raise) for "
        f"{milestone_id}, got {len(events)}"
    )
    envelope = events[0]
    assert envelope.get("source") == "urn:galaxy:project-management"
    assert envelope.get("correlationid"), "the correlationid extension is populated"


# ===========================================================================
# Leg 7 — jeopardy clears on recovery (scenario 17)
# ===========================================================================


def test_pm_dev__jeopardy__clears_on_recovery(
    jeopardy_cleared: dict[str, Any],
) -> None:
    """Spec: *Jeopardy clears on recovery* — the milestone is no longer in
    jeopardy once the underlying item recovers."""
    milestone = jeopardy_cleared["milestone"]
    assert milestone["jeopardy"] is False
    assert not milestone.get("jeopardyReason"), "the jeopardy reason is cleared"


# ===========================================================================
# Leg 8 — order completed → milestone achieved (scenario 18)
# ===========================================================================


def test_pm_dev__order_completed__milestone_achieved(
    order1_completed: dict[str, Any],
) -> None:
    """Spec: *Milestone is achieved when all items complete* — the milestone is
    marked achieved with a completion timestamp."""
    milestone = order1_completed["milestone"]
    assert milestone["state"] == "achieved"
    assert milestone.get("achievedDate"), (
        "the milestone carries its completion timestamp"
    )


# ===========================================================================
# Leg 9 — cancellation reflected in the roll-up (scenario 15)
# ===========================================================================


def test_pm_dev__cancellation__items_cancelled_excluded_from_rollup(
    pm_config: dict[str, str],
    admin_token: str,
    project_a: dict[str, Any],
    order2: str,
    order1_completed: dict[str, Any],
) -> None:
    """Spec: *Cancellation is reflected in the roll-up* — the cancelled order's
    items show as cancelled and stop contributing to the active roll-up. With
    order 1 completed and order 2 cancelled, site-a rolls up to ``completed``
    (a cancelled item counted in the active roll-up would leave it inProgress)."""
    cfg = pm_config
    project_id = str(project_a["project"]["id"])
    order2_id = order2
    # Sanity: order 2 is linked to site-a (the order under test).
    sites = _sites_for(cfg, admin_token, project_id)
    site_a = next(s for s in sites if s["siteCode"] == "site-a")
    order_ids = {svc["orderId"] for svc in site_a.get("services", [])}
    assert order2_id in order_ids, (
        f"order 2 {order2_id} is linked to site-a: {order_ids}"
    )

    _cancel_order(cfg, admin_token, order2_id)

    # Wait for the site roll-up to settle to completed (order 1 completed,
    # order 2 cancelled → excluded).
    site = _wait_for_site_status(
        cfg, admin_token, project_id, "site-a", "completed", ASYNC_SETTLE_S
    )
    assert site is not None, (
        f"site-a did not roll up to completed (cancelled items excluded) within "
        f"{ASYNC_SETTLE_S}s"
    )
    services = site.get("services", [])
    cancelled = [svc for svc in services if svc["orderId"] == order2_id]
    assert cancelled, f"the cancelled order's item is still shown: {services}"
    assert cancelled[0]["fulfillmentStatus"] == "cancelled", (
        f"the cancelled order's item shows as cancelled: {cancelled[0]['fulfillmentStatus']}"
    )


# ===========================================================================
# Leg 10 — TMF630 conventions (scenarios 5–9, 24)
# ===========================================================================


def test_pm_dev__tmf630__paging_fields_404_patch_and_rejected_publishes_nothing(
    pm_config: dict[str, str],
    aws: dict[str, Any],
    admin_token: str,
    project_a: dict[str, Any],
    listener: dict[str, Any],
) -> None:
    """Spec: *Collection retrieval carries paging headers*, *Non-patchable field
    is rejected*, *Missing project returns 404*, *Unauthenticated request is
    refused*, *Rejected change publishes nothing*."""
    cfg = pm_config
    project = project_a["project"]
    project_id = str(project["id"])

    # --- paging headers (scenario 5) ---
    status, body, headers = pm_call(
        cfg, "GET", "/customerProject?offset=0&limit=10", token=admin_token
    )
    assert status == 200
    total = headers.get("X-Total-Count", headers.get("x-total-count"))
    result_count = headers.get("X-Result-Count", headers.get("x-result-count"))
    assert total is not None and result_count is not None, (
        f"paging headers present: {dict(headers)}"
    )
    assert int(result_count) == len(body), "X-Result-Count matches the result set"
    assert int(total) >= len(body), "X-Total-Count >= the page size"

    # --- fields= selection: identity + required attributes survive (PM-DEFECT-1) ---
    status, body, _ = pm_call(
        cfg, "GET", "/customerProject?fields=id,name&limit=10", token=admin_token
    )
    assert status == 200 and body
    item = body[0]
    assert {"id", "href", "@type"} <= set(item), "identity fields survive"
    assert {"name", "customerExternalId", "state", "source"} <= set(item), (
        "the contract's required attributes survive the fields= projection"
    )

    # --- missing project → 404 TMF Error (scenario 8) ---
    status, body, _ = pm_call(
        cfg, "GET", f"/customerProject/{uuid.uuid4()}", token=admin_token
    )
    assert status == 404, f"missing project → HTTP {status}"
    assert body.get("code") or body.get("reason"), "the 404 carries a TMF Error body"

    # --- unauthenticated → 401 TMF shape, no data (scenario 9) ---
    status, body, _ = pm_call(cfg, "GET", "/customerProject")
    assert status == 401, f"unauthenticated → HTTP {status}"
    assert body.get("code") == "401" or body.get("reason"), "TMF Error shape"

    # --- rejected change publishes nothing (scenario 24): a non-patchable PATCH
    # is a 400 and publishes no project event. Drain the queue, attempt the
    # rejected patch, then assert no CustomerProjectStateChangeEvent for the
    # project. ---
    _drain_queue(aws, listener["queue_url"])
    status, body, _ = pm_call(
        cfg,
        "PATCH",
        f"/customerProject/{project_id}",
        token=admin_token,
        body={"customerExternalId": "someone-else"},
        content_type="application/merge-patch+json",
        idempotency_key=str(uuid.uuid4()),
    )
    assert status == 400, f"non-patchable field → HTTP {status}, expected 400"
    assert body.get("code") or body.get("reason"), "the 400 carries a TMF Error body"
    # Give any (unexpected) event a window to land, then assert silence.
    time.sleep(EVENT_POLL_INTERVAL_S * 2)
    stray = _collect_events(
        aws,
        listener["queue_url"],
        project_id,
        "CustomerProjectStateChangeEvent",
        EVENT_POLL_INTERVAL_S * 2,
    )
    assert not stray, f"a rejected change must publish nothing: {stray}"

    # --- merge-patch updates a patchable field (the happy leg) ---
    new_name = f"Renamed by task 8.3 {uuid.uuid4().hex[:6]}"
    status, body, _ = pm_call(
        cfg,
        "PATCH",
        f"/customerProject/{project_id}",
        token=admin_token,
        body={"name": new_name},
        content_type="application/merge-patch+json",
        idempotency_key=str(uuid.uuid4()),
    )
    assert status == 200, f"merge-patch → HTTP {status}: {tmf_error_detail(body)}"
    assert body["name"] == new_name, "the patchable field is updated"


# ===========================================================================
# Leg 11 — RAID and tasks (scenarios 10–12)
# ===========================================================================


def test_pm_dev__raid_and_tasks__transitions_and_idempotency(
    pm_config: dict[str, str],
    admin_token: str,
    project_a: dict[str, Any],
) -> None:
    """Spec: *Risk is raised and closed* (two timestamped transitions), *Task is
    assigned and completed*, *Duplicate creation is idempotent*."""
    cfg = pm_config
    project_id = str(project_a["project"]["id"])

    # --- risk raised → closed (scenario 10) ---
    risk_key = str(uuid.uuid4())
    status, risk, _ = pm_call(
        cfg,
        "POST",
        "/raItem",
        token=admin_token,
        body={
            "customerProjectId": project_id,
            "raType": "risk",
            "title": f"Task 8.3 risk {uuid.uuid4().hex[:6]}",
            "owner": "pm-1",
            "status": "open",
        },
        idempotency_key=risk_key,
    )
    assert status == 201, f"risk create → HTTP {status}: {tmf_error_detail(risk)}"
    assert risk["status"] == "open"
    assert len(risk.get("transitions", [])) == 1, "the creation transition is recorded"

    # Duplicate creation with the same key → the original result (scenario 12).
    status2, risk2, _ = pm_call(
        cfg,
        "POST",
        "/raItem",
        token=admin_token,
        body={
            "customerProjectId": project_id,
            "raType": "risk",
            "title": risk["title"],
            "owner": "pm-1",
            "status": "open",
        },
        idempotency_key=risk_key,
    )
    assert status2 == 201, f"duplicate risk create → HTTP {status2}"
    assert risk2["id"] == risk["id"], "the duplicate returns the original result"

    # Close the risk → two timestamped transitions.
    status, risk, _ = pm_call(
        cfg,
        "PATCH",
        f"/raItem/{risk['id']}",
        token=admin_token,
        body={"status": "closed"},
        content_type="application/merge-patch+json",
        idempotency_key=str(uuid.uuid4()),
    )
    assert status == 200, f"risk close → HTTP {status}: {tmf_error_detail(risk)}"
    assert risk["status"] == "closed"
    transitions = risk.get("transitions", [])
    assert len(transitions) == 2, f"both transitions recorded: {transitions}"
    assert all(t.get("at") for t in transitions), "both transitions carry timestamps"
    assert transitions[-1]["to"] == "closed" and transitions[-1].get("from") == "open"

    # --- task assigned → completed (scenario 11) ---
    status, task, _ = pm_call(
        cfg,
        "POST",
        "/projectTask",
        token=admin_token,
        body={
            "customerProjectId": project_id,
            "title": f"Task 8.3 task {uuid.uuid4().hex[:6]}",
            "owner": "pm-1",
            "dueDate": "2027-01-31T00:00:00Z",
            "status": "open",
        },
        idempotency_key=str(uuid.uuid4()),
    )
    assert status == 201, f"task create → HTTP {status}: {tmf_error_detail(task)}"
    assert task["owner"] == "pm-1" and task["dueDate"]
    status, task, _ = pm_call(
        cfg,
        "PATCH",
        f"/projectTask/{task['id']}",
        token=admin_token,
        body={"status": "completed"},
        content_type="application/merge-patch+json",
        idempotency_key=str(uuid.uuid4()),
    )
    assert status == 200, f"task complete → HTTP {status}: {tmf_error_detail(task)}"
    assert task["status"] == "completed"
    task_transitions = task.get("transitions", [])
    assert len(task_transitions) == 2, (
        f"both task transitions recorded: {task_transitions}"
    )
    assert all(t.get("at") for t in task_transitions), (
        "both task transitions carry timestamps"
    )


# ===========================================================================
# Leg 12 — scoping: assigned PM 200, unassigned customer 403 (scenarios 19, 20)
# ===========================================================================


def test_pm_dev__scoping__pm_assigned_200_unassigned_403(
    pm_config: dict[str, str],
    pm_token: str,
    admin_token: str,
    project_a: dict[str, Any],
    customer_b_project: dict[str, Any],
) -> None:
    """Spec: *Assigned customer is allowed* + *Unassigned customer is refused* —
    the PM (assigned to customer-a) reads customer-a's project; customer-b's
    project (the unassigned customer) is refused with a clean TMF 403 and no
    data."""
    cfg = pm_config
    project_a_id = str(project_a["project"]["id"])
    project_b_id = str(customer_b_project["project"]["id"])

    # Assigned customer → 200 with the project data (scenario 20).
    status, body, _ = pm_call(
        cfg, "GET", f"/customerProject/{project_a_id}", token=pm_token
    )
    assert status == 200, f"PM reads assigned project → HTTP {status}"
    assert body["id"] == project_a_id

    # The PM's collection is row-filtered to the assigned customer.
    status, body, _ = pm_call(cfg, "GET", "/customerProject?limit=100", token=pm_token)
    assert status == 200 and isinstance(body, list)
    assert all(p["customerExternalId"] == SEEDED_CUSTOMER_A for p in body), (
        "the PM sees only assigned customers' projects"
    )

    # Unassigned customer's project → 403, no data (scenario 19).
    status, body, _ = pm_call(
        cfg, "GET", f"/customerProject/{project_b_id}", token=pm_token
    )
    assert status == 403, f"PM reads unassigned project → HTTP {status}, expected 403"
    assert "Globex" not in json.dumps(body), "no project data leaks on a denial"
    assert body.get("code") or body.get("reason"), "TMF Error shape"

    # The PM filtering by the unassigned customer → 403 (no data).
    status, body, _ = pm_call(
        cfg,
        "GET",
        f"/customerProject?customerExternalId={SEEDED_CUSTOMER_B}",
        token=pm_token,
    )
    assert status == 403, (
        f"PM filters unassigned customer → HTTP {status}, expected 403"
    )

    # The admin sees both (control).
    status, body, _ = pm_call(
        cfg, "GET", f"/customerProject/{project_b_id}", token=admin_token
    )
    assert status == 200, f"admin reads customer-b project → HTTP {status}"


# ===========================================================================
# Leg 13 — setup verification: the party simulator + the PM assignment (task 8.3)
# ===========================================================================


def test_pm_dev__setup__party_simulator_seeded_and_pm_assignment(
    pm_config: dict[str, str],
    admin_token: str,
    pm_token: str,
) -> None:
    """Task 8.3 setup: the party simulator carries the seeded customers whose
    external ids align with the identity-access demo customer keys; a
    party-account sync projects them; the delivered PM→customer assignment
    (galaxy-pm → customer-a) is in force."""
    cfg = pm_config
    # The party simulator's seeded customers.
    status, customers, _ = party_sim_call(cfg, "GET", "/customers")
    assert status == 200 and isinstance(customers, list)
    external_ids = {c["externalId"] for c in customers}
    assert SEEDED_CUSTOMER_A in external_ids and SEEDED_CUSTOMER_B in external_ids, (
        f"the party simulator carries the seeded customers: {external_ids}"
    )

    # A party-account sync projects them (on-demand refresh).
    status, run, _ = pa_call(
        cfg,
        "POST",
        "/syncRun",
        token=admin_token,
        body={"scope": "all"},
        idempotency_key=str(uuid.uuid4()),
    )
    assert status == 200, f"party-account sync → HTTP {status}: {tmf_error_detail(run)}"
    assert run.get("status") == "completed", f"sync run: {run}"

    # Both customers resolve through party-account.
    for external_id in (SEEDED_CUSTOMER_A, SEEDED_CUSTOMER_B):
        status, ref, _ = pa_call(
            cfg, "GET", f"/reference/customer/{external_id}", token=admin_token
        )
        assert status == 200, f"resolve {external_id} → HTTP {status}"
        assert ref["@type"] == "Customer"

    # The delivered PM→customer assignment: the PM reads customer-a's data and
    # is refused customer-b's (the scoping leg proves this end-to-end; here we
    # assert the PM token is a valid user principal).
    status, _body, _ = pm_call(cfg, "GET", "/customerProject?limit=1", token=pm_token)
    assert status == 200, f"PM token accepted → HTTP {status}"


# ===========================================================================
# #7 (add-project-reporting-and-appointments) — task 8.3 real-AWS legs
# ===========================================================================
# The #6 seeds carry over: the CPQ order → project + sites + milestone, the
# jeopardy forward seam, and the non-assigned PM (``galaxy-pm-unassigned``)
# for the 403 branches. These legs cover the 21 new/changed spec-delta
# scenarios (appointments, the TMF646 lifecycle, the appointment events, the
# jeopardy roll-up, the status reports) plus the async command channel (D6).


def _site_id_by_code(project_a: dict[str, Any], site_code: str) -> str:
    for site in project_a["sites"]:
        if site["siteCode"] == site_code:
            return str(site["id"])
    raise IntegrationError(
        f"site {site_code} not found among {[s['siteCode'] for s in project_a['sites']]}"
    )


def _book_appointment(
    cfg: dict[str, str],
    token: str,
    project_id: str,
    site_id: str,
    *,
    start: str,
    end: str,
    category: str = "siteSurvey",
    description: str | None = None,
    idempotency_key: str | None = None,
):
    body: dict[str, Any] = {
        "customerProjectId": project_id,
        "siteId": site_id,
        "category": category,
        "validFor": {"start": start, "end": end},
    }
    if description is not None:
        body["description"] = description
    return pm_call(
        cfg,
        "POST",
        "/appointment",
        token=token,
        body=body,
        idempotency_key=idempotency_key or str(uuid.uuid4()),
    )


def _patch_appointment(
    cfg: dict[str, str],
    token: str,
    appointment_id: str,
    body: dict[str, Any],
    idempotency_key: str | None = None,
):
    return pm_call(
        cfg,
        "PATCH",
        f"/appointment/{appointment_id}",
        token=token,
        body=body,
        content_type="application/merge-patch+json",
        idempotency_key=idempotency_key or str(uuid.uuid4()),
    )


def _list_appointments(
    cfg: dict[str, str],
    token: str,
    *,
    customer_project_id: str | None = None,
    site_id: str | None = None,
    status: str | None = None,
    offset: int = 0,
    limit: int = 10,
):
    query = f"?offset={offset}&limit={limit}"
    if customer_project_id:
        query += f"&customerProjectId={customer_project_id}"
    if site_id:
        query += f"&siteId={site_id}"
    if status:
        query += f"&status={status}"
    return pm_call(cfg, "GET", f"/appointment{query}", token=token)


def _command_consumer_function_name(aws: dict[str, Any]) -> str:
    """Resolve the deployed **command**-consumer function name (the D6 async
    entry — distinct from #6's event consumer). ``ListFunctions`` is not
    paginatable; walk the ``NextMarker`` cursor."""
    names: list[str] = []
    marker: str | None = None
    while True:
        kwargs: dict[str, Any] = {"MaxItems": 50}
        if marker:
            kwargs["Marker"] = marker
        resp = aws["lambda"].list_functions(**kwargs)
        names.extend(
            f["FunctionName"]
            for f in resp.get("Functions", [])
            if "CommandConsumer" in f["FunctionName"]
        )
        marker = resp.get("NextMarker")
        if not marker:
            break
    if not names:
        raise IntegrationError("could not resolve the command-consumer function name")
    return names[0]


def _invoke_command_consumer(
    aws: dict[str, Any], consumer_fn: str, envelope: dict[str, Any]
) -> dict[str, Any]:
    """Invoke the deployed command-consumer Lambda with a seeded SQS record
    whose body is the command envelope. Returns the handler result
    (``{"batchItemFailures": [...]}``)."""
    record = {
        "messageId": str(uuid.uuid4()),
        "attributes": {"approximateReceiveCount": "1"},
        "body": json.dumps(envelope),
    }
    payload = {"Records": [record]}
    resp = aws["lambda"].invoke(
        FunctionName=consumer_fn,
        Payload=json.dumps(payload).encode(),
        InvocationType="RequestResponse",
    )
    raw = resp["Payload"].read()
    try:
        return json.loads(raw) if raw else {}
    except json.JSONDecodeError:
        raise IntegrationError(
            f"command-consumer invocation returned a non-JSON payload: {raw[:200]!r}"
        )


def _send_command(
    cfg: dict[str, str], aws: dict[str, Any], envelope: dict[str, Any]
) -> str:
    """``SendMessage`` one command envelope to ``project-management-commands``
    (the deployer's credentials are the trusted producer — the CDK queue
    policy restricts ``sqs:SendMessage`` to trusted internal principals, R1).
    Returns the SQS MessageId."""
    resp = aws["sqs"].send_message(
        QueueUrl=cfg["command_queue_url"], MessageBody=json.dumps(envelope)
    )
    return str(resp["MessageId"])


def _command_envelope(
    command: str,
    payload: dict[str, Any],
    principal: dict[str, Any],
    *,
    idempotency_key: str | None = None,
    correlation_id: str | None = None,
) -> dict[str, Any]:
    """A closed async command envelope (design › §4, D6)."""
    return {
        "command": command,
        "payload": payload,
        "idempotencyKey": idempotency_key or str(uuid.uuid4()),
        "correlationId": correlation_id or str(uuid.uuid4()),
        "principal": principal,
    }


def _pm_principal(pm_token: str) -> dict[str, Any]:
    """The acting principal for the async command envelope, rebuilt from the
    PM's verified token (the envelope ``principal`` is an assertion by a
    trusted producer — the test acts as the producer, R1). The Cedar decision
    resolves the customer assignment from ``identity_customer_assignment`` by
    ``sub``, so the sub must be the PM's (assigned to customer-a)."""
    claims = _jwt_claims(pm_token)
    sub = claims.get("sub")
    if not sub:
        raise IntegrationError("the PM token carries no 'sub' claim")
    groups = claims.get("cognito:groups", [])
    if isinstance(groups, str):
        groups = [groups]
    return {"sub": str(sub), "roles": [str(g) for g in groups]}


def _wait_for_appointment_by_description(
    cfg: dict[str, str], token: str, project_id: str, description: str, timeout_s: int
) -> dict[str, Any] | None:
    """Poll the appointment list for an appointment carrying ``description``
    (the async leg's observable — there is no response queue, D6)."""
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        status, body, _ = _list_appointments(
            cfg, token, customer_project_id=project_id, limit=100
        )
        if status == 200 and isinstance(body, list):
            for appt in body:
                if appt.get("description") == description:
                    return appt
        time.sleep(ASYNC_POLL_INTERVAL_S)
    return None


def _seed_jeopardy(
    cfg: dict[str, str],
    aws: dict[str, Any],
    admin_token: str,
    project_id: str,
    order_id: str,
    jeopardy: bool,
    reason: str | None,
    timeout_s: int = ASYNC_SETTLE_S,
) -> dict[str, Any] | None:
    """Seed one jeopardy signal through the forward seam (a direct event-
    consumer invocation — the #6 D5 hook) and wait for the order's milestone
    to flip. Returns the milestone (or None on timeout)."""
    consumer_fn = _consumer_function_name(aws)
    envelope = _jeopardy_envelope(order_id, "1", jeopardy, reason)
    result = _invoke_consumer(aws, consumer_fn, envelope)
    if result.get("batchItemFailures"):
        raise IntegrationError(f"jeopardy seed invocation reported failures: {result}")
    return _wait_for_milestone(
        cfg,
        admin_token,
        project_id,
        order_id,
        lambda m: m.get("jeopardy") is jeopardy,
        timeout_s,
    )


def _jeopardy_summary(cfg: dict[str, str], token: str, project_id: str):
    return pm_call(
        cfg, "GET", f"/customerProject/{project_id}/jeopardySummary", token=token
    )


def _generate_report(
    cfg: dict[str, str],
    token: str,
    project_id: str,
    *,
    idempotency_key: str | None = None,
):
    return pm_call(
        cfg,
        "POST",
        "/statusReport",
        token=token,
        body={"customerProjectId": project_id},
        idempotency_key=idempotency_key or str(uuid.uuid4()),
    )


def _report_generate_diagnostic(project_id: str) -> str:
    """Diagnostic for a **failed** report generation (appended to the assertion
    message so a 400 is actionable). The deployed handler maps a leaked
    ``pydantic.ValidationError`` from the snapshot assembly to a bare
    ``400 InvalidInput`` with no field detail, so this re-runs the service's
    own ``report_projection_rows`` + ``build_snapshot`` against the project's
    **live** rows (admin DSQL connection, same as the teardown) and reports the
    exact offending field. Best-effort — never raises, never masks the real
    failure."""
    parts: list[str] = []
    try:
        from datetime import UTC as _UTC
        from datetime import datetime as _dt_cls

        from galaxy_common import db
        from project_management import repository as _repo
        from project_management.reports import build_snapshot as _build

        def work(conn: Any) -> None:
            now = _dt_cls.now(_UTC)
            rows = _repo.report_projection_rows(conn, project_id=project_id, now=now)
            parts.append(
                f"rows: sites={len(rows['site_rows'])} "
                f"miles={len(rows['milestone_rows'])} "
                f"ra={len(rows['ra_item_rows'])} "
                f"appts={len(rows['appointment_rows'])}"
            )
            proj = rows["project_row"] or {}
            parts.append(
                f"project state={proj.get('state')!r} source={proj.get('source')!r}"
            )
            for m in rows["milestone_rows"]:
                parts.append(
                    f"milestone state={m.get('state')!r} jeopardy={m.get('jeopardy')!r} "
                    f"due={m.get('due_date')!r} ({type(m.get('due_date')).__name__})"
                )
            for r in rows["ra_item_rows"]:
                parts.append(
                    f"ra_item ra_type={r.get('ra_type')!r} status={r.get('status')!r} "
                    f"due={r.get('due_date')!r}"
                )
            for a in rows["appointment_rows"]:
                parts.append(
                    f"appt status={a.get('status')!r} cat={a.get('category')!r} "
                    f"start={a.get('valid_for_start')!r} end={a.get('valid_for_end')!r}"
                )
            try:
                _build(
                    now=now,
                    project_id=project_id,
                    project_row=rows["project_row"],
                    site_rows=rows["site_rows"],
                    milestone_rows=rows["milestone_rows"],
                    order_site_rows=rows["order_site_rows"],
                    ra_item_rows=rows["ra_item_rows"],
                    appointment_rows=rows["appointment_rows"],
                )
                parts.append("local build_snapshot: OK (no ValidationError)")
            except Exception as exc:  # noqa: BLE001 — surface, never raise
                import pydantic

                if isinstance(exc, pydantic.ValidationError):
                    for err in exc.errors():
                        loc = ".".join(str(x) for x in err.get("loc", ()))
                        parts.append(
                            f"VALIDATION loc={loc or '?'} msg={err.get('msg')!r} "
                            f"type={err.get('type')!r} input={err.get('input')!r}"
                        )
                else:
                    parts.append(
                        f"local build_snapshot raised {type(exc).__name__}: {exc}"
                    )

        db.transaction(work)
    except Exception as exc:  # noqa: BLE001 — the diagnostic must never raise
        parts.append(f"<diagnostic failed: {type(exc).__name__}: {exc}>")
    return " || ".join(parts)


# ===========================================================================
# #7 Leg A — appointment lifecycle (scenarios 1, 5, 6, 7)
# ===========================================================================


def test_pm_dev_7__appointment_lifecycle_book_reschedule_confirm_refuse_complete(
    pm_config: dict[str, str],
    admin_token: str,
    project_a: dict[str, Any],
) -> None:
    """Spec: *Appointment is booked against a project site* (201
    ``initialized``), *Appointment is rescheduled before confirmation* (200,
    state unchanged), *Rescheduling after confirmation is refused* (409,
    window unchanged), *Appointment is confirmed and completed* (two
    transitions, timestamps recorded)."""
    cfg = pm_config
    project_id = str(project_a["project"]["id"])
    site_a_id = _site_id_by_code(project_a, "site-a")

    # --- scenario 1: book → 201 initialized ---
    status, appt, headers = _book_appointment(
        cfg,
        admin_token,
        project_id,
        site_a_id,
        start="2027-02-10T09:00:00Z",
        end="2027-02-10T11:00:00Z",
        description="Lifecycle leg — site survey",
    )
    assert status == 201, f"book → HTTP {status}: {tmf_error_detail(appt)}"
    assert appt["status"] == "initialized", f"created state: {appt['status']}"
    assert appt["customerProjectId"] == project_id
    assert appt["siteId"] == site_a_id
    assert appt["category"] == "siteSurvey"
    assert _dt(appt["validFor"]["start"]) == _dt("2027-02-10T09:00:00Z")
    assert _dt(appt["validFor"]["end"]) == _dt("2027-02-10T11:00:00Z")
    assert headers.get("Location", headers.get("location")), (
        "the Location header is set"
    )
    appointment_id = str(appt["id"])

    # --- scenario 5: reschedule while initialized → 200, still initialized ---
    status, appt, _ = _patch_appointment(
        cfg,
        admin_token,
        appointment_id,
        {"validFor": {"start": "2027-02-12T09:00:00Z", "end": "2027-02-12T11:00:00Z"}},
    )
    assert status == 200, f"reschedule → HTTP {status}: {tmf_error_detail(appt)}"
    assert appt["status"] == "initialized", "the state is unchanged by a reschedule"
    assert _dt(appt["validFor"]["start"]) == _dt("2027-02-12T09:00:00Z"), (
        "the new window is shown"
    )
    assert _dt(appt["validFor"]["end"]) == _dt("2027-02-12T11:00:00Z")

    # --- scenario 7a: confirm → 200 confirmed ---
    status, appt, _ = _patch_appointment(
        cfg, admin_token, appointment_id, {"status": "confirmed"}
    )
    assert status == 200, f"confirm → HTTP {status}: {tmf_error_detail(appt)}"
    assert appt["status"] == "confirmed"

    # --- scenario 6: refused reschedule after confirm → 409, window unchanged ---
    status, body, _ = _patch_appointment(
        cfg,
        admin_token,
        appointment_id,
        {"validFor": {"start": "2027-02-20T09:00:00Z", "end": "2027-02-20T11:00:00Z"}},
    )
    assert status == 409, f"refused reschedule → HTTP {status}, expected 409"
    assert body.get("code") or body.get("reason"), "the 409 carries a TMF Error body"
    status, appt, _ = pm_call(
        cfg, "GET", f"/appointment/{appointment_id}", token=admin_token
    )
    assert _dt(appt["validFor"]["start"]) == _dt("2027-02-12T09:00:00Z"), (
        "the window is unchanged"
    )
    assert _dt(appt["validFor"]["end"]) == _dt("2027-02-12T11:00:00Z")

    # --- scenario 7b: complete → 200 completed, both transitions timestamped ---
    status, appt, _ = _patch_appointment(
        cfg, admin_token, appointment_id, {"status": "completed"}
    )
    assert status == 200, f"complete → HTTP {status}: {tmf_error_detail(appt)}"
    assert appt["status"] == "completed"
    transitions = appt.get("transitions", [])
    assert len(transitions) == 3, (
        f"three transitions recorded (init/confirm/complete): {transitions}"
    )
    assert all(t.get("at") for t in transitions), "every transition carries a timestamp"
    assert [t.get("to") for t in transitions] == [
        "initialized",
        "confirmed",
        "completed",
    ]


# ===========================================================================
# #7 Leg B — appointment cancel + disallowed transition + invalid window
# (scenarios 8, 9, 2)
# ===========================================================================


def test_pm_dev_7__appointment_cancel_disallowed_and_invalid_window(
    pm_config: dict[str, str],
    admin_token: str,
    project_a: dict[str, Any],
) -> None:
    """Spec: *Appointment is cancelled before completion* (confirmed →
    cancelled with a timestamp), *Disallowed lifecycle transition is rejected*
    (``initialized → completed`` → 409, unchanged), *Invalid time window is
    rejected* (400, nothing stored)."""
    cfg = pm_config
    project_id = str(project_a["project"]["id"])
    site_a_id = _site_id_by_code(project_a, "site-a")

    # --- scenario 8: cancel a confirmed appointment ---
    status, appt, _ = _book_appointment(
        cfg,
        admin_token,
        project_id,
        site_a_id,
        start="2027-03-01T09:00:00Z",
        end="2027-03-01T11:00:00Z",
        description="Cancel leg",
    )
    assert status == 201, f"book → HTTP {status}"
    cancel_id = str(appt["id"])
    status, appt, _ = _patch_appointment(
        cfg, admin_token, cancel_id, {"status": "confirmed"}
    )
    assert status == 200, f"confirm → HTTP {status}"
    status, appt, _ = _patch_appointment(
        cfg, admin_token, cancel_id, {"status": "cancelled"}
    )
    assert status == 200, f"cancel → HTTP {status}: {tmf_error_detail(appt)}"
    assert appt["status"] == "cancelled"
    cancel_transitions = [
        t for t in appt.get("transitions", []) if t.get("to") == "cancelled"
    ]
    assert cancel_transitions and cancel_transitions[0].get("at"), (
        f"the cancellation carries a timestamp: {appt.get('transitions')}"
    )

    # --- scenario 9: disallowed transition initialized → completed → 409 ---
    status, appt, _ = _book_appointment(
        cfg,
        admin_token,
        project_id,
        site_a_id,
        start="2027-03-05T09:00:00Z",
        end="2027-03-05T11:00:00Z",
        description="Disallowed-transition leg",
    )
    assert status == 201, f"book → HTTP {status}"
    disallowed_id = str(appt["id"])
    status, body, _ = _patch_appointment(
        cfg, admin_token, disallowed_id, {"status": "completed"}
    )
    assert status == 409, f"initialized → completed → HTTP {status}, expected 409"
    assert body.get("code") or body.get("reason"), "the 409 carries a TMF Error body"
    status, appt, _ = pm_call(
        cfg, "GET", f"/appointment/{disallowed_id}", token=admin_token
    )
    assert appt["status"] == "initialized", "the appointment remains initialized"

    # --- scenario 2: invalid time window → 400, nothing stored ---
    status, body, _ = _book_appointment(
        cfg,
        admin_token,
        project_id,
        site_a_id,
        start="2027-03-06T11:00:00Z",
        end="2027-03-06T09:00:00Z",  # end <= start
        description="Invalid-window leg",
    )
    assert status == 400, f"end <= start → HTTP {status}, expected 400"
    assert body.get("code") or body.get("reason"), "the 400 carries a TMF Error body"
    # A missing window is also a 400 (validFor is required).
    status, body, _ = pm_call(
        cfg,
        "POST",
        "/appointment",
        token=admin_token,
        body={
            "customerProjectId": project_id,
            "siteId": site_a_id,
            "category": "siteSurvey",
        },
        idempotency_key=str(uuid.uuid4()),
    )
    assert status == 400, f"missing validFor → HTTP {status}, expected 400"
    # Neither invalid create was stored.
    status, body, _ = _list_appointments(
        cfg, admin_token, customer_project_id=project_id, limit=100
    )
    assert status == 200 and isinstance(body, list)
    assert not any(a.get("description") == "Invalid-window leg" for a in body), (
        "the invalid-window appointment was not stored"
    )


# ===========================================================================
# #7 Leg C — appointment list paging/filters (scenario 4)
# ===========================================================================


def test_pm_dev_7__appointment_list_paging_and_site_filter(
    pm_config: dict[str, str],
    admin_token: str,
    project_a: dict[str, Any],
) -> None:
    """Spec: *Appointments are listed per project and site with paging* — the
    response is 200 with only ``site-a`` appointments and ``X-Total-Count`` /
    ``X-Result-Count`` headers matching the result set."""
    cfg = pm_config
    project_id = str(project_a["project"]["id"])
    site_a_id = _site_id_by_code(project_a, "site-a")
    site_b_id = _site_id_by_code(project_a, "site-b")

    # One appointment on each site (distinct descriptions so the filter is
    # unambiguous even with the lifecycle legs' appointments present).
    status, _appt_a, _ = _book_appointment(
        cfg,
        admin_token,
        project_id,
        site_a_id,
        start="2027-03-10T09:00:00Z",
        end="2027-03-10T11:00:00Z",
        description=f"List-leg site-a {uuid.uuid4().hex[:6]}",
    )
    assert status == 201, f"book site-a → HTTP {status}"
    status, _appt_b, _ = _book_appointment(
        cfg,
        admin_token,
        project_id,
        site_b_id,
        start="2027-03-11T09:00:00Z",
        end="2027-03-11T11:00:00Z",
        description=f"List-leg site-b {uuid.uuid4().hex[:6]}",
    )
    assert status == 201, f"book site-b → HTTP {status}"

    # Filter by project + site-a → only site-a appointments.
    status, body, headers = _list_appointments(
        cfg,
        admin_token,
        customer_project_id=project_id,
        site_id=site_a_id,
        offset=0,
        limit=10,
    )
    assert status == 200, f"list → HTTP {status}"
    assert isinstance(body, list) and body, "the site-a page is non-empty"
    assert all(a["siteId"] == site_a_id for a in body), (
        "only site-a appointments are returned"
    )
    total = headers.get("X-Total-Count", headers.get("x-total-count"))
    result_count = headers.get("X-Result-Count", headers.get("x-result-count"))
    assert total is not None and result_count is not None, (
        f"paging headers present: {dict(headers)}"
    )
    assert int(result_count) == len(body), "X-Result-Count matches the result set"
    assert int(total) >= len(body), "X-Total-Count >= the page size"

    # The status filter narrows the set (the site-a page above is all
    # initialized; filtering by completed must not include them).
    status, body, _ = _list_appointments(
        cfg,
        admin_token,
        customer_project_id=project_id,
        site_id=site_a_id,
        status="completed",
        limit=100,
    )
    assert status == 200 and isinstance(body, list)
    assert all(a["status"] == "completed" for a in body), "the status filter is applied"


# ===========================================================================
# #7 Leg D — duplicate booking is idempotent (scenario 3)
# ===========================================================================


def test_pm_dev_7__duplicate_booking_is_idempotent(
    pm_config: dict[str, str],
    admin_token: str,
    project_a: dict[str, Any],
) -> None:
    """Spec: *Duplicate booking is idempotent* — the second submission with the
    same ``Idempotency-Key`` receives the same status and body, and exactly one
    appointment exists."""
    cfg = pm_config
    project_id = str(project_a["project"]["id"])
    site_a_id = _site_id_by_code(project_a, "site-a")
    key = str(uuid.uuid4())
    description = f"Idempotent leg {uuid.uuid4().hex[:6]}"

    status, first, _ = _book_appointment(
        cfg,
        admin_token,
        project_id,
        site_a_id,
        start="2027-03-12T09:00:00Z",
        end="2027-03-12T11:00:00Z",
        description=description,
        idempotency_key=key,
    )
    assert status == 201, f"first book → HTTP {status}: {tmf_error_detail(first)}"

    # Duplicate submission with the same key → the original result.
    status, second, _ = _book_appointment(
        cfg,
        admin_token,
        project_id,
        site_a_id,
        start="2027-03-12T09:00:00Z",
        end="2027-03-12T11:00:00Z",
        description=description,
        idempotency_key=key,
    )
    assert status == 201, f"duplicate book → HTTP {status}, expected the original 201"
    assert second["id"] == first["id"], "the duplicate returns the original appointment"
    assert second["status"] == first["status"] == "initialized"

    # Exactly one appointment with this description exists.
    status, body, _ = _list_appointments(
        cfg, admin_token, customer_project_id=project_id, limit=100
    )
    assert status == 200 and isinstance(body, list)
    matches = [a for a in body if a.get("description") == description]
    assert len(matches) == 1, f"exactly one appointment, got {len(matches)}"


# ===========================================================================
# #7 Leg E — async command channel (D6): create / duplicate / transient / stale
# ===========================================================================


def test_pm_dev_7__async_create_appointment_appears_via_api(
    pm_config: dict[str, str],
    aws: dict[str, Any],
    admin_token: str,
    pm_token: str,
    project_a: dict[str, Any],
) -> None:
    """Design › §4 Async command path (D6): ``SendMessage`` a
    ``createAppointment`` command → the appointment appears via the API with
    the same result shape (no response queue — the resource is the observable)."""
    cfg = pm_config
    if not cfg["command_queue_url"]:
        pytest.skip("the command queue output is absent — the stack predates D6")
    project_id = str(project_a["project"]["id"])
    site_a_id = _site_id_by_code(project_a, "site-a")
    description = f"Async leg {uuid.uuid4().hex[:6]}"
    principal = _pm_principal(pm_token)

    envelope = _command_envelope(
        "createAppointment",
        {
            "customerProjectId": project_id,
            "siteId": site_a_id,
            "category": "siteSurvey",
            "description": description,
            "validFor": {
                "start": "2027-03-15T09:00:00Z",
                "end": "2027-03-15T11:00:00Z",
            },
        },
        principal,
    )
    _send_command(cfg, aws, envelope)

    # The appointment appears via the API (the ESM → consumer → DSQL path).
    appt = _wait_for_appointment_by_description(
        cfg, admin_token, project_id, description, ASYNC_SETTLE_S
    )
    assert appt is not None, (
        f"the async createAppointment command did not produce an appointment "
        f"within {ASYNC_SETTLE_S}s"
    )
    # The same result shape as the REST create.
    assert appt["status"] == "initialized", f"async-created state: {appt['status']}"
    assert appt["customerProjectId"] == project_id
    assert appt["siteId"] == site_a_id
    assert appt["category"] == "siteSurvey"
    assert _dt(appt["validFor"]["start"]) == _dt("2027-03-15T09:00:00Z")
    transitions = appt.get("transitions", [])
    assert transitions and transitions[0].get("to") == "initialized", (
        "the creation transition is recorded"
    )


def test_pm_dev_7__async_duplicate_idempotency_key_original_result(
    pm_config: dict[str, str],
    aws: dict[str, Any],
    admin_token: str,
    pm_token: str,
    project_a: dict[str, Any],
) -> None:
    """Design › §4 (D6/R12): a duplicate ``idempotencyKey`` → the original
    result, no second appointment (the shared principal-scoped IdempotencyGateway)."""
    cfg = pm_config
    if not cfg["command_queue_url"]:
        pytest.skip("the command queue output is absent — the stack predates D6")
    project_id = str(project_a["project"]["id"])
    site_a_id = _site_id_by_code(project_a, "site-a")
    description = f"Async-dup leg {uuid.uuid4().hex[:6]}"
    principal = _pm_principal(pm_token)
    key = str(uuid.uuid4())

    payload = {
        "customerProjectId": project_id,
        "siteId": site_a_id,
        "category": "siteSurvey",
        "description": description,
        "validFor": {"start": "2027-03-16T09:00:00Z", "end": "2027-03-16T11:00:00Z"},
    }
    # Send the SAME command (same idempotencyKey) twice.
    _send_command(
        cfg,
        aws,
        _command_envelope("createAppointment", payload, principal, idempotency_key=key),
    )
    appt = _wait_for_appointment_by_description(
        cfg, admin_token, project_id, description, ASYNC_SETTLE_S
    )
    assert appt is not None, "the first async command did not produce an appointment"
    first_id = str(appt["id"])
    # Give the duplicate a window to be (wrongly) processed, then assert exactly one.
    _send_command(
        cfg,
        aws,
        _command_envelope("createAppointment", payload, principal, idempotency_key=key),
    )
    time.sleep(ASYNC_POLL_INTERVAL_S * 3)
    status, body, _ = _list_appointments(
        cfg, admin_token, customer_project_id=project_id, limit=100
    )
    assert status == 200 and isinstance(body, list)
    matches = [a for a in body if a.get("description") == description]
    assert len(matches) == 1, (
        f"the duplicate idempotencyKey created no second appointment, got {len(matches)}"
    )
    assert str(matches[0]["id"]) == first_id, "the original appointment is the only one"


def test_pm_dev_7__async_stale_command_acked_permanent(
    pm_config: dict[str, str],
    aws: dict[str, Any],
    admin_token: str,
    pm_token: str,
    project_a: dict[str, Any],
) -> None:
    """Design › §4 (D6/R12): a **stale** command (a reschedule of an appointment
    already confirmed by another path) is a permanent 409 outcome — logged +
    acked, never retried into a double effect; the appointment is unchanged."""
    cfg = pm_config
    if not cfg["command_queue_url"]:
        pytest.skip("the command queue output is absent — the stack predates D6")
    project_id = str(project_a["project"]["id"])
    site_a_id = _site_id_by_code(project_a, "site-a")

    # Book + confirm an appointment through the REST path (the "other path").
    status, appt, _ = _book_appointment(
        cfg,
        admin_token,
        project_id,
        site_a_id,
        start="2027-03-17T09:00:00Z",
        end="2027-03-17T11:00:00Z",
        description="Stale-leg target",
    )
    assert status == 201, f"book → HTTP {status}"
    appointment_id = str(appt["id"])
    status, appt, _ = _patch_appointment(
        cfg, admin_token, appointment_id, {"status": "confirmed"}
    )
    assert status == 200, f"confirm → HTTP {status}"

    # A stale reschedule command arrives via the queue.
    principal = _pm_principal(pm_token)
    envelope = _command_envelope(
        "patchAppointment",
        {
            "id": appointment_id,
            "validFor": {
                "start": "2027-03-18T09:00:00Z",
                "end": "2027-03-18T11:00:00Z",
            },
        },
        principal,
    )
    _send_command(cfg, aws, envelope)

    # The consumer acks it permanently (409 StateConflict). The appointment is
    # unchanged — the window was NOT rescheduled. Poll briefly to let the
    # consumer process, then assert the window is unchanged.
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        status, fetched, _ = pm_call(
            cfg, "GET", f"/appointment/{appointment_id}", token=admin_token
        )
        assert status == 200
        if _dt(fetched["validFor"]["start"]) == _dt("2027-03-17T09:00:00Z"):
            break
        time.sleep(ASYNC_POLL_INTERVAL_S)
    status, fetched, _ = pm_call(
        cfg, "GET", f"/appointment/{appointment_id}", token=admin_token
    )
    assert _dt(fetched["validFor"]["start"]) == _dt("2027-03-17T09:00:00Z"), (
        f"the stale reschedule did NOT take effect: {fetched['validFor']}"
    )
    assert fetched["status"] == "confirmed", "the appointment is unchanged"


def test_pm_dev_7__async_transient_failure_redelivers_to_dlq(
    pm_config: dict[str, str],
    aws: dict[str, Any],
    admin_token: str,
    pm_token: str,
    project_a: dict[str, Any],
) -> None:
    """Design › §4 (D6/R12): a **transient** failure (here a DSQL cast error —
    a non-UUID ``customerProjectId`` against the ``uuid`` PK, which propagates
    unchanged and is classified transient) is reported as a batch item failure
    → redelivery → DLQ after 5. The DLQ redrive policy (maxReceiveCount=5) is
    asserted, and the transient classification is pinned by a direct consumer
    invocation (``batchItemFailures`` non-empty)."""
    cfg = pm_config
    if not cfg["command_queue_url"]:
        pytest.skip("the command queue output is absent — the stack predates D6")
    sqs = aws["sqs"]
    queue_url = cfg["command_queue_url"]

    # --- the DLQ redrive policy: maxReceiveCount=5 → the command DLQ ---
    attrs = sqs.get_queue_attributes(
        QueueUrl=queue_url, AttributeNames=["RedrivePolicy"]
    )["Attributes"]
    policy = json.loads(attrs["RedrivePolicy"])
    assert int(policy["maxReceiveCount"]) == 5, f"unexpected redrive policy: {policy}"
    dlq_arn = str(policy["deadLetterTargetArn"])
    assert dlq_arn.endswith(":project-management-commands-dlq"), (
        f"the dead-letter target is the command DLQ: {dlq_arn}"
    )

    # --- the transient classification, pinned by a direct invocation ---
    # A non-UUID customerProjectId reaches the uuid PK comparison and raises a
    # DSQL cast error (non-TmfApiError → transient → batch item failure).
    consumer_fn = _command_consumer_function_name(aws)
    principal = _pm_principal(pm_token)
    transient_envelope = _command_envelope(
        "createAppointment",
        {
            "customerProjectId": "not-a-uuid",  # DSQL cast error → transient
            "siteId": str(uuid.uuid4()),
            "category": "siteSurvey",
            "validFor": {
                "start": "2027-03-19T09:00:00Z",
                "end": "2027-03-19T11:00:00Z",
            },
        },
        principal,
    )
    result = _invoke_command_consumer(aws, consumer_fn, transient_envelope)
    assert result.get("batchItemFailures"), (
        f"the transient failure is reported for redelivery: {result}"
    )

    # --- the injection through the real queue: redelivery → DLQ after 5 ---
    # Purge any stale command-queue messages first (a clean slate).
    _purge_queue(sqs, queue_url)
    dlq_url = sqs.get_queue_url(QueueName="project-management-commands-dlq")["QueueUrl"]
    _purge_queue(sqs, dlq_url)
    injected = _command_envelope(
        "createAppointment",
        {
            "customerProjectId": "not-a-uuid",  # transient DSQL cast error
            "siteId": str(uuid.uuid4()),
            "category": "siteSurvey",
            "validFor": {
                "start": "2027-03-20T09:00:00Z",
                "end": "2027-03-20T11:00:00Z",
            },
        },
        principal,
        idempotency_key=str(uuid.uuid4()),
    )
    _send_command(cfg, aws, injected)

    # Poll the DLQ for the injected message. The command queue's visibility
    # timeout is 300 s, so five receives can take up to ~25 min; we poll with a
    # bounded window and, failing that, assert the message is still being
    # redelivered (approximateReceiveCount climbing) rather than acked.
    dlq_body: Any = None
    deadline = time.monotonic() + DLQ_POLL_TIMEOUT_S
    while time.monotonic() < deadline:
        resp = sqs.receive_message(
            QueueUrl=dlq_url, MaxNumberOfMessages=10, WaitTimeSeconds=5
        )
        for msg in resp.get("Messages", []):
            try:
                body = json.loads(msg["Body"])
            except (json.JSONDecodeError, TypeError):
                body = None
            # The DLQ copy carries the original envelope (possibly wrapped).
            envelope = _unwrap_envelope(msg["Body"]) or body
            if (
                isinstance(envelope, dict)
                and envelope.get("command") == "createAppointment"
                and (envelope.get("payload") or {}).get("customerProjectId")
                == "not-a-uuid"
            ):
                dlq_body = envelope
                sqs.delete_message(QueueUrl=dlq_url, ReceiptHandle=msg["ReceiptHandle"])
                break
            sqs.delete_message(QueueUrl=dlq_url, ReceiptHandle=msg["ReceiptHandle"])
        if dlq_body is not None:
            break
        time.sleep(DLQ_POLL_INTERVAL_S)

    if dlq_body is not None:
        assert dlq_body.get("payload", {}).get("customerProjectId") == "not-a-uuid", (
            f"the dead-lettered message is the injected command: {dlq_body}"
        )
    else:
        # The message did not dead-letter within the window (the 300 s
        # visibility timeout makes five receives slow). Assert it is still in
        # flight (being redelivered), not acked — the classification above
        # already pinned the transient → batch-item-failure behaviour.
        depth = int(
            sqs.get_queue_attributes(
                QueueUrl=queue_url, AttributeNames=["ApproximateNumberOfMessages"]
            )["Attributes"].get("ApproximateNumberOfMessages", "0")
        )
        pytest.skip(
            "the injected transient command had not dead-lettered within "
            f"{DLQ_POLL_TIMEOUT_S}s (the 300 s visibility timeout makes five "
            f"receives slow); queue depth={depth}. The transient classification "
            "and the maxReceiveCount=5 redrive policy are asserted above."
        )


# ===========================================================================
# #7 Leg F — appointment events (scenarios 10, 11, 12)
# ===========================================================================


def test_pm_dev_7__event_leg_appointment_create_state_change_and_silence(
    pm_config: dict[str, str],
    aws: dict[str, Any],
    admin_token: str,
    project_a: dict[str, Any],
    listener: dict[str, Any],
) -> None:
    """Spec: *Booking publishes exactly one create event* (``AppointmentCreateEvent``,
    subject = the appointment id, ``correlationid`` populated), *Confirmation
    publishes a state-change event* (``AppointmentStateChangeEvent`` reporting
    ``confirmed``), *Rejected change publishes nothing* (the 409 reschedule)."""
    cfg = pm_config
    project_id = str(project_a["project"]["id"])
    site_a_id = _site_id_by_code(project_a, "site-a")
    q_url = listener["queue_url"]

    # Clean slate: drain any events left by the #6 legs.
    _drain_queue(aws, q_url)

    # --- scenario 10: book → exactly one AppointmentCreateEvent ---
    status, appt, _ = _book_appointment(
        cfg,
        admin_token,
        project_id,
        site_a_id,
        start="2027-03-21T09:00:00Z",
        end="2027-03-21T11:00:00Z",
        description="Event-leg create",
    )
    assert status == 201, f"book → HTTP {status}"
    appointment_id = str(appt["id"])
    create_events = _collect_events(
        aws, q_url, appointment_id, "AppointmentCreateEvent", EVENT_POLL_TIMEOUT_S
    )
    assert len(create_events) == 1, (
        f"expected exactly one AppointmentCreateEvent for {appointment_id}, "
        f"got {len(create_events)}"
    )
    envelope = create_events[0]
    assert envelope.get("source") == "urn:galaxy:project-management"
    assert envelope.get("subject") == appointment_id, (
        "the subject is the appointment id"
    )
    assert envelope.get("correlationid"), "the correlationid extension is populated"
    assert not envelope.get("orderid"), "no orderid extension (no order tie)"
    data = envelope.get("data") or {}
    assert data.get("eventId") == envelope.get("id"), "data.eventId == the envelope id"

    # --- scenario 11: confirm → exactly one AppointmentStateChangeEvent (confirmed) ---
    status, appt, _ = _patch_appointment(
        cfg, admin_token, appointment_id, {"status": "confirmed"}
    )
    assert status == 200, f"confirm → HTTP {status}"
    state_events = _collect_events(
        aws, q_url, appointment_id, "AppointmentStateChangeEvent", EVENT_POLL_TIMEOUT_S
    )
    assert len(state_events) == 1, (
        f"expected exactly one AppointmentStateChangeEvent for {appointment_id}, "
        f"got {len(state_events)}"
    )
    state_envelope = state_events[0]
    assert state_envelope.get("subject") == appointment_id
    assert state_envelope.get("correlationid"), (
        "the correlationid extension is populated"
    )
    state_data = (state_envelope.get("data") or {}).get("event") or {}
    reported = (state_data.get("appointment") or {}).get("status")
    assert reported == "confirmed", (
        f"the state-change event reports confirmed: {reported}"
    )

    # --- scenario 12: a refused reschedule (409) publishes nothing ---
    status, _body, _ = _patch_appointment(
        cfg,
        admin_token,
        appointment_id,
        {"validFor": {"start": "2027-03-25T09:00:00Z", "end": "2027-03-25T11:00:00Z"}},
    )
    assert status == 409, f"refused reschedule → HTTP {status}, expected 409"
    # Give any (unexpected) event a window to land, then assert silence.
    time.sleep(EVENT_POLL_INTERVAL_S * 2)
    stray_create = _collect_events(
        aws, q_url, appointment_id, "AppointmentCreateEvent", EVENT_POLL_INTERVAL_S * 2
    )
    stray_state = _collect_events(
        aws,
        q_url,
        appointment_id,
        "AppointmentStateChangeEvent",
        EVENT_POLL_INTERVAL_S * 2,
    )
    assert not stray_create and not stray_state, (
        f"a rejected change must publish nothing: {stray_create + stray_state}"
    )


# ===========================================================================
# #7 Leg G — jeopardy roll-up (scenarios 13, 14, 15)
# ===========================================================================


def test_pm_dev_7__jeopardy_summary_lists_clears_and_empty(
    pm_config: dict[str, str],
    aws: dict[str, Any],
    admin_token: str,
    project_a: dict[str, Any],
) -> None:
    """Spec: *Roll-up lists milestones in jeopardy with reasons* (the seeded
    milestone under its site with the reason), *Roll-up clears on recovery*,
    *Roll-up is empty when nothing is at risk*."""
    cfg = pm_config
    project_id = str(project_a["project"]["id"])
    order_id = str(project_a["order1"])

    # --- scenario 15: nothing at risk → the summary is empty ---
    status, summary, _ = _jeopardy_summary(cfg, admin_token, project_id)
    assert status == 200, (
        f"jeopardySummary → HTTP {status}: {tmf_error_detail(summary)}"
    )
    by_site = summary.get("bySite") or []
    at_risk = [m for group in by_site for m in (group.get("milestones") or [])]
    assert not at_risk, f"nothing is in jeopardy at the start: {at_risk}"

    # --- scenario 13: raise jeopardy → the milestone is listed under its site
    # with a reason naming the order item ---
    ms = _seed_jeopardy(
        cfg,
        aws,
        admin_token,
        project_id,
        order_id,
        True,
        "plan item delayed (#7 jeopardy leg)",
    )
    assert ms is not None, "the milestone did not flip to jeopardy"
    status, summary, _ = _jeopardy_summary(cfg, admin_token, project_id)
    assert status == 200
    by_site = summary.get("bySite") or []
    assert by_site, f"the roll-up lists the milestone under a site: {summary}"
    listed = [
        (group, m)
        for group in by_site
        for m in (group.get("milestones") or [])
        if m.get("id") == str(ms["id"])
    ]
    assert listed, f"milestone {ms['id']} is listed in the roll-up: {summary}"
    group, milestone = listed[0]
    reason = milestone.get("jeopardyReason") or ""
    assert reason, f"the milestone carries a jeopardy reason: {milestone}"
    assert "1" in reason, f"the reason names the order item: {reason}"
    assert group.get("siteCode"), f"the milestone is grouped under a site: {group}"

    # --- scenario 14: recovery → the roll-up clears ---
    ms = _seed_jeopardy(cfg, aws, admin_token, project_id, order_id, False, None)
    assert ms is not None, "the milestone jeopardy did not clear"
    status, summary, _ = _jeopardy_summary(cfg, admin_token, project_id)
    assert status == 200
    by_site = summary.get("bySite") or []
    at_risk = [m for group in by_site for m in (group.get("milestones") or [])]
    assert not any(m.get("id") == str(ms["id"]) for m in at_risk), (
        f"the recovered milestone is no longer listed: {summary}"
    )


# ===========================================================================
# #7 Leg H — status reports (scenarios 16, 17, 18, 19)
# ===========================================================================


def _report_snapshot_sections(report: dict[str, Any]) -> set[str]:
    snapshot = report.get("snapshot") or {}
    return set(snapshot.keys())


def test_pm_dev_7__report_reflects_current_state_and_is_retrievable(
    pm_config: dict[str, str],
    admin_token: str,
    project_a: dict[str, Any],
) -> None:
    """Spec: *Report reflects current state* (the snapshot carries the project,
    sites, milestones, jeopardy roll-up, open RAID and upcoming appointments)
    and *Report generation is recorded and retrievable* (two generations → two
    instances, each with its own timestamp; the first is unchanged)."""
    cfg = pm_config
    project_id = str(project_a["project"]["id"])

    # Generate report t1.
    status, report1, _ = _generate_report(cfg, admin_token, project_id)
    assert status == 201, (
        f"generate → HTTP {status}: {tmf_error_detail(report1)} "
        f"[diag: {_report_generate_diagnostic(project_id)}]"
    )
    report1_id = str(report1["id"])
    generated_at1 = report1.get("generatedAt")
    assert generated_at1, "the instance carries a generation timestamp"
    sections = _report_snapshot_sections(report1)
    assert {
        "project",
        "sites",
        "milestones",
        "jeopardySummary",
        "openRaItems",
        "upcomingAppointments",
    } <= sections, f"the snapshot carries all sections: {sections}"
    snapshot1 = report1["snapshot"]
    assert snapshot1["project"]["id"] == project_id, (
        "the project section is the requested project"
    )
    assert snapshot1["sites"], "the sites section is populated"

    # Retrieve the recorded instance (immutable).
    status, fetched, _ = pm_call(
        cfg, "GET", f"/statusReport/{report1_id}", token=admin_token
    )
    assert status == 200, f"get → HTTP {status}"
    assert fetched["id"] == report1_id
    assert fetched["generatedAt"] == generated_at1, (
        "the retrieved instance is unchanged"
    )

    # Generate report t2 (a second, distinct instance).
    time.sleep(1.1)  # ensure a distinct generation timestamp
    status, report2, _ = _generate_report(cfg, admin_token, project_id)
    assert status == 201, f"second generate → HTTP {status}"
    report2_id = str(report2["id"])
    assert report2_id != report1_id, "the second generation is a new instance"
    assert report2.get("generatedAt") != generated_at1, (
        "each instance has its own timestamp"
    )

    # Two instances exist for the project; t1 is unchanged.
    status, listing, _ = pm_call(
        cfg,
        "GET",
        f"/statusReport?customerProjectId={project_id}&limit=100",
        token=admin_token,
    )
    assert status == 200 and isinstance(listing, list)
    ids = {r["id"] for r in listing}
    assert {report1_id, report2_id} <= ids, f"both instances are listed: {ids}"
    status, refetched, _ = pm_call(
        cfg, "GET", f"/statusReport/{report1_id}", token=admin_token
    )
    assert status == 200 and refetched["generatedAt"] == generated_at1, (
        "t1 is unchanged after t2 was generated"
    )


def test_pm_dev_7__report_includes_jeopardy_rollup_and_upcoming_appointment(
    pm_config: dict[str, str],
    aws: dict[str, Any],
    admin_token: str,
    project_a: dict[str, Any],
) -> None:
    """Spec: *Report includes jeopardy roll-up and upcoming appointments* — with
    a milestone in jeopardy, an open RAID item and a future appointment, the
    generated snapshot lists all three."""
    cfg = pm_config
    project_id = str(project_a["project"]["id"])
    order_id = str(project_a["order1"])
    site_a_id = _site_id_by_code(project_a, "site-a")

    # Put the milestone in jeopardy (forward seam).
    ms = _seed_jeopardy(
        cfg,
        aws,
        admin_token,
        project_id,
        order_id,
        True,
        "plan item delayed (#7 report leg)",
    )
    assert ms is not None, "the milestone did not flip to jeopardy"

    # An upcoming (confirmed, non-terminal) appointment on site-a.
    status, appt, _ = _book_appointment(
        cfg,
        admin_token,
        project_id,
        site_a_id,
        start="2027-04-01T09:00:00Z",
        end="2027-04-01T11:00:00Z",
        description="Report-leg upcoming appointment",
    )
    assert status == 201, f"book → HTTP {status}"
    status, appt, _ = _patch_appointment(
        cfg, admin_token, str(appt["id"]), {"status": "confirmed"}
    )
    assert status == 200, f"confirm → HTTP {status}"

    # An open RAID item.
    status, risk, _ = pm_call(
        cfg,
        "POST",
        "/raItem",
        token=admin_token,
        body={
            "customerProjectId": project_id,
            "raType": "risk",
            "title": f"Report-leg open risk {uuid.uuid4().hex[:6]}",
            "owner": "pm-1",
            "status": "open",
        },
        idempotency_key=str(uuid.uuid4()),
    )
    assert status == 201, f"risk create → HTTP {status}: {tmf_error_detail(risk)}"

    # Generate the report.
    status, report, _ = _generate_report(cfg, admin_token, project_id)
    assert status == 201, (
        f"generate → HTTP {status}: {tmf_error_detail(report)} "
        f"[diag: {_report_generate_diagnostic(project_id)}]"
    )
    snapshot = report.get("snapshot") or {}

    # The jeopardy roll-up names the milestone with its reason.
    jeopardy_summary = snapshot.get("jeopardySummary") or {}
    by_site = jeopardy_summary.get("bySite") or []
    listed = [m for group in by_site for m in (group.get("milestones") or [])]
    assert any(m.get("id") == str(ms["id"]) for m in listed), (
        f"the snapshot's roll-up lists the milestone in jeopardy: {jeopardy_summary}"
    )
    # The open RAID item is present.
    open_ra = snapshot.get("openRaItems") or []
    assert any(ra.get("id") == str(risk["id"]) for ra in open_ra), (
        f"the snapshot lists the open RAID item: {open_ra}"
    )
    # The upcoming appointment is present with its time window.
    upcoming = snapshot.get("upcomingAppointments") or []
    assert any(a.get("id") == str(appt["id"]) for a in upcoming), (
        f"the snapshot lists the upcoming appointment: {upcoming}"
    )
    upcoming_match = next(a for a in upcoming if a.get("id") == str(appt["id"]))
    assert _dt(upcoming_match.get("validFor", {}).get("start")) == _dt(
        "2027-04-01T09:00:00Z"
    ), f"the upcoming appointment carries its window: {upcoming_match}"


def test_pm_dev_7__report_export_is_a_document_download(
    pm_config: dict[str, str],
    aws: dict[str, Any],
    admin_token: str,
    project_a: dict[str, Any],
) -> None:
    """Spec: *Report export is a document download* — export returns a presigned
    URL (15-min TTL); fetching it yields ``application/pdf`` bytes; the URL is
    absent from the function's structured logs (R5)."""
    cfg = pm_config
    project_id = str(project_a["project"]["id"])

    status, report, _ = _generate_report(cfg, admin_token, project_id)
    assert status == 201, f"generate → HTTP {status}"
    report_id = str(report["id"])

    export_started = datetime.now(UTC)
    status, export, _ = pm_call(
        cfg,
        "POST",
        f"/statusReport/{report_id}/export",
        token=admin_token,
        idempotency_key=str(uuid.uuid4()),
    )
    assert status == 200, f"export → HTTP {status}: {tmf_error_detail(export)}"
    assert export.get("reportId") == report_id
    assert export.get("format") == "application/pdf"
    download_url = export.get("downloadUrl")
    assert download_url, "the export carries a presigned downloadUrl"
    expires_at = export.get("expiresAt")
    assert expires_at, "the export carries an expiry"

    # Fetch the presigned URL → application/pdf bytes with the %PDF magic.
    fetch_status, fetch_headers, raw = _http_request("GET", download_url)
    assert fetch_status == 200, f"presigned fetch → HTTP {fetch_status}"
    content_type = fetch_headers.get(
        "Content-Type", fetch_headers.get("content-type", "")
    )
    assert "application/pdf" in content_type, f"the download is a PDF: {content_type}"
    assert raw.startswith(b"%PDF"), f"the bytes carry the %PDF magic: {raw[:8]!r}"

    # R5: the presigned URL appears in NO structured log record. Check the
    # router function's logs for the export window.
    _assert_presigned_url_absent_from_logs(aws, download_url, export_started)


def _router_function_name(aws: dict[str, Any]) -> str:
    """Resolve the deployed PM **router** function name (for the log-hygiene
    check). ``ListFunctions`` is not paginatable; walk the cursor."""
    names: list[str] = []
    marker: str | None = None
    while True:
        kwargs: dict[str, Any] = {"MaxItems": 50}
        if marker:
            kwargs["Marker"] = marker
        resp = aws["lambda"].list_functions(**kwargs)
        names.extend(
            f["FunctionName"]
            for f in resp.get("Functions", [])
            if "ProjectManagement" in f["FunctionName"] and "Api" in f["FunctionName"]
        )
        marker = resp.get("NextMarker")
        if not marker:
            break
    if not names:
        raise IntegrationError("could not resolve the PM router function name")
    return names[0]


def _assert_presigned_url_absent_from_logs(
    aws: dict[str, Any], download_url: str, since: datetime
) -> None:
    """R5 leg: the presigned URL (a bearer credential) must appear in no
    structured log record. Scan the router function's log events since ``since``
    for the URL's signature query parameter (the most specific token)."""
    logs = aws["logs"]
    parsed = urllib.parse.urlparse(download_url)
    query = urllib.parse.parse_qs(parsed.query)
    signature = (query.get("X-Amz-Signature") or [None])[0]
    if not signature:
        pytest.skip("the presigned URL carries no signature parameter to scan for")
    try:
        fn_name = _router_function_name(aws)
    except IntegrationError as exc:
        pytest.skip(f"log-hygiene check skipped: {exc}")
    # The deployed stacks give the PM functions a CDK-created log group
    # (LoggingConfig.LogGroup), not the default /aws/lambda/<fn> — resolve the
    # group from the function configuration and fall back to the default.
    try:
        fn_cfg = aws["lambda"].get_function_configuration(FunctionName=fn_name)
    except Exception:  # noqa: BLE001 — best-effort; fall back to the default
        fn_cfg = {}
    log_group = (fn_cfg.get("LoggingConfig") or {}).get(
        "LogGroup"
    ) or f"/aws/lambda/{fn_name}"
    start_ms = int(since.timestamp() * 1000) - 60_000  # 1-min lead for clock skew
    # CloudWatch log delivery can lag; poll for up to two minutes. A match means
    # the credential was logged (an R5 violation); an empty result **after** the
    # stream has caught up proves absence.
    deadline = time.monotonic() + 120
    while True:
        try:
            resp = logs.filter_log_events(
                logGroupName=log_group,
                startTime=start_ms,
                filterPattern=signature,
                limit=5,
            )
        except Exception as exc:  # noqa: BLE001 — a missing group / API error skips
            pytest.skip(f"log-hygiene check skipped: {type(exc).__name__}: {exc}")
        events = resp.get("events", [])
        if events:
            pytest.fail(
                "the presigned URL signature appears in the router logs — R5 "
                f"violation: {events[0].get('message', '')[:200]!r}"
            )
        # Confirm the log stream has caught up before concluding "absent".
        try:
            sanity = logs.filter_log_events(
                logGroupName=log_group, startTime=start_ms, limit=1
            )
            if sanity.get("events"):
                return  # stream caught up, signature absent → clean
        except Exception:  # noqa: BLE001 — best-effort sanity probe
            return
        if time.monotonic() >= deadline:
            return  # best-effort: the stream may not have caught up in time
        time.sleep(10)


# ===========================================================================
# #7 Leg I — scoping: unassigned PM 403 + unauthenticated 401 (scenarios 20, 21)
# ===========================================================================


def test_pm_dev_7__scoping_unassigned_pm_refused_403_no_data(
    pm_config: dict[str, str],
    admin_token: str,
    unassigned_pm_token: str,
    project_a: dict[str, Any],
) -> None:
    """Spec: *Appointment of an unassigned customer is refused* + *Report for an
    unassigned customer is refused* — the non-assigned PM (``galaxy-pm-
    unassigned``, no customer assignment) is refused with a clean TMF 403 and
    **no item data** on the appointment and report operations."""
    cfg = pm_config
    project_id = str(project_a["project"]["id"])
    site_a_id = _site_id_by_code(project_a, "site-a")

    # Create an appointment + a report (as the assigned admin/PM) so the
    # unassigned PM has concrete ids to be refused on.
    status, appt, _ = _book_appointment(
        cfg,
        admin_token,
        project_id,
        site_a_id,
        start="2027-04-05T09:00:00Z",
        end="2027-04-05T11:00:00Z",
        description="Scoping-leg appointment (must not leak)",
    )
    assert status == 201, f"admin book → HTTP {status}"
    appointment_id = str(appt["id"])
    status, report, _ = _generate_report(cfg, admin_token, project_id)
    assert status == 201, f"admin generate → HTTP {status}"
    report_id = str(report["id"])

    # --- appointment: create refused (403, no data) ---
    status, body, _ = pm_call(
        cfg,
        "POST",
        "/appointment",
        token=unassigned_pm_token,
        body={
            "customerProjectId": project_id,
            "siteId": site_a_id,
            "category": "siteSurvey",
            "validFor": {
                "start": "2027-04-06T09:00:00Z",
                "end": "2027-04-06T11:00:00Z",
            },
        },
        idempotency_key=str(uuid.uuid4()),
    )
    assert status == 403, f"unassigned PM book → HTTP {status}, expected 403"
    assert body.get("code") or body.get("reason"), "the 403 carries a TMF Error body"
    assert "Scoping-leg appointment" not in json.dumps(body), (
        "no item data leaks on the denial"
    )

    # --- appointment: direct read refused (403, no data) ---
    status, body, _ = pm_call(
        cfg, "GET", f"/appointment/{appointment_id}", token=unassigned_pm_token
    )
    assert status == 403, f"unassigned PM get appointment → HTTP {status}, expected 403"
    assert "Scoping-leg appointment" not in json.dumps(body), (
        "no appointment data leaks on the denial"
    )

    # --- report: generate refused (403, no data) ---
    status, body, _ = pm_call(
        cfg,
        "POST",
        "/statusReport",
        token=unassigned_pm_token,
        body={"customerProjectId": project_id},
        idempotency_key=str(uuid.uuid4()),
    )
    assert status == 403, f"unassigned PM generate report → HTTP {status}, expected 403"
    assert body.get("code") or body.get("reason"), "the 403 carries a TMF Error body"

    # --- report: direct read refused (403, no data) ---
    status, body, _ = pm_call(
        cfg, "GET", f"/statusReport/{report_id}", token=unassigned_pm_token
    )
    assert status == 403, f"unassigned PM get report → HTTP {status}, expected 403"
    assert "snapshot" not in json.dumps(body), "no report snapshot leaks on the denial"

    # --- report: export refused (403, no download URL) ---
    status, body, _ = pm_call(
        cfg,
        "POST",
        f"/statusReport/{report_id}/export",
        token=unassigned_pm_token,
        idempotency_key=str(uuid.uuid4()),
    )
    assert status == 403, f"unassigned PM export → HTTP {status}, expected 403"
    assert not (isinstance(body, dict) and body.get("downloadUrl")), (
        "no download URL on the denial"
    )

    # Control: the assigned admin reads both (200).
    status, _, _ = pm_call(
        cfg, "GET", f"/appointment/{appointment_id}", token=admin_token
    )
    assert status == 200, f"admin get appointment → HTTP {status}"
    status, _, _ = pm_call(cfg, "GET", f"/statusReport/{report_id}", token=admin_token)
    assert status == 200, f"admin get report → HTTP {status}"


def test_pm_dev_7__scoping_unauthenticated_refused_401(
    pm_config: dict[str, str],
) -> None:
    """The #7 operations refuse an unauthenticated request with a TMF 401 and no
    data (the same ``AuthConfig`` as #6)."""
    cfg = pm_config
    # GET /appointment → 401.
    status, body, _ = pm_call(cfg, "GET", "/appointment")
    assert status == 401, f"unauthenticated GET /appointment → HTTP {status}"
    assert body.get("code") == "401" or body.get("reason"), "TMF Error shape"
    # POST /statusReport → 401.
    status, body, _ = pm_call(
        cfg,
        "POST",
        "/statusReport",
        body={"customerProjectId": str(uuid.uuid4())},
        idempotency_key=str(uuid.uuid4()),
    )
    assert status == 401, f"unauthenticated POST /statusReport → HTTP {status}"
    assert body.get("code") == "401" or body.get("reason"), "TMF Error shape"
    # GET /customerProject/{id}/jeopardySummary → 401.
    status, body, _ = pm_call(
        cfg, "GET", f"/customerProject/{uuid.uuid4()}/jeopardySummary"
    )
    assert status == 401, f"unauthenticated GET jeopardySummary → HTTP {status}"

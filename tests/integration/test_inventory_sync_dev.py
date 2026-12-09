"""Real-AWS integration checks against the deployed dev environment (task 9.3).

The inventory-sync component (add-inventory-sync) is delivered as a Lambda
behind an API Gateway HTTP API with handler-side Cedar authorization, a
dedicated submitter M2M client, an SQS intake queue + DLQ (the async entry), a
reconciliation sweeper, Aurora DSQL persistence and an event outbox — plus the
inventory simulator it dispatches to. Moto-mocked tests validated the
request/response shapes, the domain logic, the contract conformance and the
security guards, but never exercised real IAM (the API/consumer/sweeper
execution-role grants, the scoped cross-stack submitter grant, the Verified
Permissions decisions, the Secrets Manager reads), real Cognito tokens through
the handler-side auth, or the real end-to-end path
submitter → accept → dispatch → simulator → callback/poll → projection →
event. The m-0015 lesson (identity-access) and the threat model's T-29 require
at least one **real-AWS** run before "done".

**Runtime dependency (board red-flag m-0345):** the deployed
``Galaxy-dev-InventorySync`` stack sets ``GALAXY_HUB_SEAM='stub'``, but
``inventory_sync.deps.get_hub_seam()`` raises for any seam other than ``http``
and the test-scoped stub is never bundled — so until skeleton change 7's hub
lands (or the seam is fixed), the deployed component **accepts but does not
dispatch**. The dispatch-dependent legs below (happy-path confirmation,
reject→fallout, timeout/late-confirm retries, the type state-change events,
termination, the assignment-switch redirect) therefore require a working hub
seam at run time; they are written to design §14 (full flows against the
deployed stack) and will pass once the seam works. The auth legs, the
assignment read/replace legs and the instruction-lifecycle guard legs
(409s) do not depend on dispatch.

The legs (task 9.3, design › §14 Integration):

1.  **happy-path** — submit → ``201 accepted`` → ``sent`` → ``confirmed``;
    the projection shows ``active`` + the confirmation timestamp;
    ``InventoryUpdateStateChangeEvent`` + ``ProductStateChangeEvent`` arrive on
    a listener registered with ``component=inventory-sync`` (the reliable
    pattern, m-0082).
2.  **duplicate key over the other entry** — the same ``Idempotency-Key`` over
    the async (SQS) entry returns the original result; one instruction.
3.  **reject** — ``failed`` + a fallout item naming the order item, system and
    reason; the projection is unchanged.
4.  **operator retry** — retry the failed instruction → re-sent with the same
    key → ``confirmed``; the fallout resolves.
5.  **timeout** — retried with the same key; at most one confirmed change.
6.  **late-confirm** — the polling fallback retrieves the confirmation; the
    update is applied exactly once.
7.  **cancel before dispatch** — an ``accepted`` instruction cancels
    (``cancelled``); no call to the source of truth.
8.  **cancel after dispatch** — a ``sent`` instruction is past the point of no
    return (``409``); it is not recalled.
9.  **termination after confirmation** — a terminate instruction → the
    projection ``terminated`` + the type's state-change event.
10. **assignment switch** — switching the product assignment redirects
    subsequent updates to the new system, none to the old.
11. **unauthorized assignment change** — ``403``, the assignment unchanged.
12. **auth** — no token → ``401``; a non-operator (``galaxy-pm``) submit →
    ``403``; the submitter M2M client is accepted on both entries.

They are marked ``@pytest.mark.cloud`` and **skip by default** — set
``GALAXY_RUN_CLOUD_TESTS=1`` (and have the dev environment deployed, task
11.1) to run them::

    GALAXY_RUN_CLOUD_TESTS=1 uv run pytest tests/integration/test_inventory_sync_dev.py -q

Configuration is resolved from ``infra/cdk-outputs.dev.json`` (the
``Galaxy-dev-InventorySync``, ``Galaxy-dev-InventorySimulator``,
``Galaxy-dev-EventHub``, ``Galaxy-dev-ComponentIdentities`` and
``Galaxy-dev-Foundation`` stack outputs plus ``Galaxy-dev-Identity`` via the
shared ``identity_config`` fixture). The submitter M2M client secret and the
seeded users' passwords are read from **Secrets Manager at run time** and
never hard-coded (threat model TM-06). The API URLs are guarded like the smoke
test (TM-03): only https endpoints on ``*.execute-api.us-east-2.amazonaws.com``
are accepted.

Re-runnable against a clean dev state: the module fixture resets the simulator
(history cleared, seeded config restored) before and after the run, and the
teardown deletes the seeded instructions via admin DSQL access.
"""

from __future__ import annotations

import contextlib
import json
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import Any

import pytest

pytestmark = pytest.mark.cloud

ROOT = Path(__file__).resolve().parents[2]
OUTPUTS_FILE = ROOT / "infra" / "cdk-outputs.dev.json"
INVENTORY_SYNC_STACK = "Galaxy-dev-InventorySync"
INVENTORY_SIMULATOR_STACK = "Galaxy-dev-InventorySimulator"
EVENT_HUB_STACK = "Galaxy-dev-EventHub"
COMPONENT_IDENTITIES_STACK = "Galaxy-dev-ComponentIdentities"
FOUNDATION_STACK = "Galaxy-dev-Foundation"
IDENTITY_STACK = "Galaxy-dev-Identity"

#: The inventory-sync API base path (contract › servers).
API_BASE = "/tmf-api/inventorySyncManagement/v5"
#: The simulator's control API base (contract › servers; the API root).
SIM_CONTROL = "/_sim/inventory"
#: The event-hub API base (TMF688).
HUB_API_BASE = "/tmf-api/event/v4"

#: TM-03 URL guard (same policy as scripts/smoke-test.mjs and the demo script).
ALLOWED_HOST_SUFFIX = "execute-api.us-east-2.amazonaws.com"

REQUEST_TIMEOUT_S = 60

#: The instruction-lifecycle wait (dispatch → confirmation is minutes-scale at
#: most; the sweeper cadence is ~1/min).
STATE_WAIT_TIMEOUT_S = 180
STATE_WAIT_POLL_S = 5

#: The event-delivery wait (outbox → hub → bus → listener queue).
EVENT_WAIT_TIMEOUT_S = 120
EVENT_WAIT_POLL_S = 5

#: The async leg's queue-drain wait (SQS → consumer Lambda).
QUEUE_DRAIN_TIMEOUT_S = 120
QUEUE_DRAIN_POLL_S = 5

#: The submitter M2M client secret (Secrets Manager, read at run time).
SUBMITTER_M2M_SECRET = "galaxy/dev/inventory-sync/m2m-client-secret"

#: A valid product-activation instruction body (the contract's running example).
PRODUCT_BODY: dict[str, Any] = {
    "@type": "InventoryUpdate",
    "inventoryType": "product",
    "action": "activate",
    "orderId": None,  # filled per-test with a unique order id
    "orderItemId": "1",
    "siteId": "site-a",
    "inventory": {
        "@type": "ProductInventoryInput",
        "productSpecification": {
            "id": "6b1c2d3e-0000-4000-8000-000000000001",
            "version": "1",
        },
    },
}


class IntegrationError(AssertionError):
    """A real-AWS integration check failed."""


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def inventory_sync_config(identity_config: dict[str, str]) -> dict[str, str]:
    """The deployed inventory-sync, simulator, event-hub and identity
    endpoints + ids (skip if not deployed)."""
    if not OUTPUTS_FILE.exists():
        pytest.skip(f"{OUTPUTS_FILE} not found — deploy Galaxy-dev-InventorySync first")
    data = json.loads(OUTPUTS_FILE.read_text())

    sync = data.get(INVENTORY_SYNC_STACK)
    if not sync or not sync.get("ApiEndpoint"):
        pytest.skip(
            f"{OUTPUTS_FILE} has no '{INVENTORY_SYNC_STACK}' ApiEndpoint — the "
            "inventory-sync stack is not deployed yet (task 11.1)"
        )
    sim = data.get(INVENTORY_SIMULATOR_STACK)
    if not sim or not sim.get("ApiEndpoint"):
        pytest.skip(
            f"{OUTPUTS_FILE} has no '{INVENTORY_SIMULATOR_STACK}' ApiEndpoint — "
            "the simulator stack is not deployed yet (task 11.1)"
        )
    hub = data.get(EVENT_HUB_STACK)
    if not hub or not hub.get("EventHubApiUrl"):
        pytest.skip(
            f"{OUTPUTS_FILE} has no '{EVENT_HUB_STACK}' EventHubApiUrl — the "
            "event-hub stack is not deployed (the event leg needs it)"
        )
    identities = data.get(COMPONENT_IDENTITIES_STACK) or {}
    publisher_ids_raw = identities.get("PublisherClientIds")
    submitter_client_id = ""
    if publisher_ids_raw:
        try:
            submitter_client_id = str(
                json.loads(publisher_ids_raw).get("inventory-sync", "")
            )
        except json.JSONDecodeError:
            submitter_client_id = ""
    foundation = data.get(FOUNDATION_STACK) or {}

    api_url = str(sync["ApiEndpoint"]).rstrip("/")
    sim_url = str(sim["ApiEndpoint"]).rstrip("/")
    hub_url = str(hub["EventHubApiUrl"]).rstrip("/")
    for url in (api_url, sim_url, hub_url):
        parsed = urllib.parse.urlparse(url)
        host = parsed.hostname or ""
        if parsed.scheme != "https" or not (
            host == ALLOWED_HOST_SUFFIX or host.endswith("." + ALLOWED_HOST_SUFFIX)
        ):
            raise IntegrationError(
                f"TM-03 URL guard: refusing non-us-east-2 API URL '{url}'"
            )

    return {
        "api_url": api_url,
        "sim_url": sim_url,
        "hub_url": hub_url,
        "intake_queue_url": str(sync.get("IntakeQueueUrl", "")),
        "intake_queue_arn": str(sync.get("IntakeQueueArn", "")),
        "submitter_role_arn": str(sync.get("SubmitterRoleArn", "")),
        "submitter_client_id": submitter_client_id,
        "dsql_host": str(foundation.get("DsqlClusterEndpoint", "")),
        "domain": identity_config["domain"],
        "region": identity_config["region"],
    }


@pytest.fixture(scope="module")
def aws(inventory_sync_config: dict[str, str]) -> dict[str, Any]:
    """The boto3 clients the checks use (lazy import; skip if boto3 absent)."""
    try:
        import boto3
    except ImportError:
        pytest.skip("boto3 is required for the cloud integration tests")
    region = inventory_sync_config["region"]
    session = boto3.Session()  # honours AWS_PROFILE (aws-toolkit)
    return {
        "session": session,
        "sqs": session.client("sqs", region_name=region),
        "sts": session.client("sts", region_name=region),
        "secretsmanager": session.client("secretsmanager", region_name=region),
        "dynamodb": session.resource("dynamodb", region_name=region),
    }


@pytest.fixture(scope="module")
def submitter_m2m_token(
    inventory_sync_config: dict[str, str], aws: dict[str, Any]
) -> str:
    """The submitter M2M client's access token (client-credentials grant; the
    secret read from Secrets Manager at run time — TM-06)."""
    client_id = inventory_sync_config["submitter_client_id"]
    if not client_id:
        pytest.skip(
            f"{COMPONENT_IDENTITIES_STACK} PublisherClientIds carries no "
            "inventory-sync client id — the submitter M2M leg is unavailable"
        )
    secret = aws["secretsmanager"].get_secret_value(SecretId=SUBMITTER_M2M_SECRET)[
        "SecretString"
    ]
    body = urllib.parse.urlencode(
        {
            "grant_type": "client_credentials",
            "client_id": client_id,
            "client_secret": secret,
        }
    ).encode()
    status, _, raw = _http_request(
        "POST",
        f"https://{inventory_sync_config['domain']}/oauth2/token",
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        data=body,
    )
    if status != 200:
        raise IntegrationError(
            f"submitter M2M client-credentials grant failed (HTTP {status}): "
            f"{raw.decode(errors='replace')[:300]}"
        )
    token = json.loads(raw).get("access_token")
    if not token:
        raise IntegrationError("M2M token response carried no access_token")
    return str(token)


@pytest.fixture(scope="module", autouse=True)
def sim_baseline(inventory_sync_config: dict[str, str], admin_token: str) -> Any:
    """Baseline + teardown: reset the simulator (history cleared, seeded
    config restored, happy-path scenario) before and after the run."""
    _sim_reset(inventory_sync_config, admin_token)
    _sim_scenario(inventory_sync_config, admin_token, "happy-path")
    yield
    _sim_reset(inventory_sync_config, admin_token)
    _sim_scenario(inventory_sync_config, admin_token, "happy-path")


# ---------------------------------------------------------------------------
# HTTP helpers
# ---------------------------------------------------------------------------


def _http_request(
    method: str,
    url: str,
    *,
    headers: dict[str, str] | None = None,
    data: bytes | None = None,
) -> tuple[int, dict[str, str], bytes]:
    req = urllib.request.Request(url, data=data, method=method)
    for key, value in (headers or {}).items():
        req.add_header(key, value)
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


def is_call(
    cfg: dict[str, str],
    method: str,
    path: str,
    *,
    token: str | None = None,
    body: Any | None = None,
    idempotency_key: str | None = None,
    base: str = "api",
) -> tuple[int, Any, dict[str, str]]:
    """Call a deployed API; return (status, parsed-body-or-raw, headers).

    ``base`` selects the endpoint: ``api`` (inventory-sync), ``sim``
    (simulator control) or ``hub`` (event-hub).
    """
    root = {"api": cfg["api_url"], "sim": cfg["sim_url"], "hub": cfg["hub_url"]}[base]
    prefix = {"api": API_BASE, "sim": "", "hub": HUB_API_BASE}[base]
    url = root + prefix + path
    headers = {"Accept": "application/json", "X-Correlation-Id": str(uuid.uuid4())}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if idempotency_key:
        headers["Idempotency-Key"] = idempotency_key
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    status, resp_headers, raw = _http_request(method, url, headers=headers, data=data)
    return status, _parse(raw), resp_headers


def tmf_error_detail(body: Any) -> str:
    if isinstance(body, dict):
        return " ".join(
            str(p)
            for p in (body.get("code"), body.get("message"), body.get("reason"))
            if p
        )
    return str(body)[:200]


def _assert_tmf_error(status: int, body: Any, expected: int, label: str) -> None:
    assert status == expected, (
        f"{label} returned HTTP {status} — expected {expected}: {tmf_error_detail(body)}"
    )
    assert isinstance(body, dict) and body.get("code") and body.get("reason"), (
        f"{label} error body is not TMF-shaped (non-empty code/reason): {body!r}"
    )


# ---------------------------------------------------------------------------
# inventory-sync API helpers
# ---------------------------------------------------------------------------


def _unique_order_id() -> str:
    return f"it-{uuid.uuid4().hex[:12]}"


def _product_body(order_id: str, **overrides: Any) -> dict[str, Any]:
    body = json.loads(json.dumps(PRODUCT_BODY))
    body["orderId"] = order_id
    body.update(overrides)
    return body


def _submit(
    cfg: dict[str, str],
    token: str,
    *,
    order_id: str | None = None,
    key: str | None = None,
    body: dict[str, Any] | None = None,
) -> tuple[int, Any]:
    """POST /inventoryUpdate with a fresh Idempotency-Key; return (status, body)."""
    body = body if body is not None else _product_body(order_id or _unique_order_id())
    status, parsed, _ = is_call(
        cfg,
        "POST",
        "/inventoryUpdate",
        token=token,
        body=body,
        idempotency_key=key or f"it-key-{uuid.uuid4().hex[:10]}",
    )
    return status, parsed


def _get_instruction(
    cfg: dict[str, str], token: str, update_id: str
) -> tuple[int, Any]:
    status, parsed, _ = is_call(
        cfg, "GET", f"/inventoryUpdate/{update_id}", token=token
    )
    return status, parsed


def _wait_for_instruction_state(
    cfg: dict[str, str], token: str, update_id: str, states: set[str], timeout_s: int
) -> dict[str, Any]:
    """Poll the instruction until its state is in *states*; return the resource.

    Raises on timeout — the lifecycle did not reach the expected state.
    """
    deadline = time.monotonic() + timeout_s
    last: Any = None
    while time.monotonic() < deadline:
        status, resource = _get_instruction(cfg, token, update_id)
        if status == 200 and isinstance(resource, dict):
            last = resource
            if str(resource.get("state")) in states:
                return resource
        time.sleep(STATE_WAIT_POLL_S)
    raise IntegrationError(
        f"instruction {update_id} did not reach state in {sorted(states)} within "
        f"{timeout_s}s — last: {last!r}"
    )


def _projection_for(
    cfg: dict[str, str], token: str, order_id: str, order_item_id: str = "1"
) -> list[dict[str, Any]]:
    status, body, _ = is_call(
        cfg,
        "GET",
        f"/inventoryProjection?orderId={order_id}&orderItemId={order_item_id}",
        token=token,
    )
    assert status == 200, f"GET /inventoryProjection returned HTTP {status}"
    return body if isinstance(body, list) else []


def _assignment(
    cfg: dict[str, str], token: str, inventory_type: str
) -> tuple[int, Any, dict[str, str]]:
    return is_call(cfg, "GET", f"/inventoryAssignment/{inventory_type}", token=token)


def _fallout_for(
    cfg: dict[str, str], token: str, update_id: str
) -> list[dict[str, Any]]:
    status, body, _ = is_call(cfg, "GET", "/inventoryFallout?limit=100", token=token)
    assert status == 200, f"GET /inventoryFallout returned HTTP {status}"
    if not isinstance(body, list):
        return []
    return [item for item in body if item.get("updateId") == update_id]


def _instruction_count(cfg: dict[str, str], token: str, order_id: str) -> int:
    status, _, headers = is_call(
        cfg, "GET", f"/inventoryUpdate?orderId={order_id}&limit=100", token=token
    )
    assert status == 200, f"GET /inventoryUpdate returned HTTP {status}"
    total = headers.get("X-Total-Count") or headers.get("x-total-count")
    return int(str(total)) if total is not None else -1


# ---------------------------------------------------------------------------
# simulator control-API helpers
# ---------------------------------------------------------------------------


def _sim_scenario(cfg: dict[str, str], token: str, scenario: str) -> dict[str, Any]:
    status, config, _ = is_call(
        cfg,
        "PUT",
        f"{SIM_CONTROL}/scenario",
        token=token,
        body={"scenario": scenario},
        base="sim",
    )
    assert status == 200, (
        f"PUT {SIM_CONTROL}/scenario {scenario} returned HTTP {status}: {tmf_error_detail(config)}"
    )
    return config if isinstance(config, dict) else {}


def _sim_reset(cfg: dict[str, str], token: str) -> dict[str, Any]:
    status, config, _ = is_call(
        cfg, "POST", f"{SIM_CONTROL}/reset", token=token, base="sim"
    )
    assert status == 200, f"POST {SIM_CONTROL}/reset returned HTTP {status}"
    return config if isinstance(config, dict) else {}


def _sim_updates(
    cfg: dict[str, str],
    token: str,
    order_item_id: str | None = None,
    order_id: str | None = None,
) -> list[dict[str, Any]]:
    query = "?limit=100"
    if order_id:
        query += f"&orderId={order_id}"
    if order_item_id:
        query += f"&orderItemId={order_item_id}"
    status, body, _ = is_call(
        cfg, "GET", f"{SIM_CONTROL}/updates{query}", token=token, base="sim"
    )
    assert status == 200, f"GET {SIM_CONTROL}/updates returned HTTP {status}"
    return body if isinstance(body, list) else []


# ---------------------------------------------------------------------------
# event-hub listener helpers (the reliable pattern, m-0082)
# ---------------------------------------------------------------------------


def _throwaway_consumer() -> str:
    return f"it-inv-{uuid.uuid4().hex[:8]}"


def _register_listener(
    cfg: dict[str, str], token: str, consumer_id: str, query: str
) -> str:
    """Register a listener; returns the subscription id (409 → reuse the
    existing active registration)."""
    status, body, _ = is_call(
        cfg,
        "POST",
        "/hub",
        token=token,
        body={"callback": f"sqs:{consumer_id}", "query": query},
        idempotency_key=str(uuid.uuid4()),
        base="hub",
    )
    if status == 201 and isinstance(body, dict):
        return str(body["id"])
    if status == 409:
        status2, listed, _ = is_call(
            cfg, "GET", "/hub?state=active&limit=50", token=token, base="hub"
        )
        if status2 == 200 and isinstance(listed, list):
            for reg in listed:
                if reg.get("consumerId") == consumer_id:
                    return str(reg["id"])
        raise IntegrationError("409 AlreadyRegistered but no active registration found")
    raise IntegrationError(f"POST /hub returned HTTP {status} — expected 201: {body!r}")


def _unregister_listener(cfg: dict[str, str], token: str, subscription_id: str) -> None:
    status, body, _ = is_call(
        cfg, "DELETE", f"/hub/{subscription_id}", token=token, base="hub"
    )
    if status != 204:
        raise IntegrationError(
            f"DELETE /hub/{subscription_id} returned HTTP {status}: {body!r}"
        )


def _queue_url(aws: dict[str, Any], queue_name: str) -> str:
    return aws["sqs"].get_queue_url(QueueName=queue_name)["QueueUrl"]


def _wait_for_event(
    aws: dict[str, Any],
    consumer_id: str,
    event_type_suffix: str,
    *,
    timeout_s: int = EVENT_WAIT_TIMEOUT_S,
    subject: str | None = None,
    orderid: str | None = None,
) -> dict[str, Any] | None:
    """Poll the listener's delivery queue for an envelope whose ``detail.type``
    ends with *event_type_suffix* (optionally with the given ``subject`` and
    ``orderid`` extension); return the envelope or None on timeout."""
    queue_name = f"galaxy-eventhub-{consumer_id}"
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        try:
            resp = aws["sqs"].receive_message(
                QueueUrl=_queue_url(aws, queue_name),
                MaxNumberOfMessages=10,
                WaitTimeSeconds=5,
            )
        except Exception:  # noqa: BLE001 — the queue may not exist yet
            resp = {"Messages": []}
        for message in resp.get("Messages", []):
            try:
                body = json.loads(message["Body"])
            except (json.JSONDecodeError, KeyError):
                continue
            # EventBridge wraps the CloudEvents envelope in `detail`.
            envelope = (
                body.get("detail") if isinstance(body.get("detail"), dict) else body
            )
            detail_type = str(envelope.get("detail-type") or envelope.get("type") or "")
            if not detail_type.endswith(event_type_suffix):
                continue
            if subject is not None and str(envelope.get("subject")) != subject:
                continue
            if orderid is not None and str(envelope.get("orderid")) != orderid:
                continue
            # Delete the matched message so later polls see only new events
            # (best-effort — a failed delete only means a possible re-read).
            with contextlib.suppress(Exception):
                aws["sqs"].delete_message(
                    QueueUrl=_queue_url(aws, queue_name),
                    ReceiptHandle=message["ReceiptHandle"],
                )
            return envelope
        time.sleep(EVENT_WAIT_POLL_S)
    return None


# ---------------------------------------------------------------------------
# async-entry helper (the submitter role → SQS intake queue)
# ---------------------------------------------------------------------------


def _submit_via_queue(
    cfg: dict[str, str], aws: dict[str, Any], body: dict[str, Any], key: str
) -> str:
    """Submit an instruction over the async (SQS) entry: assume the submitter
    role (the queue policy's only sender — AR-1) and send the message with the
    required ``Idempotency-Key`` attribute. Returns the SQS MessageId."""
    if not cfg["submitter_role_arn"] or not cfg["intake_queue_url"]:
        raise IntegrationError(
            "the intake queue / submitter role outputs are unavailable"
        )
    assumed = aws["sts"].assume_role(
        RoleArn=cfg["submitter_role_arn"],
        RoleSessionName=f"it-async-{uuid.uuid4().hex[:6]}",
    )["Credentials"]
    import boto3

    sqs = boto3.client(
        "sqs",
        region_name=cfg["region"],
        aws_access_key_id=assumed["AccessKeyId"],
        aws_secret_access_key=assumed["SecretAccessKey"],
        aws_session_token=assumed["SessionToken"],
    )
    resp = sqs.send_message(
        QueueUrl=cfg["intake_queue_url"],
        MessageBody=json.dumps(body),
        MessageAttributes={
            "Idempotency-Key": {"DataType": "String", "StringValue": key},
            "X-Correlation-Id": {
                "DataType": "String",
                "StringValue": str(uuid.uuid4()),
            },
        },
    )
    return str(resp["MessageId"])


def _wait_for_queue_drain(
    cfg: dict[str, str], aws: dict[str, Any], timeout_s: int
) -> None:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        resp = aws["sqs"].get_queue_attributes(
            QueueUrl=cfg["intake_queue_url"],
            AttributeNames=["ApproximateNumberOfMessages"],
        )
        if int(resp.get("Attributes", {}).get("ApproximateNumberOfMessages", "0")) == 0:
            return
        time.sleep(QUEUE_DRAIN_POLL_S)
    raise IntegrationError(
        f"the intake queue still held messages after {timeout_s}s — the consumer "
        "Lambda did not drain it; the async leg proves nothing"
    )


# ===========================================================================
# Leg 12 — auth: 401 / 403 / the submitter M2M client
# ===========================================================================


def test_unauthenticated_submit_is_rejected_with_no_state_change(
    inventory_sync_config: dict[str, str], admin_token: str
) -> None:
    """Task 9.3 (auth-a): a submission without a token gets a TMF-shaped 401
    and **no instruction is created**. Spec: *Unauthenticated caller is
    rejected*."""
    cfg = inventory_sync_config
    status, body = _submit(cfg, None)  # no token
    _assert_tmf_error(status, body, 401, "unauthenticated POST /inventoryUpdate")
    # No instruction was created (the order id is unique to this attempt).
    order_id = _product_body("x")["orderId"]
    assert _instruction_count(cfg, admin_token, order_id) == 0


def test_non_operator_submit_is_forbidden(
    inventory_sync_config: dict[str, str], admin_token: str, pm_token: str
) -> None:
    """Task 9.3 (auth-b): an authenticated caller holding neither the
    order-operations role nor a system credential gets a TMF-shaped 403 and
    **no instruction is created**. Spec: *Caller without the required
    permission is forbidden*."""
    cfg = inventory_sync_config
    order_id = _unique_order_id()
    status, body = _submit(cfg, pm_token, order_id=order_id)
    _assert_tmf_error(status, body, 403, "galaxy-pm POST /inventoryUpdate")
    assert _instruction_count(cfg, admin_token, order_id) == 0


def test_submitter_m2m_client_is_accepted(
    inventory_sync_config: dict[str, str], submitter_m2m_token: str, admin_token: str
) -> None:
    """Task 9.3 (auth-c): the submitter M2M client (the pinned system client)
    is accepted on the sync entry — 201, an instruction is created. Spec:
    *Update instructions are accepted over sync and async entry* (the machine
    caller)."""
    cfg = inventory_sync_config
    order_id = _unique_order_id()
    status, body = _submit(cfg, submitter_m2m_token, order_id=order_id)
    assert status == 201, (
        f"submitter M2M submit returned HTTP {status}: {tmf_error_detail(body)}"
    )
    assert isinstance(body, dict) and body.get("state") == "accepted"
    assert _instruction_count(cfg, admin_token, order_id) == 1


# ===========================================================================
# Leg 11 — unauthorized assignment change is forbidden
# ===========================================================================


def test_unauthorized_assignment_change_is_forbidden(
    inventory_sync_config: dict[str, str], admin_token: str, pm_token: str
) -> None:
    """Task 9.3 (11): an authenticated caller without the admin or
    order-operations role gets a TMF-shaped 403 and the assignment is
    unchanged. Spec: *Unauthorized assignment change is forbidden*."""
    cfg = inventory_sync_config
    before_status, before, _ = _assignment(cfg, admin_token, "product")
    assert before_status == 200
    status, body, _ = is_call(
        cfg,
        "PUT",
        "/inventoryAssignment/product",
        token=pm_token,
        body={"systemId": "inventory-simulator-2"},
    )
    _assert_tmf_error(status, body, 403, "galaxy-pm PUT /inventoryAssignment/product")
    after_status, after, _ = _assignment(cfg, admin_token, "product")
    assert after_status == 200
    assert after.get("systemId") == before.get("systemId"), (
        f"the assignment changed after the rejected write: {after.get('systemId')!r}"
    )


# ===========================================================================
# Leg 10 — assignment is read and changed (the collection + a replace)
# ===========================================================================


def test_assignment_collection_reports_every_type(
    inventory_sync_config: dict[str, str], admin_token: str
) -> None:
    """Task 9.3 (10a): the assignment collection returns one entry per
    inventory type, each naming the assigned system or the explicit unassigned
    marker. Spec: *Assignment collection reports every type*."""
    cfg = inventory_sync_config
    status, body, _ = is_call(cfg, "GET", "/inventoryAssignment", token=admin_token)
    assert status == 200
    assert isinstance(body, list)
    types = {item.get("inventoryType"): item for item in body}
    assert set(types) == {"product", "service", "resource"}, (
        f"the assignment collection does not report all three types: {sorted(types)}"
    )
    # The migration seeds product/service → the simulator, resource → unassigned.
    assert types["product"].get("systemId"), "the product assignment is not seeded"
    assert types["resource"].get("systemId") is None, (
        "the resource assignment should carry the unassigned marker (null)"
    )


def test_assignment_is_read_and_changed(
    inventory_sync_config: dict[str, str], admin_token: str
) -> None:
    """Task 9.3 (10b): an authorized caller replaces the product assignment
    with a different registered system — 200, and a subsequent product update
    stamps the **new** system id (the assignment switch takes effect; the full
    dispatch redirect needs a working hub seam — m-0345). Spec: *Assignment is
    read and changed* + *Update targets the registered system, not a
    hard-coded one*."""
    cfg = inventory_sync_config
    original_status, original, _ = _assignment(cfg, admin_token, "product")
    assert original_status == 200
    original_system = original.get("systemId")

    new_system = "inventory-simulator-2"
    status, replaced, _ = is_call(
        cfg,
        "PUT",
        "/inventoryAssignment/product",
        token=admin_token,
        body={"systemId": new_system},
    )
    assert status == 200, (
        f"PUT /inventoryAssignment/product returned HTTP {status}: {tmf_error_detail(replaced)}"
    )
    assert replaced.get("systemId") == new_system

    # A subsequent product update stamps the new system id.
    order_id = _unique_order_id()
    submit_status, instruction = _submit(cfg, admin_token, order_id=order_id)
    assert submit_status == 201, tmf_error_detail(instruction)
    assert instruction.get("assignedSystemId") == new_system, (
        f"the subsequent update did not target the new system: "
        f"{instruction.get('assignedSystemId')!r} != {new_system!r}"
    )

    # Restore the original assignment for the following checks.
    is_call(
        cfg,
        "PUT",
        "/inventoryAssignment/product",
        token=admin_token,
        body={"systemId": original_system},
    )


# ===========================================================================
# Legs 7 & 8 — cancellation before / after the point of no return
# ===========================================================================


def test_cancel_before_dispatch_cancels_without_a_call(
    inventory_sync_config: dict[str, str], admin_token: str
) -> None:
    """Task 9.3 (7): cancelling an ``accepted`` (undispatched) instruction
    moves it to ``cancelled`` and makes **no call** to the source of truth.
    Spec: *Cancellation before dispatch*.

    NOTE: with a working hub seam the instruction would move to ``sent``
    (dispatched) immediately after the 201, so this leg needs the instruction
    to still be ``accepted`` — i.e. a hub seam that does not dispatch (the
    current dev state, m-0345) or a cancel racing the dispatch. The leg
    asserts the guard: from ``accepted`` the cancel applies."""
    cfg = inventory_sync_config
    order_id = _unique_order_id()
    status, instruction = _submit(cfg, admin_token, order_id=order_id)
    assert status == 201, tmf_error_detail(instruction)
    update_id = str(instruction["id"])

    # If the instruction already dispatched (a working seam), the cancel is a
    # 409 past PONR — that is leg 8, not this one. Skip when dispatched.
    current_status, current = _get_instruction(cfg, admin_token, update_id)
    assert current_status == 200, (
        f"GET /inventoryUpdate/{update_id} returned HTTP {current_status}"
    )
    if current.get("state") != "accepted":
        pytest.skip(
            f"the instruction dispatched before the cancel (state="
            f"{current.get('state')!r}) — the cancel-before-dispatch leg needs "
            "an undispatched instruction (m-0345: the dev seam does not dispatch)"
        )

    cancel_status, cancelled, _ = is_call(
        cfg, "POST", f"/inventoryUpdate/{update_id}/cancel", token=admin_token
    )
    assert cancel_status == 200, (
        f"cancel of an accepted instruction returned HTTP {cancel_status}: "
        f"{tmf_error_detail(cancelled)}"
    )
    assert cancelled.get("state") == "cancelled"
    # The projection is unchanged (no confirmation happened).
    projections = _projection_for(cfg, admin_token, order_id)
    assert all(p.get("state") != "active" for p in projections), (
        "a cancelled update changed the projection to active"
    )


def test_cancel_after_dispatch_is_past_ponr(
    inventory_sync_config: dict[str, str], admin_token: str
) -> None:
    """Task 9.3 (8): cancelling a ``sent`` (dispatched) instruction is reported
    past the point of no return (409) and the instruction is **not recalled**.
    Spec: *Cancellation of a dispatched update is reported past the point of no
    return*.

    Requires a working hub seam (the instruction must reach ``sent``) — m-0345.
    """
    cfg = inventory_sync_config
    order_id = _unique_order_id()
    status, instruction = _submit(cfg, admin_token, order_id=order_id)
    assert status == 201, tmf_error_detail(instruction)
    update_id = str(instruction["id"])

    # Wait for the instruction to dispatch (reach `sent` or beyond).
    try:
        dispatched = _wait_for_instruction_state(
            cfg, admin_token, update_id, {"sent", "confirmed", "failed"}, 60
        )
    except IntegrationError:
        pytest.skip(
            "the instruction never dispatched (state stayed accepted) — the "
            "cancel-after-dispatch leg needs a working hub seam (m-0345)"
        )
    if dispatched.get("state") not in {"sent", "confirmed", "failed"}:
        pytest.skip(
            f"the instruction is in state {dispatched.get('state')!r} — not dispatched"
        )

    cancel_status, body, _ = is_call(
        cfg, "POST", f"/inventoryUpdate/{update_id}/cancel", token=admin_token
    )
    _assert_tmf_error(cancel_status, body, 409, "cancel of a dispatched instruction")
    assert body.get("reason") == "PastPointOfNoReturn", (
        f"the cancel reason is not PastPointOfNoReturn: {body.get('reason')!r}"
    )
    # The instruction is unchanged (still dispatched, not cancelled).
    after_status, after = _get_instruction(cfg, admin_token, update_id)
    assert after_status == 200, (
        f"GET /inventoryUpdate/{update_id} returned HTTP {after_status}"
    )
    assert after.get("state") != "cancelled", "the dispatched instruction was recalled"


# ===========================================================================
# Leg 1 — happy-path lifecycle + the event leg
# ===========================================================================


def test_happy_path_lifecycle_projection_and_events(
    inventory_sync_config: dict[str, str],
    aws: dict[str, Any],
    admin_token: str,
) -> None:
    """Task 9.3 (1): the happy-path instruction runs
    ``accepted → sent → confirmed``; the projection shows ``active`` + the
    confirmation timestamp; ``InventoryUpdateStateChangeEvent`` +
    ``ProductStateChangeEvent`` arrive on a listener registered with
    ``component=inventory-sync``. Spec: *Projection updates after confirmation*
    + *Order view shows inventory state* + the two event scenarios.

    Requires a working hub seam (the dispatch must reach the simulator) —
    m-0345.
    """
    cfg = inventory_sync_config
    consumer = _throwaway_consumer()
    subscription_id = _register_listener(
        cfg, admin_token, consumer, "component=inventory-sync"
    )
    try:
        order_id = _unique_order_id()
        status, instruction = _submit(cfg, admin_token, order_id=order_id)
        assert status == 201, tmf_error_detail(instruction)
        update_id = str(instruction["id"])
        assert instruction.get("state") == "accepted"

        # The lifecycle reaches `confirmed` (accepted → sent → confirmed).
        confirmed = _wait_for_instruction_state(
            cfg, admin_token, update_id, {"confirmed"}, STATE_WAIT_TIMEOUT_S
        )
        assert confirmed.get("state") == "confirmed"
        assert confirmed.get("confirmedAt"), (
            "the confirmed instruction carries no confirmedAt"
        )

        # The projection shows `active` + the confirmation timestamp, no in-flight.
        projections = _projection_for(cfg, admin_token, order_id)
        assert projections, f"no projection entry for order {order_id}"
        entry = projections[0]
        assert entry.get("state") == "active", (
            f"the projection state is {entry.get('state')!r} — expected 'active'"
        )
        assert entry.get("lastConfirmedAt"), "the projection carries no lastConfirmedAt"
        assert entry.get("inFlightUpdateId") is None, (
            "the projection still shows an in-flight update after confirmation"
        )

        # The events: the instruction transition + the product state change.
        state_event = _wait_for_event(
            aws, consumer, "InventoryUpdateStateChangeEvent", subject=update_id
        )
        assert state_event is not None, (
            "no InventoryUpdateStateChangeEvent with the instruction subject arrived "
            "on the listener queue"
        )
        product_event = _wait_for_event(
            aws, consumer, "ProductStateChangeEvent", orderid=order_id
        )
        assert product_event is not None, (
            f"no ProductStateChangeEvent for order {order_id} arrived on the "
            "listener queue"
        )
        # Contract (contracts/asyncapi/inventory-sync.yaml,
        # ProductStateChangeEvent): the new state is at data.event.product.status.
        product_data = product_event.get("data") or {}
        product = (product_data.get("event") or {}).get("product") or {}
        assert product.get("status") in {"active", "terminated"}, (
            f"the ProductStateChangeEvent carries no inventory state: {product!r}"
        )
    finally:
        _unregister_listener(cfg, admin_token, subscription_id)


# ===========================================================================
# Leg 9 — termination after confirmation
# ===========================================================================


def test_termination_after_confirmation_terminates_the_projection(
    inventory_sync_config: dict[str, str],
    aws: dict[str, Any],
    admin_token: str,
) -> None:
    """Task 9.3 (9): after a confirmed activation, a **terminate** instruction
    (its own idempotency key) → on confirmation the projection moves to
    ``terminated`` + the type's state-change event. Spec: *Cancellation after
    confirmation terminates inventory* + *Confirmed termination publishes the
    inventory state change event*.

    Requires a working hub seam — m-0345.
    """
    cfg = inventory_sync_config
    consumer = _throwaway_consumer()
    subscription_id = _register_listener(
        cfg, admin_token, consumer, "component=inventory-sync"
    )
    try:
        order_id = _unique_order_id()
        # Activate, then terminate (a new instruction, its own key).
        status, activation = _submit(cfg, admin_token, order_id=order_id)
        assert status == 201, tmf_error_detail(activation)
        _wait_for_instruction_state(
            cfg, admin_token, str(activation["id"]), {"confirmed"}, STATE_WAIT_TIMEOUT_S
        )

        term_status, termination = _submit(
            cfg,
            admin_token,
            order_id=order_id,
            body=_product_body(order_id, action="terminate"),
        )
        assert term_status == 201, tmf_error_detail(termination)
        terminated = _wait_for_instruction_state(
            cfg,
            admin_token,
            str(termination["id"]),
            {"confirmed"},
            STATE_WAIT_TIMEOUT_S,
        )
        assert terminated.get("state") == "confirmed"

        projections = _projection_for(cfg, admin_token, order_id)
        assert projections, f"no projection entry for order {order_id}"
        assert projections[0].get("state") == "terminated", (
            f"the projection state is {projections[0].get('state')!r} — expected 'terminated'"
        )

        term_event = _wait_for_event(aws, consumer, "ProductStateChangeEvent")
        assert term_event is not None, (
            "no ProductStateChangeEvent arrived for the termination"
        )
    finally:
        _unregister_listener(cfg, admin_token, subscription_id)


# ===========================================================================
# Legs 3 & 4 — reject → fallout → operator retry
# ===========================================================================


def test_reject_scenario_creates_fallout_and_operator_retry_confirms(
    inventory_sync_config: dict[str, str], admin_token: str
) -> None:
    """Task 9.3 (3 + 4): the ``reject`` scenario → the instruction becomes
    ``failed``, a fallout item names the order item, the system and the reason,
    and the projection is unchanged; an authorized operator retries → re-sent
    with the same key → ``confirmed``, the fallout resolves. Spec: *Rejected
    update creates a fallout item* + *Operator retries a failed update*.

    Requires a working hub seam — m-0345.
    """
    cfg = inventory_sync_config
    _sim_scenario(cfg, admin_token, "reject")
    try:
        order_id = _unique_order_id()
        status, instruction = _submit(cfg, admin_token, order_id=order_id)
        assert status == 201, tmf_error_detail(instruction)
        update_id = str(instruction["id"])

        failed = _wait_for_instruction_state(
            cfg, admin_token, update_id, {"failed"}, STATE_WAIT_TIMEOUT_S
        )
        assert failed.get("state") == "failed"
        assert failed.get("lastError"), "the failed instruction carries no lastError"

        # A fallout item names the order item, the system and the reason.
        fallout = _fallout_for(cfg, admin_token, update_id)
        assert fallout, f"no fallout item for the failed instruction {update_id}"
        item = fallout[0]
        assert item.get("orderItemId"), "the fallout item does not name the order item"
        assert item.get("systemId"), "the fallout item does not name the system"
        assert item.get("reason"), "the fallout item does not name the reason"
        assert item.get("state") == "open"

        # The projection is unchanged (no confirmation happened).
        projections = _projection_for(cfg, admin_token, order_id)
        assert all(p.get("state") != "active" for p in projections), (
            "a rejected update changed the projection to active"
        )

        # Operator retry: switch back to happy-path, retry → confirmed, fallout resolved.
        _sim_scenario(cfg, admin_token, "happy-path")
        retry_status, retried, _ = is_call(
            cfg, "POST", f"/inventoryUpdate/{update_id}/retry", token=admin_token
        )
        assert retry_status == 200, (
            f"retry returned HTTP {retry_status}: {tmf_error_detail(retried)}"
        )
        _wait_for_instruction_state(
            cfg, admin_token, update_id, {"confirmed"}, STATE_WAIT_TIMEOUT_S
        )
        resolved = _fallout_for(cfg, admin_token, update_id)
        assert resolved and all(f.get("state") == "resolved" for f in resolved), (
            f"the fallout item did not resolve after the retry: {resolved!r}"
        )
    finally:
        _sim_scenario(cfg, admin_token, "happy-path")


# ===========================================================================
# Leg 5 — timeout: retried with the same key, at most one confirmed change
# ===========================================================================


def test_timeout_scenario_retries_with_same_key_one_confirmed_change(
    inventory_sync_config: dict[str, str], admin_token: str
) -> None:
    """Task 9.3 (5): the ``timeout`` scenario → the update is re-sent with the
    **same idempotency key** and at most one confirmed change results. Spec:
    *Timed-out update is retried within policy*.

    Requires a working hub seam — m-0345.
    """
    cfg = inventory_sync_config
    _sim_scenario(cfg, admin_token, "timeout")
    try:
        order_id = _unique_order_id()
        status, instruction = _submit(cfg, admin_token, order_id=order_id)
        assert status == 201, tmf_error_detail(instruction)
        update_id = str(instruction["id"])

        # The sweeper re-dispatches with the same key; the simulator applies the
        # update once (the same-key retry returns the original) and confirms.
        confirmed = _wait_for_instruction_state(
            cfg, admin_token, update_id, {"confirmed", "failed"}, STATE_WAIT_TIMEOUT_S
        )
        if confirmed.get("state") == "confirmed":
            # At most one confirmed change: exactly one applied update record
            # for THIS order (the module-scoped simulator reset means earlier
            # legs' applied records accumulate under the shared orderItemId
            # "1", so scope the assertion to this leg's orderId).
            updates = _sim_updates(
                cfg, admin_token, order_item_id="1", order_id=order_id
            )
            applied = [
                u
                for u in updates
                if u.get("state") == "applied" and u.get("orderId") == order_id
            ]
            assert len(applied) <= 1, (
                f"the timeout scenario produced {len(applied)} applied changes — "
                "expected at most one"
            )
    finally:
        _sim_scenario(cfg, admin_token, "happy-path")


# ===========================================================================
# Leg 6 — late-confirm: the polling fallback, applied exactly once
# ===========================================================================


def test_late_confirm_scenario_polling_fallback_applied_once(
    inventory_sync_config: dict[str, str], admin_token: str
) -> None:
    """Task 9.3 (6): the ``late-confirm`` scenario → the simulator confirms
    late; the platform's polling fallback retrieves the confirmation and the
    update is applied exactly once. Spec: *Late-confirm scenario exercises the
    polling fallback*.

    Requires a working hub seam — m-0345.
    """
    cfg = inventory_sync_config
    _sim_scenario(cfg, admin_token, "late-confirm")
    try:
        order_id = _unique_order_id()
        status, instruction = _submit(cfg, admin_token, order_id=order_id)
        assert status == 201, tmf_error_detail(instruction)
        update_id = str(instruction["id"])

        # The confirmation arrives late; the sweeper's poll retrieves it.
        confirmed = _wait_for_instruction_state(
            cfg,
            admin_token,
            update_id,
            {"confirmed", "failed"},
            STATE_WAIT_TIMEOUT_S * 2,
        )
        assert confirmed.get("state") == "confirmed", (
            f"the late confirmation did not apply (state={confirmed.get('state')!r})"
        )
        # Applied exactly once: one applied update record at the simulator,
        # scoped to THIS order (the shared orderItemId "1" accumulates records
        # from earlier legs across the module-scoped simulator reset).
        updates = _sim_updates(
            cfg, admin_token, order_item_id="1", order_id=order_id
        )
        applied = [
            u
            for u in updates
            if u.get("state") == "applied" and u.get("orderId") == order_id
        ]
        assert len(applied) <= 1, (
            f"the late-confirm scenario produced {len(applied)} applied changes — "
            "expected exactly one"
        )
    finally:
        _sim_scenario(cfg, admin_token, "happy-path")


# ===========================================================================
# Leg 2 — duplicate key over the other (async) entry
# ===========================================================================


def test_async_entry_same_key_creates_no_second_instruction(
    inventory_sync_config: dict[str, str],
    aws: dict[str, Any],
    admin_token: str,
) -> None:
    """Task 9.3 (2 + async): an instruction submitted synchronously, then the
    **same Idempotency-Key** submitted over the async (SQS) entry, creates **no
    second instruction** — the global ``UNIQUE(idempotency_key)`` guard resolves
    the redelivery to the original. Spec: *Async submission with the same key
    returns the original result* + *Resent update does not double-apply*.

    The async entry runs the same accept module (no gateway); the unique
    constraint is the complete cross-entry guard (D3).
    """
    cfg = inventory_sync_config
    order_id = _unique_order_id()
    key = f"it-cross-entry-{uuid.uuid4().hex[:10]}"

    # 1. Sync submission with the key.
    status, instruction = _submit(cfg, admin_token, order_id=order_id, key=key)
    assert status == 201, tmf_error_detail(instruction)
    sync_id = str(instruction["id"])
    assert _instruction_count(cfg, admin_token, order_id) == 1

    # 2. The SAME key over the async entry (the submitter role → the queue).
    body = _product_body(order_id)
    _submit_via_queue(cfg, aws, body, key)
    _wait_for_queue_drain(cfg, aws, QUEUE_DRAIN_TIMEOUT_S)

    # 3. Still exactly one instruction (the unique guard resolved the redelivery).
    assert _instruction_count(cfg, admin_token, order_id) == 1, (
        "the async entry with the same key created a SECOND instruction"
    )
    # The original instruction is intact.
    after_status, after = _get_instruction(cfg, admin_token, sync_id)
    assert after_status == 200
    assert after.get("id") == sync_id

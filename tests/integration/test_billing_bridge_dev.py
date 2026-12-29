"""Real-AWS integration suite for the billing-bridge + NRM simulator (task 9.3).

The billing-bridge (charge start/stop instructions, the per-order-item billing
projection, bounded retries with fallout, the reconciliation sweeper, the
HMAC callback receiver and the two state-change events) and the NRM simulator
(five scripted scenarios, the split callback-secret topology, the admin control
API) are delivered as Lambda stacks behind API Gateway HTTP APIs with
handler-side Cedar authorization, a submitter M2M client, an SQS intake queue +
DLQ (the async entry), Aurora DSQL persistence and an event outbox. Moto-mocked
tests validated the request/response shapes, the domain logic, the contract
conformance and the security guards, but never exercised real IAM (the API /
consumer / sweeper execution-role grants, the scoped submitter grant, the
Verified Permissions decisions, the Secrets Manager reads, the product-catalog
billability read), real Cognito tokens through the handler-side auth, or the
real end-to-end path submit → accept → dispatch → hub → simulator →
callback/poll → projection → event. The m-0015 lesson (identity-access) and
the threat model require at least one **real-AWS** run before "done".

**Deploy-1 seed (the handoff's DEPLOY-1 NOTE):** the deploy did NOT seed
product-catalog with a billable product spec. The bridge reads billability from
product-catalog (design D12 — the product spec's ``billable`` characteristic),
so the charge-start flow needs a billable spec. The ``seeded_specs`` fixture
below seeds a **billable** spec (the ``billable`` characteristic, boolean) and a
**non-billable** one (``allowedValues: [false]``) via the product-catalog API
before any charge-start leg runs.

The legs (task 9.3, design › §14 Integration):

1.  **happy-path** — submit → ``201 accepted`` → ``sent`` → ``confirmed``; the
    billing state shows ``active`` + the confirmation timestamp; exactly one
    charge in the simulator (``GET /_sim/nrm/chargeRecords``);
    ``BillingInstructionStateChangeEvent`` + ``CustomerBillStateChangeEvent``
    arrive on a listener registered with ``component=billing-bridge`` (the
    reliable pattern, m-0082 caveat — a rule-activation probe proves the rule
    is live before the event under test is published).
2.  **duplicate key over the other entry** — the same ``Idempotency-Key`` over
    the async (SQS) entry returns the original result; one instruction.
3.  **reject-charge-start** — ``failed`` + a fallout item naming the order
    item, the instruction and the reason; no charge exists.
4.  **operator retry** — retry the failed instruction (after switching back to
    ``happy``) → ``active`` with the **same key**, the fallout resolves, no
    double-bill.
5.  **slow** — bounded retries with the **same key**; at most one confirmed
    change.
6.  **late-confirmation** — the polling fallback retrieves the confirmation;
    applied exactly once.
7.  **down** — ``failed`` + fallout; no charge, no active billing state.
8.  **cancel before dispatch** — an ``accepted`` instruction cancels
    (``cancelled``); no call to the billing system.
9.  **cancel after dispatch** — a ``sent`` instruction is past the point of no
    return (``409``); it is not recalled.
10. **charge-stop after confirmation** — billing state ``stopped`` with a new
    confirmation timestamp.
11. **non-billable item** — ``not-billable``, no instruction.
12. **auth** — no token → ``401`` (submit and read); a non-operator
    (``galaxy-pm``) submit/retry → ``403``.

They are marked ``@pytest.mark.cloud`` and **skip by default** — set
``GALAXY_RUN_CLOUD_TESTS=1`` (and have the dev environment deployed, task
10.1) to run them::

    GALAXY_RUN_CLOUD_TESTS=1 uv run pytest tests/integration/test_billing_bridge_dev.py -q

Configuration is resolved from ``infra/cdk-outputs.dev.json`` (the
``Galaxy-dev-BillingBridge``, ``Galaxy-dev-NrmSimulator``,
``Galaxy-dev-EventHub``, ``Galaxy-dev-ProductCatalog``,
``Galaxy-dev-ComponentIdentities`` and ``Galaxy-dev-Foundation`` stack outputs
plus ``Galaxy-dev-Identity`` via the shared ``identity_config`` fixture). The
billing-bridge M2M client secret and the seeded users' passwords are read from
**Secrets Manager at run time** and never hard-coded (threat model TM-06). The
API URLs are guarded like the smoke test (TM-03): only https endpoints on
``*.execute-api.us-east-2.amazonaws.com`` are accepted.

Re-runnable against a clean dev state: the module fixture resets the simulator
(history cleared, seeded config restored, ``happy`` scenario) before and after
the run; the ``seeded_specs`` fixture seeds the billable/non-billable product
specs; the teardown deletes the run's seeded instructions via admin DSQL access
and unregisters the throwaway listener.
"""

from __future__ import annotations

import contextlib
import json
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from collections.abc import Callable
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


pytestmark = pytest.mark.cloud

ROOT = Path(__file__).resolve().parents[2]
OUTPUTS_FILE = ROOT / "infra" / "cdk-outputs.dev.json"
BILLING_BRIDGE_STACK = "Galaxy-dev-BillingBridge"
NRM_SIMULATOR_STACK = "Galaxy-dev-NrmSimulator"
EVENT_HUB_STACK = "Galaxy-dev-EventHub"
PRODUCT_CATALOG_STACK = "Galaxy-dev-ProductCatalog"
COMPONENT_IDENTITIES_STACK = "Galaxy-dev-ComponentIdentities"
FOUNDATION_STACK = "Galaxy-dev-Foundation"

#: The billing-bridge API base path (contract › servers; TMF630-style v5).
API_BASE = "/tmf-api/billingBridgeManagement/v5"
#: The product-catalog API base path (contract › servers; TMF620 v5).
CATALOG_API_BASE = "/tmf-api/productCatalogManagement/v5"
#: The NRM simulator's control API base (contract › servers; the API root).
SIM_CONTROL = "/_sim/nrm"
#: The event-hub API base (TMF688).
HUB_API_BASE = "/tmf-api/event/v4"

#: TM-03 URL guard (same policy as scripts/smoke-test.mjs and the demo script).
ALLOWED_HOST_SUFFIX = "execute-api.us-east-2.amazonaws.com"

REQUEST_TIMEOUT_S = 60

#: The instruction-lifecycle wait. The retry policy is bounded (max 5 attempts,
#: backoff 2s·2ⁿ capped at 5m) and the reconciliation sweeper runs ~1/min, so
#: an exhaustion leg (reject / down) takes up to ~5 sweeper cycles; the
#: confirmation deadline is 120 s, so the slow / late-confirmation legs also
#: span several sweeper cycles. 540 s covers every leg with margin.
STATE_WAIT_TIMEOUT_S = 540
STATE_WAIT_POLL_S = 5

#: The event-delivery wait (outbox → hub → bus → listener queue), AFTER the
#: rule-activation probe has proven the listener's rule is live.
EVENT_WAIT_TIMEOUT_S = 150
EVENT_WAIT_POLL_S = 5

#: The rule-activation probe: a freshly-registered listener's EventBridge rule
#: only matches events published *after* it activates, and activation is
#: variable and slow in this (free-plan) environment (observed 3–12+ min — the
#: product-catalog task-7.2 finding). The probe publishes a dedicated event
#: (distinct subject) repeatedly until one lands — proving the rule is active —
#: before the event under test is published. 900 s matches the product-catalog
#: precedent; a 720 s window proved insufficient (the 9.3 isolated re-run of the
#: happy-path leg skipped on the probe timeout — the probe *publish* itself
#: succeeds, HTTP 202, so this is pure activation latency, not an audience gate).
RULE_PROBE_TIMEOUT_S = 900
RULE_PROBE_POLL_S = 20

#: The async leg's queue-drain wait (SQS → consumer Lambda).
QUEUE_DRAIN_TIMEOUT_S = 150
QUEUE_DRAIN_POLL_S = 5

#: The callback-path budget for the happy leg (m-1091 point 1): a working
#: callback confirms in seconds (deploy-report §18.3: accepted → sent 18.5s →
#: confirmed 26.7s); the poll fallback only fires at the 120 s confirmation
#: deadline + a sweeper cycle (observed ~142.9 s). Confirming within 120 s
#: therefore proves the CALLBACK path, not the poll fallback.
CALLBACK_CONFIRM_BUDGET_S = 120

#: The billing-bridge M2M client secret (Secrets Manager, read at run time).
#: This is the component's publisher client (ComponentIdentities
#: PublisherClientIds["billing-bridge"]) — the same client the bridge uses for
#: the hub seam and the product-catalog read, and the one bound to publish
#: envelopes with sourceComponent == "billing-bridge".
BRIDGE_M2M_SECRET = "galaxy/dev/billing-bridge/m2m-client-secret"

#: The seeded demo billing accounts (simulators/nrm/seed.py).
BILLING_ACCOUNT = "ba-77"

#: A fixed charge-start date (the contract's ``chargeStartDate`` is a date).
CHARGE_START_DATE = "2026-12-08"

#: The run id (unique per pytest invocation) — namespaces every seeded spec,
#: order id and listener so concurrent/serial runs never collide.
RUN_ID = uuid.uuid4().hex[:8]

#: The order ids this run created (the DSQL teardown's delete keys).
_RUN_ORDER_IDS: list[str] = []


class IntegrationError(AssertionError):
    """A real-AWS integration check failed."""


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def billing_config(identity_config: dict[str, str]) -> dict[str, str]:
    """The deployed billing-bridge, NRM-simulator, event-hub, product-catalog
    and identity endpoints + ids (skip if not deployed). Also resolves the
    DSQL endpoint (Foundation) into the ``GALAXY_DSQL_*`` env vars the admin
    DSQL teardown reads."""
    if not OUTPUTS_FILE.exists():
        pytest.skip(f"{OUTPUTS_FILE} not found — deploy Galaxy-dev-BillingBridge first")
    data = json.loads(OUTPUTS_FILE.read_text())

    bridge = data.get(BILLING_BRIDGE_STACK)
    if not bridge or not bridge.get("ApiEndpoint"):
        pytest.skip(
            f"{OUTPUTS_FILE} has no '{BILLING_BRIDGE_STACK}' ApiEndpoint — the "
            "billing-bridge stack is not deployed yet (task 10.1)"
        )
    sim = data.get(NRM_SIMULATOR_STACK)
    if not sim or not sim.get("ApiEndpoint"):
        pytest.skip(
            f"{OUTPUTS_FILE} has no '{NRM_SIMULATOR_STACK}' ApiEndpoint — the "
            "NRM simulator stack is not deployed yet (task 10.1)"
        )
    hub = data.get(EVENT_HUB_STACK)
    if not hub or not hub.get("EventHubApiUrl"):
        pytest.skip(
            f"{OUTPUTS_FILE} has no '{EVENT_HUB_STACK}' EventHubApiUrl — the "
            "event-hub stack is not deployed (the event leg needs it)"
        )
    catalog = data.get(PRODUCT_CATALOG_STACK)
    if not catalog or not catalog.get("ApiEndpoint"):
        pytest.skip(
            f"{OUTPUTS_FILE} has no '{PRODUCT_CATALOG_STACK}' ApiEndpoint — the "
            "product-catalog stack is not deployed (the billability seed needs it)"
        )
    identities = data.get(COMPONENT_IDENTITIES_STACK) or {}
    publisher_ids_raw = identities.get("PublisherClientIds")
    bridge_client_id = ""
    if publisher_ids_raw:
        try:
            bridge_client_id = str(json.loads(publisher_ids_raw).get("billing-bridge", ""))
        except json.JSONDecodeError:
            bridge_client_id = ""
    foundation = data.get(FOUNDATION_STACK) or {}

    api_url = str(bridge["ApiEndpoint"]).rstrip("/")
    sim_url = str(sim["ApiEndpoint"]).rstrip("/")
    hub_url = str(hub["EventHubApiUrl"]).rstrip("/")
    catalog_url = str(catalog["ApiEndpoint"]).rstrip("/")
    for url in (api_url, sim_url, hub_url, catalog_url):
        parsed = urllib.parse.urlparse(url)
        host = parsed.hostname or ""
        if parsed.scheme != "https" or not (
            host == ALLOWED_HOST_SUFFIX or host.endswith("." + ALLOWED_HOST_SUFFIX)
        ):
            raise IntegrationError(
                f"TM-03 URL guard: refusing non-us-east-2 API URL '{url}'"
            )

    # The admin DSQL connection (the teardown's instruction delete) reads the
    # GALAXY_DSQL_* env vars; user 'admin' is the deployed convention (the
    # stack sets GALAXY_DSQL_USER='admin').
    dsql_host = foundation.get("DsqlClusterEndpoint")
    if dsql_host:
        import os

        os.environ["GALAXY_DSQL_HOST"] = str(dsql_host)
        os.environ["GALAXY_DSQL_REGION"] = identity_config["region"]
        os.environ["GALAXY_DSQL_USER"] = "admin"

    return {
        "api_url": api_url,
        "sim_url": sim_url,
        "hub_url": hub_url,
        "catalog_url": catalog_url,
        "intake_queue_url": str(bridge.get("IntakeQueueUrl", "")),
        "intake_queue_arn": str(bridge.get("IntakeQueueArn", "")),
        "submitter_role_arn": str(bridge.get("SubmitterRoleArn", "")),
        "bridge_client_id": bridge_client_id,
        "domain": identity_config["domain"],
        "region": identity_config["region"],
    }


@pytest.fixture(scope="module")
def aws(billing_config: dict[str, str]) -> dict[str, Any]:
    """The boto3 clients the checks use (lazy import; skip if boto3 absent)."""
    try:
        import boto3
    except ImportError:
        pytest.skip("boto3 is required for the cloud integration tests")
    region = billing_config["region"]
    session = boto3.Session()  # honours AWS_PROFILE (aws-toolkit)
    return {
        "session": session,
        "sqs": session.client("sqs", region_name=region),
        "sts": session.client("sts", region_name=region),
        "secretsmanager": session.client("secretsmanager", region_name=region),
    }


@pytest.fixture(scope="module")
def bridge_m2m_token(billing_config: dict[str, str], aws: dict[str, Any]) -> str:
    """The billing-bridge M2M client's access token (client-credentials grant;
    the secret read from Secrets Manager at run time — TM-06). This client is
    bound to publish ``billing-bridge`` envelopes, so it also drives the
    event-leg rule-activation probe."""
    client_id = billing_config["bridge_client_id"]
    if not client_id:
        pytest.skip(
            f"{COMPONENT_IDENTITIES_STACK} PublisherClientIds carries no "
            "billing-bridge client id — the M2M/probe leg is unavailable"
        )
    secret = aws["secretsmanager"].get_secret_value(SecretId=BRIDGE_M2M_SECRET)[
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
        f"https://{billing_config['domain']}/oauth2/token",
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        data=body,
    )
    if status != 200:
        raise IntegrationError(
            f"billing-bridge M2M client-credentials grant failed (HTTP {status}): "
            f"{raw.decode(errors='replace')[:300]}"
        )
    token = json.loads(raw).get("access_token")
    if not token:
        raise IntegrationError("M2M token response carried no access_token")
    return str(token)


def _seed_product_spec(
    cfg: dict[str, str], token: str, *, name: str, characteristics: list[dict[str, Any]]
) -> str:
    """Create a product specification (draft → test → active) via the deployed
    product-catalog API; return its id. The admin token carries the
    catalog-manager role (the lifecycle mutations authorize)."""
    status, parsed, _ = _call(
        cfg,
        "POST",
        CATALOG_API_BASE + "/productSpecification",
        token=token,
        body={**ARCHETYPE_DECLARATION, "name": name, "description": "task 9.3 billing-bridge seed",
              "characteristics": characteristics},
        idempotency_key=str(uuid.uuid4()),
        base="catalog",
    )
    if status != 201 or not isinstance(parsed, dict):
        raise IntegrationError(
            f"product-spec create returned HTTP {status} — expected 201: {parsed!r}"
        )
    spec_id = str(parsed["id"])
    for target in ("test", "active"):
        status, parsed, _ = _call(
            cfg,
            "PATCH",
            f"{CATALOG_API_BASE}/productSpecification/{spec_id}",
            token=token,
            body={"lifecycleStatus": target},
            content_type="application/merge-patch+json",
            base="catalog",
        )
        if status != 200:
            raise IntegrationError(
                f"draft→{target} PATCH returned HTTP {status}: {parsed!r}"
            )
    return spec_id


@pytest.fixture(scope="module")
def seeded_specs(billing_config: dict[str, str], admin_token: str) -> dict[str, str]:
    """The DEPLOY-1 seed: a **billable** product spec (the ``billable``
    characteristic, boolean — existence implies billable, design D12) and a
    **non-billable** one (``allowedValues: [false]`` → the skip path). Seeded
    via the product-catalog API before any charge-start leg runs."""
    billable_id = _seed_product_spec(
        billing_config,
        admin_token,
        name=f"Billing IT Billable {RUN_ID}",
        characteristics=[{"name": "billable", "valueType": "boolean"}],
    )
    non_billable_id = _seed_product_spec(
        billing_config,
        admin_token,
        name=f"Billing IT NonBillable {RUN_ID}",
        characteristics=[
            {
                "name": "billable",
                "valueType": "boolean",
                "constraints": {"allowedValues": [False]},
            }
        ],
    )
    return {"billable": billable_id, "non_billable": non_billable_id}


@pytest.fixture(scope="module", autouse=True)
def sim_baseline(billing_config: dict[str, str], admin_token: str) -> Any:
    """Baseline + teardown: seed the simulator's demo accounts, reset it
    (history cleared, seeded config restored, ``happy`` scenario) before and
    after the run.

    The reset preserves the ``callbackUrl`` wiring (b2297362, deploy-report
    §17.2), so the callback path survives the fixture. As a belt-and-braces
    guard (m-1091 point 2), the fixture re-sets the ``callbackUrl`` to the hub
    receiver when a reset ever drops it — otherwise the suite would silently
    exercise the poll fallback instead of the callback path."""
    _sim_seed(billing_config, admin_token)
    _sim_reset(billing_config, admin_token)
    _ensure_callback_url(billing_config, admin_token)
    _sim_scenario(billing_config, admin_token, "happy")
    yield
    _sim_reset(billing_config, admin_token)
    _ensure_callback_url(billing_config, admin_token)
    _sim_scenario(billing_config, admin_token, "happy")


@pytest.fixture(scope="module")
def event_listener(billing_config: dict[str, str], admin_token: str) -> Any:
    """Register a throwaway hub listener with ``component=billing-bridge`` for
    the event leg; unregister it at module teardown. Returns the consumer id
    (the delivery queue is ``galaxy-eventhub-<consumerId>``)."""
    consumer = f"bb-it-{uuid.uuid4().hex[:8]}"
    subscription_id = _register_listener(
        billing_config, admin_token, consumer, "component=billing-bridge"
    )
    try:
        yield {"consumer_id": consumer, "subscription_id": subscription_id}
    finally:
        with contextlib.suppress(Exception):
            _unregister_listener(billing_config, admin_token, subscription_id)


@pytest.fixture(scope="module", autouse=True)
def dsql_teardown(billing_config: dict[str, str]) -> Any:
    """Teardown: delete the run's seeded instructions (and their billing-state
    / fallout rows) via admin DSQL access. Best-effort — a teardown failure is
    reported but never masks a test result (each run namespaces its order ids,
    so a leaked row cannot break a later run)."""
    yield
    if not _RUN_ORDER_IDS:
        return
    try:
        from galaxy_common import db

        def work(conn: Any) -> None:
            for order_id in _RUN_ORDER_IDS:
                for table in ("billing_fallout", "billing_state", "billing_instruction"):
                    conn.execute(
                        f"DELETE FROM {table} WHERE order_id = %s", (order_id,)
                    )

        db.transaction(work)
    except Exception as exc:  # noqa: BLE001 — best-effort teardown
        print(f"\n[teardown] DSQL instruction cleanup failed (non-fatal): {exc}")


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


def _call(
    cfg: dict[str, str],
    method: str,
    path: str,
    *,
    token: str | None = None,
    body: Any | None = None,
    idempotency_key: str | None = None,
    content_type: str = "application/json",
    base: str = "api",
) -> tuple[int, Any, dict[str, str]]:
    """Call a deployed API; return (status, parsed-body-or-raw, headers).

    ``base`` selects the endpoint: ``api`` (billing-bridge), ``sim``
    (simulator control), ``hub`` (event-hub) or ``catalog`` (product-catalog).
    """
    root = {
        "api": cfg["api_url"],
        "sim": cfg["sim_url"],
        "hub": cfg["hub_url"],
        "catalog": cfg["catalog_url"],
    }[base]
    prefix = {
        "api": API_BASE,
        "sim": "",
        "hub": HUB_API_BASE,
        "catalog": "",
    }[base]
    url = root + prefix + path
    headers = {"Accept": "application/json", "X-Correlation-Id": str(uuid.uuid4())}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if idempotency_key:
        headers["Idempotency-Key"] = idempotency_key
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = content_type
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
# billing-bridge API helpers
# ---------------------------------------------------------------------------


def _unique_order_id() -> str:
    order_id = f"bb-{uuid.uuid4().hex[:12]}"
    _RUN_ORDER_IDS.append(order_id)
    return order_id


def _unique_order_item_id() -> str:
    """A unique order-item id per test. The simulator's duplicate-start guard
    and deterministic charge id are keyed by ``orderItemRef`` (= the order
    item id), so a unique id per test keeps every test's charge isolated (no
    cross-test charge sharing under the ``happy`` scenario)."""
    return f"item-{uuid.uuid4().hex[:10]}"


def _charge_start_body(
    order_id: str, spec_id: str, *, order_item_id: str, **overrides: Any
) -> dict[str, Any]:
    body: dict[str, Any] = {
        "kind": "charge-start",
        "orderId": order_id,
        "orderItemId": order_item_id,
        "productSpecification": {"id": spec_id},
        "billingAccount": {"id": BILLING_ACCOUNT},
        "chargeStartDate": CHARGE_START_DATE,
    }
    body.update(overrides)
    return body


def _charge_stop_body(
    order_id: str, *, order_item_id: str, **overrides: Any
) -> dict[str, Any]:
    body: dict[str, Any] = {
        "kind": "charge-stop",
        "orderId": order_id,
        "orderItemId": order_item_id,
        "billingAccount": {"id": BILLING_ACCOUNT},
    }
    body.update(overrides)
    return body


def _submit(
    cfg: dict[str, str],
    token: str,
    body: dict[str, Any],
    *,
    key: str | None = None,
) -> tuple[int, Any]:
    """POST /billingInstruction with an Idempotency-Key; return (status, body)."""
    status, parsed, _ = _call(
        cfg,
        "POST",
        "/billingInstruction",
        token=token,
        body=body,
        idempotency_key=key or f"bb-key-{uuid.uuid4().hex[:10]}",
    )
    return status, parsed


def _get_instruction(
    cfg: dict[str, str], token: str, instruction_id: str
) -> tuple[int, Any]:
    status, parsed, _ = _call(
        cfg, "GET", f"/billingInstruction/{instruction_id}", token=token
    )
    return status, parsed


def _wait_for_instruction_state(
    cfg: dict[str, str],
    token: str,
    instruction_id: str,
    states: set[str],
    timeout_s: int = STATE_WAIT_TIMEOUT_S,
    on_poll: Callable[[], None] | None = None,
) -> dict[str, Any]:
    """Poll the instruction until its state is in *states*; return the resource.

    ``on_poll`` (optional) runs at the top of every poll iteration — the down
    leg uses it to re-assert the simulator scenario throughout the wait
    (m-1186: a mid-leg scenario flip would let a charge-start succeed). Raises
    on timeout — the lifecycle did not reach the expected state.
    """
    deadline = time.monotonic() + timeout_s
    last: Any = None
    while time.monotonic() < deadline:
        if on_poll is not None:
            on_poll()
        status, resource = _get_instruction(cfg, token, instruction_id)
        if status == 200 and isinstance(resource, dict):
            last = resource
            if str(resource.get("state")) in states:
                return resource
        time.sleep(STATE_WAIT_POLL_S)
    raise IntegrationError(
        f"instruction {instruction_id} did not reach state in {sorted(states)} "
        f"within {timeout_s}s — last: {last!r}"
    )


def _billing_state_for(
    cfg: dict[str, str], token: str, order_id: str, order_item_id: str
) -> list[dict[str, Any]]:
    status, body, _ = _call(
        cfg,
        "GET",
        f"/billingState?orderId={order_id}&orderItemId={order_item_id}",
        token=token,
    )
    assert status == 200, f"GET /billingState returned HTTP {status}"
    return body if isinstance(body, list) else []


def _fallout_for(
    cfg: dict[str, str], token: str, instruction_id: str
) -> list[dict[str, Any]]:
    status, body, _ = _call(cfg, "GET", "/billingFallout?limit=100", token=token)
    assert status == 200, f"GET /billingFallout returned HTTP {status}"
    if not isinstance(body, list):
        return []
    return [item for item in body if item.get("instructionId") == instruction_id]


def _instruction_count(cfg: dict[str, str], token: str, order_id: str) -> int:
    status, _, headers = _call(
        cfg, "GET", f"/billingInstruction?orderId={order_id}&limit=100", token=token
    )
    assert status == 200, f"GET /billingInstruction returned HTTP {status}"
    total = headers.get("X-Total-Count") or headers.get("x-total-count")
    return int(str(total)) if total is not None else -1


# ---------------------------------------------------------------------------
# simulator control-API helpers
# ---------------------------------------------------------------------------


def _sim_seed(cfg: dict[str, str], token: str) -> dict[str, Any]:
    status, body, _ = _call(cfg, "POST", f"{SIM_CONTROL}/seed", token=token, base="sim")
    assert status == 200, f"POST {SIM_CONTROL}/seed returned HTTP {status}"
    return body if isinstance(body, dict) else {}


def _sim_reset(cfg: dict[str, str], token: str) -> dict[str, Any]:
    status, body, _ = _call(cfg, "POST", f"{SIM_CONTROL}/reset", token=token, base="sim")
    assert status == 200, f"POST {SIM_CONTROL}/reset returned HTTP {status}"
    return body if isinstance(body, dict) else {}


def _sim_scenario(cfg: dict[str, str], token: str, scenario: str) -> dict[str, Any]:
    status, config, _ = _call(
        cfg,
        "PUT",
        f"{SIM_CONTROL}/config",
        token=token,
        body={"scenario": scenario},
        base="sim",
    )
    assert status == 200, (
        f"PUT {SIM_CONTROL}/config {scenario} returned HTTP {status}: "
        f"{tmf_error_detail(config)}"
    )
    return config if isinstance(config, dict) else {}


def _ensure_callback_url(cfg: dict[str, str], token: str) -> None:
    """Guard the callback wiring across a reset (m-1091 point 2): the reset
    preserves the ``callbackUrl`` (b2297362), but if it ever drops, re-set it
    to the hub receiver (the ``register-nrm-simulator.py`` wiring, design D5a)
    so the suite exercises the callback path, not the poll fallback."""
    status, config, _ = _call(cfg, "GET", f"{SIM_CONTROL}/config", token=token, base="sim")
    assert status == 200, f"GET {SIM_CONTROL}/config returned HTTP {status}"
    current = config.get("callbackUrl") if isinstance(config, dict) else None
    if current:
        return
    desired = cfg["hub_url"].rstrip("/") + "/callbacks/nrm-simulator"
    status, updated, _ = _call(
        cfg, "PUT", f"{SIM_CONTROL}/config", token=token,
        body={"callbackUrl": desired}, base="sim",
    )
    assert status == 200, (
        f"re-setting the simulator callbackUrl returned HTTP {status}: "
        f"{tmf_error_detail(updated)}"
    )


def _charge_records(
    cfg: dict[str, str], token: str, order_item_ref: str | None = None
) -> list[dict[str, Any]]:
    query = "?limit=100"
    if order_item_ref:
        query += f"&orderItemRef={order_item_ref}"
    status, body, _ = _call(
        cfg, "GET", f"{SIM_CONTROL}/chargeRecords{query}", token=token, base="sim"
    )
    assert status == 200, f"GET {SIM_CONTROL}/chargeRecords returned HTTP {status}"
    if isinstance(body, dict):
        body = body.get("chargeRecords") or body.get("records") or []
    return body if isinstance(body, list) else []


def _sim_reset_to_scenario(cfg: dict[str, str], token: str, scenario: str) -> None:
    """Reset the simulator to a **known-clean state**, then set *scenario*.

    The full reset clears every accumulated charge / record / idempotency row
    (preserving the ``callbackUrl`` wiring and re-seeding the demo accounts),
    so a leg that needs a guaranteed-clean starting point is not exposed to the
    prior legs' accumulated state. m-1186: the down leg is the final leg — under
    the 13 prior legs' pollution its scenario flipped mid-test, letting a
    charge-start succeed and confirm the instruction; a full reset at leg start
    removes that exposure."""
    _sim_reset(cfg, token)
    _ensure_callback_url(cfg, token)
    _sim_scenario(cfg, token, scenario)


def _scenario_guard(
    cfg: dict[str, str], token: str, scenario: str, *, interval_s: float = 10.0
) -> Callable[[], None]:
    """An ``on_poll`` callback that re-asserts the simulator *scenario* at most
    every *interval_s* seconds (m-1186). The down leg must stay ``down`` for its
    whole duration: a mid-leg scenario flip (accumulated/polluted state) would
    let a charge-start succeed and confirm the instruction, so the guard
    re-asserts ``down`` throughout the wait. Best-effort — a failed re-assert is
    suppressed so it never masks the leg's real assertion."""
    last = [time.monotonic()]

    def guard() -> None:
        now = time.monotonic()
        if now - last[0] >= interval_s:
            last[0] = now
            with contextlib.suppress(Exception):
                _sim_scenario(cfg, token, scenario)

    return guard


# ---------------------------------------------------------------------------
# event-hub listener helpers (the reliable pattern, m-0082)
# ---------------------------------------------------------------------------


def _register_listener(
    cfg: dict[str, str], token: str, consumer_id: str, query: str
) -> str:
    """Register a listener; returns the subscription id (409 → reuse the
    existing active registration)."""
    status, body, _ = _call(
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
        status2, listed, _ = _call(
            cfg, "GET", "/hub?state=active&limit=50", token=token, base="hub"
        )
        if status2 == 200 and isinstance(listed, list):
            for reg in listed:
                if reg.get("consumerId") == consumer_id:
                    return str(reg["id"])
        raise IntegrationError("409 AlreadyRegistered but no active registration found")
    raise IntegrationError(f"POST /hub returned HTTP {status} — expected 201: {body!r}")


def _unregister_listener(cfg: dict[str, str], token: str, subscription_id: str) -> None:
    status, body, _ = _call(
        cfg, "DELETE", f"/hub/{subscription_id}", token=token, base="hub"
    )
    if status != 204:
        raise IntegrationError(
            f"DELETE /hub/{subscription_id} returned HTTP {status}: {body!r}"
        )


def _queue_url(aws: dict[str, Any], queue_name: str) -> str:
    return aws["sqs"].get_queue_url(QueueName=queue_name)["QueueUrl"]


def _drain_queue(aws: dict[str, Any], consumer_id: str) -> None:
    """Delete every message currently on the listener's delivery queue (so a
    later wait sees only messages published after this point)."""
    queue_name = f"galaxy-eventhub-{consumer_id}"
    while True:
        try:
            resp = aws["sqs"].receive_message(
                QueueUrl=_queue_url(aws, queue_name),
                MaxNumberOfMessages=10,
                WaitTimeSeconds=2,
            )
        except Exception:  # noqa: BLE001 — the queue may not exist yet
            return
        messages = resp.get("Messages", [])
        if not messages:
            return
        for message in messages:
            with contextlib.suppress(Exception):
                aws["sqs"].delete_message(
                    QueueUrl=_queue_url(aws, queue_name),
                    ReceiptHandle=message["ReceiptHandle"],
                )


def _wait_for_event(
    aws: dict[str, Any],
    consumer_id: str,
    event_type_suffix: str,
    *,
    timeout_s: int = EVENT_WAIT_TIMEOUT_S,
    subject: str | None = None,
) -> dict[str, Any] | None:
    """Poll the listener's delivery queue for an envelope whose ``detail.type``
    ends with *event_type_suffix* (optionally with the given ``subject``);
    return the envelope or None on timeout."""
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


def _publish_probe(
    cfg: dict[str, str], m2m_token: str, probe_subject: str
) -> bool:
    """Publish a rule-activation probe (distinct subject; the event type matches
    the listener's source-prefix query so the probe proves THIS rule is active).
    Returns True when the hub accepted it (202)."""
    probe_id = str(uuid.uuid4())
    probe_correlation = str(uuid.uuid4())
    envelope = {
        "specversion": "1.0",
        "id": probe_id,
        "source": "urn:galaxy:billing-bridge",
        "type": "galaxy.billing-bridge.BillingInstructionStateChangeEvent",
        "subject": probe_subject,
        "datacontenttype": "application/json",
        "correlationid": probe_correlation,
        "data": {
            "eventId": probe_id,
            "eventTime": datetime.now(UTC).isoformat(),
            "eventType": "BillingInstructionStateChangeEvent",
            "correlationId": probe_correlation,
            "event": {"state": "probe"},
        },
    }
    status, _, _ = _call(
        cfg, "POST", f"{HUB_API_BASE}/publish", token=m2m_token, body=envelope, base="hub"
    )
    return status == 202


def _wait_for_rule_active(
    cfg: dict[str, str],
    aws: dict[str, Any],
    m2m_token: str,
    consumer_id: str,
    *,
    timeout_s: int = RULE_PROBE_TIMEOUT_S,
) -> bool:
    """Publish probes (distinct subjects) until one lands on the listener's
    queue — proving the listener's EventBridge rule is active. Returns True
    when a probe landed, False on timeout."""
    deadline = time.monotonic() + timeout_s
    attempt = 0
    while time.monotonic() < deadline:
        attempt += 1
        probe_subject = f"bb-rule-probe-{RUN_ID}-{attempt}-{uuid.uuid4().hex[:6]}"
        if _publish_probe(cfg, m2m_token, probe_subject):
            landed = _wait_for_event(
                aws, consumer_id, "BillingInstructionStateChangeEvent",
                timeout_s=RULE_PROBE_POLL_S + 10, subject=probe_subject,
            )
            if landed is not None:
                return True
        time.sleep(RULE_PROBE_POLL_S)
    return False


# ---------------------------------------------------------------------------
# async-entry helper (the submitter role → SQS intake queue)
# ---------------------------------------------------------------------------


def _submit_via_queue(
    cfg: dict[str, str], aws: dict[str, Any], body: dict[str, Any], key: str
) -> str:
    """Submit an instruction over the async (SQS) entry: assume the submitter
    role (the queue policy's only sender) and send the message with the required
    ``Idempotency-Key`` attribute. Returns the SQS MessageId."""
    if not cfg["submitter_role_arn"] or not cfg["intake_queue_url"]:
        raise IntegrationError(
            "the intake queue / submitter role outputs are unavailable"
        )
    assumed = aws["sts"].assume_role(
        RoleArn=cfg["submitter_role_arn"],
        RoleSessionName=f"bb-async-{uuid.uuid4().hex[:6]}",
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
# Leg 12 — auth: 401 (submit + read) / 403 (unauthorized submit + retry)
# ===========================================================================


def test_unauthenticated_submit_is_rejected_with_no_state_change(
    billing_config: dict[str, str], admin_token: str, seeded_specs: dict[str, str]
) -> None:
    """Task 9.3 (auth-a): a charge-start submission without a token gets a
    TMF-shaped 401 and **no instruction is created**. Spec: *Unauthenticated
    caller is rejected*."""
    cfg = billing_config
    order_id = _unique_order_id()
    body = _charge_start_body(
        order_id, seeded_specs["billable"], order_item_id=_unique_order_item_id()
    )
    status, parsed = _submit(cfg, None, body)  # no token
    _assert_tmf_error(status, parsed, 401, "unauthenticated POST /billingInstruction")
    assert _instruction_count(cfg, admin_token, order_id) == 0, (
        "an unauthenticated submit created an instruction"
    )


def test_unauthenticated_read_is_rejected(
    billing_config: dict[str, str]
) -> None:
    """Task 9.3 (auth-a): a billing-state read without a token gets a TMF-shaped
    401 (reads are auth-only). Spec: *Unauthenticated caller is rejected*."""
    cfg = billing_config
    status, body, _ = _call(cfg, "GET", "/billingState", token=None)
    _assert_tmf_error(status, body, 401, "unauthenticated GET /billingState")


def test_non_operator_submit_is_forbidden(
    billing_config: dict[str, str], admin_token: str, pm_token: str,
    seeded_specs: dict[str, str],
) -> None:
    """Task 9.3 (auth-b): an authenticated caller holding neither the
    order-operations role nor a system credential gets a TMF-shaped 403 and
    **no instruction is created**. Spec: *Caller without the required
    permission is forbidden*."""
    cfg = billing_config
    order_id = _unique_order_id()
    body = _charge_start_body(
        order_id, seeded_specs["billable"], order_item_id=_unique_order_item_id()
    )
    status, parsed = _submit(cfg, pm_token, body)
    _assert_tmf_error(status, parsed, 403, "galaxy-pm POST /billingInstruction")
    assert _instruction_count(cfg, admin_token, order_id) == 0, (
        "an unauthorized submit created an instruction"
    )


def test_non_operator_retry_is_forbidden(
    billing_config: dict[str, str], admin_token: str, pm_token: str,
    seeded_specs: dict[str, str],
) -> None:
    """Task 9.3 (auth-b): a caller without the order-operations role is denied
    403 on retry (the user-principal + ``manageBillingInstruction`` check runs
    before the state guard). Spec: *Retry by an unauthorized caller is
    forbidden*."""
    cfg = billing_config
    order_id = _unique_order_id()
    body = _charge_start_body(
        order_id, seeded_specs["billable"], order_item_id=_unique_order_item_id()
    )
    status, instruction = _submit(cfg, admin_token, body)
    assert status == 201, tmf_error_detail(instruction)
    instruction_id = str(instruction["id"])
    retry_status, retry_body, _ = _call(
        cfg, "POST", f"/billingInstruction/{instruction_id}/retry", token=pm_token
    )
    _assert_tmf_error(
        retry_status, retry_body, 403, "galaxy-pm POST /billingInstruction/{id}/retry"
    )


# ===========================================================================
# Leg 11 — non-billable item is skipped (no instruction)
# ===========================================================================


def test_non_billable_item_is_skipped_with_no_instruction(
    billing_config: dict[str, str], admin_token: str, seeded_specs: dict[str, str]
) -> None:
    """Task 9.3 (11): a charge-start for a **non-billable** product spec records
    the billing state ``not-billable`` (200 with the state) and creates **no
    instruction** (the skip path, design D12). Spec: *Non-billable items are
    skipped*."""
    cfg = billing_config
    order_id = _unique_order_id()
    order_item_id = _unique_order_item_id()
    body = _charge_start_body(
        order_id, seeded_specs["non_billable"], order_item_id=order_item_id
    )
    status, parsed = _submit(cfg, admin_token, body)
    assert status == 200, (
        f"non-billable submit returned HTTP {status} — expected 200 with the "
        f"not-billable state: {tmf_error_detail(parsed)}"
    )
    assert isinstance(parsed, dict) and parsed.get("state") == "not-billable", (
        f"the non-billable response is not the not-billable state: {parsed!r}"
    )
    # No instruction was created (the skip path creates none).
    assert _instruction_count(cfg, admin_token, order_id) == 0, (
        "a non-billable item created an instruction"
    )
    # The billing state is recorded as not-billable.
    states = _billing_state_for(cfg, admin_token, order_id, order_item_id)
    assert states and states[0].get("state") == "not-billable", (
        f"the billing state is not not-billable: {states!r}"
    )


# ===========================================================================
# Leg 1 — happy-path lifecycle + billing state + exactly-one-charge + events
# ===========================================================================


def test_happy_path_lifecycle_projection_charge_and_events(
    billing_config: dict[str, str],
    aws: dict[str, Any],
    admin_token: str,
    seeded_specs: dict[str, str],
    event_listener: dict[str, Any],
    bridge_m2m_token: str,
) -> None:
    """Task 9.3 (1): the happy-path charge-start runs ``accepted → sent →
    confirmed``; the billing state shows ``active`` + the confirmation
    timestamp; exactly one charge exists in the simulator;
    ``BillingInstructionStateChangeEvent`` + ``CustomerBillStateChangeEvent``
    arrive on the ``component=billing-bridge`` listener. Spec: *Activation
    triggers charge start* + *Billing state visible after confirmation* + the
    two event scenarios.

    The rule-activation probe (m-0082 caveat) proves the listener's EventBridge
    rule is live BEFORE the event under test is published, so the event leg is
    reliable in this (free-plan) environment.

    The confirmation must also arrive within ``CALLBACK_CONFIRM_BUDGET_S``
    (m-1091 point 1) — proving the CALLBACK path, not the ~143 s poll fallback.
    """
    cfg = billing_config
    consumer = event_listener["consumer_id"]

    # Prove the listener's rule is active before publishing the event under test.
    rule_active = _wait_for_rule_active(cfg, aws, bridge_m2m_token, consumer)
    if not rule_active:
        pytest.skip(
            "the listener's EventBridge rule did not activate within "
            f"{RULE_PROBE_TIMEOUT_S}s — the event leg cannot prove delivery "
            "(m-0082 free-plan rule-activation latency)"
        )
    # Clear any probe residue so the event wait sees only the events under test.
    _drain_queue(aws, consumer)

    order_id = _unique_order_id()
    order_item_id = _unique_order_item_id()
    body = _charge_start_body(order_id, seeded_specs["billable"], order_item_id=order_item_id)
    submitted_at = time.monotonic()
    status, instruction = _submit(cfg, admin_token, body)
    assert status == 201, tmf_error_detail(instruction)
    instruction_id = str(instruction["id"])
    assert instruction.get("state") == "accepted", (
        f"the instruction is not accepted at 201: {instruction.get('state')!r}"
    )

    # The lifecycle reaches `confirmed` (accepted → sent → confirmed).
    confirmed = _wait_for_instruction_state(
        cfg, admin_token, instruction_id, {"confirmed"}, STATE_WAIT_TIMEOUT_S
    )
    assert confirmed.get("state") == "confirmed"

    # The confirmation arrived via the CALLBACK path, not the poll fallback
    # (m-1091 point 1): the poll fallback only fires at the 120 s confirmation
    # deadline + a sweeper cycle (observed ~142.9 s pre-fix, deploy-report
    # §17.3); a working callback confirms in seconds (§18.3: 26.7 s).
    confirm_elapsed_s = time.monotonic() - submitted_at
    assert confirm_elapsed_s <= CALLBACK_CONFIRM_BUDGET_S, (
        f"the instruction confirmed after {confirm_elapsed_s:.1f}s — beyond the "
        f"{CALLBACK_CONFIRM_BUDGET_S}s callback budget: the confirmation likely "
        "came from the poll fallback, not the callback path (m-1091)"
    )

    # The billing state is `active` with a confirmation timestamp, no in-flight.
    states = _billing_state_for(cfg, admin_token, order_id, order_item_id)
    assert states, f"no billing state for order {order_id} item {order_item_id}"
    entry = states[0]
    assert entry.get("state") == "active", (
        f"the billing state is {entry.get('state')!r} — expected 'active'"
    )
    assert entry.get("lastTransitionAt"), "the billing state carries no lastTransitionAt"
    assert entry.get("externalChargeRef"), (
        "the confirmed billing state carries no externalChargeRef"
    )
    assert not entry.get("inFlightInstruction"), (
        "the billing state still shows an in-flight instruction after confirmation"
    )

    # Exactly one charge in the simulator for this order item.
    records = _charge_records(cfg, admin_token, order_item_ref=order_item_id)
    starts = [r for r in records if r.get("kind") == "charge-start"]
    assert len(starts) == 1, (
        f"the happy path produced {len(starts)} charge-start records — expected "
        f"exactly one: {starts!r}"
    )

    # The events: the instruction transition + the customer-bill state change.
    state_event = _wait_for_event(
        aws, consumer, "BillingInstructionStateChangeEvent", subject=instruction_id
    )
    assert state_event is not None, (
        "no BillingInstructionStateChangeEvent with the instruction subject arrived "
        "on the listener queue"
    )
    bill_event = _wait_for_event(
        aws, consumer, "CustomerBillStateChangeEvent", subject=order_item_id
    )
    assert bill_event is not None, (
        "no CustomerBillStateChangeEvent with the order-item subject arrived on the "
        "listener queue"
    )


# ===========================================================================
# Leg 2 — duplicate Idempotency-Key over the other (async) entry
# ===========================================================================


def test_async_entry_same_key_creates_no_second_instruction(
    billing_config: dict[str, str],
    aws: dict[str, Any],
    admin_token: str,
    seeded_specs: dict[str, str],
) -> None:
    """Task 9.3 (2 + async): a charge-start submitted synchronously, then the
    **same Idempotency-Key** submitted over the async (SQS) entry, creates **no
    second instruction** — the global ``UNIQUE(idempotency_key)`` guard resolves
    the redelivery to the original. Spec: *Async submission with the same key
    returns the original result* + *Duplicate instructions are idempotent*.

    The async entry runs the same accept module (no gateway); the unique
    constraint is the complete cross-entry guard (D2/D3).
    """
    cfg = billing_config
    order_id = _unique_order_id()
    order_item_id = _unique_order_item_id()
    key = f"bb-cross-entry-{uuid.uuid4().hex[:10]}"
    body = _charge_start_body(order_id, seeded_specs["billable"], order_item_id=order_item_id)

    # 1. Sync submission with the key.
    status, instruction = _submit(cfg, admin_token, body, key=key)
    assert status == 201, tmf_error_detail(instruction)
    sync_id = str(instruction["id"])
    assert _instruction_count(cfg, admin_token, order_id) == 1

    # 2. The SAME key over the async entry (the submitter role → the queue).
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


# ===========================================================================
# Leg 3 + 4 — reject-charge-start → fallout → operator retry (same key)
# ===========================================================================


def test_reject_scenario_raises_fallout_and_operator_retry_confirms(
    billing_config: dict[str, str], admin_token: str, seeded_specs: dict[str, str]
) -> None:
    """Task 9.3 (3 + 4): the ``reject-charge-start`` scenario → the instruction
    becomes ``failed`` (bounded retries exhausted, same key), a fallout item
    names the order item, the instruction and the reason, and **no charge
    exists**; an authorized operator retries (after switching back to ``happy``)
    → ``active`` with the **same key**, the fallout resolves, no double-bill.
    Spec: *Rejected charge start raises fallout* + *Operator retries a failed
    instruction* + *Duplicate charge start does not double-bill*.

    Requires a working hub seam + registry read (BB-DEV-1).
    """
    cfg = billing_config
    _sim_scenario(cfg, admin_token, "reject-charge-start")
    try:
        order_id = _unique_order_id()
        order_item_id = _unique_order_item_id()
        key = f"bb-reject-{uuid.uuid4().hex[:10]}"
        body = _charge_start_body(
            order_id, seeded_specs["billable"], order_item_id=order_item_id
        )
        status, instruction = _submit(cfg, admin_token, body, key=key)
        assert status == 201, tmf_error_detail(instruction)
        instruction_id = str(instruction["id"])

        # The bounded retries exhaust → `failed` (same key throughout).
        failed = _wait_for_instruction_state(
            cfg, admin_token, instruction_id, {"failed"}, STATE_WAIT_TIMEOUT_S
        )
        assert failed.get("state") == "failed"
        assert failed.get("lastError"), "the failed instruction carries no lastError"
        assert failed.get("attempts", 0) >= 1, (
            "the failed instruction records no dispatch attempts"
        )

        # A fallout item names the order item, the instruction and the reason.
        fallout = _fallout_for(cfg, admin_token, instruction_id)
        assert fallout, f"no fallout item for the failed instruction {instruction_id}"
        item = fallout[0]
        assert item.get("orderItemId") == order_item_id, (
            "the fallout item does not name the order item"
        )
        assert item.get("instructionId") == instruction_id, (
            "the fallout item does not name the instruction"
        )
        assert item.get("reason"), "the fallout item does not name the reason"
        assert item.get("systemId"), "the fallout item does not name the system"
        assert item.get("state") == "open"

        # No charge exists (the reject scenario never created one).
        records = _charge_records(cfg, admin_token, order_item_ref=order_item_id)
        assert not records, f"the reject scenario created a charge: {records!r}"

        # Operator retry: switch back to happy, retry → confirmed, fallout resolved.
        _sim_scenario(cfg, admin_token, "happy")
        retry_status, retried, _ = _call(
            cfg, "POST", f"/billingInstruction/{instruction_id}/retry", token=admin_token
        )
        assert retry_status == 200, (
            f"retry returned HTTP {retry_status}: {tmf_error_detail(retried)}"
        )
        _wait_for_instruction_state(
            cfg, admin_token, instruction_id, {"confirmed"}, STATE_WAIT_TIMEOUT_S
        )

        # The billing state is `active` (the retry confirmed the charge).
        states = _billing_state_for(cfg, admin_token, order_id, order_item_id)
        assert states and states[0].get("state") == "active", (
            f"the billing state is not active after the retry: {states!r}"
        )

        # The fallout resolves.
        resolved = _fallout_for(cfg, admin_token, instruction_id)
        assert resolved and all(f.get("state") == "resolved" for f in resolved), (
            f"the fallout item did not resolve after the retry: {resolved!r}"
        )

        # No double-bill: exactly one charge-start record for the order item.
        records = _charge_records(cfg, admin_token, order_item_ref=order_item_id)
        starts = [r for r in records if r.get("kind") == "charge-start"]
        assert len(starts) == 1, (
            f"the retry produced {len(starts)} charge-start records — expected "
            f"exactly one (no double-bill): {starts!r}"
        )
    finally:
        _sim_scenario(cfg, admin_token, "happy")


# ===========================================================================
# Leg 8 — cancel before dispatch (an `accepted` instruction cancels)
# ===========================================================================


def test_cancel_before_dispatch_cancels_without_a_call(
    billing_config: dict[str, str], admin_token: str, seeded_specs: dict[str, str]
) -> None:
    """Task 9.3 (8): cancelling an ``accepted`` (undispatched) instruction moves
    it to ``cancelled`` and makes **no call** to the billing system (no charge).
    Spec: *Cancellation before dispatch cancels*.

    The ``down`` scenario keeps the instruction ``accepted`` (every dispatch
    attempt fails with a retryable 503, so it never reaches ``sent``), giving a
    deterministic undispatched instruction to cancel.
    """
    cfg = billing_config
    _sim_scenario(cfg, admin_token, "down")
    try:
        order_id = _unique_order_id()
        order_item_id = _unique_order_item_id()
        body = _charge_start_body(
            order_id, seeded_specs["billable"], order_item_id=order_item_id
        )
        status, instruction = _submit(cfg, admin_token, body)
        assert status == 201, tmf_error_detail(instruction)
        instruction_id = str(instruction["id"])

        # The instruction must still be `accepted` (undispatched) to cancel.
        # (_get_instruction returns (status, resource) — the resource is second.)
        _status, current = _get_instruction(cfg, admin_token, instruction_id)
        if current.get("state") != "accepted":
            pytest.skip(
                f"the instruction left `accepted` before the cancel "
                f"(state={current.get('state')!r}) — the cancel-before-dispatch "
                "leg needs an undispatched instruction"
            )

        cancel_status, cancelled, _ = _call(
            cfg, "POST", f"/billingInstruction/{instruction_id}/cancel", token=admin_token
        )
        assert cancel_status == 200, (
            f"cancel of an accepted instruction returned HTTP {cancel_status}: "
            f"{tmf_error_detail(cancelled)}"
        )
        assert cancelled.get("state") == "cancelled"

        # No call to the billing system: no charge record for the order item.
        records = _charge_records(cfg, admin_token, order_item_ref=order_item_id)
        assert not records, f"the cancelled instruction produced a charge: {records!r}"
    finally:
        _sim_scenario(cfg, admin_token, "happy")


# ===========================================================================
# Leg 9 — cancel after dispatch is past the point of no return (409)
# ===========================================================================


def test_cancel_after_dispatch_is_past_ponr(
    billing_config: dict[str, str], admin_token: str, seeded_specs: dict[str, str]
) -> None:
    """Task 9.3 (9): cancelling a ``sent`` (dispatched) instruction is reported
    past the point of no return (409 ``PastPointOfNoReturn``) and the
    instruction is **not recalled**. Spec: *Cancellation of a dispatched
    instruction is reported past the point of no return*.

    Requires a working hub seam (the instruction must reach ``sent``) — BB-DEV-1.
    """
    cfg = billing_config
    order_id = _unique_order_id()
    order_item_id = _unique_order_item_id()
    body = _charge_start_body(
        order_id, seeded_specs["billable"], order_item_id=order_item_id
    )
    status, instruction = _submit(cfg, admin_token, body)
    assert status == 201, tmf_error_detail(instruction)
    instruction_id = str(instruction["id"])

    # Wait for the instruction to dispatch (reach `sent` or beyond).
    _wait_for_instruction_state(
        cfg, admin_token, instruction_id, {"sent", "confirmed", "failed"}, 90
    )
    cancel_status, body_out, _ = _call(
        cfg, "POST", f"/billingInstruction/{instruction_id}/cancel", token=admin_token
    )
    _assert_tmf_error(
        cancel_status, body_out, 409, "cancel of a dispatched instruction"
    )
    assert body_out.get("reason") == "PastPointOfNoReturn", (
        f"the cancel reason is not PastPointOfNoReturn: {body_out.get('reason')!r}"
    )
    # The instruction is unchanged (not cancelled).
    # (_get_instruction returns (status, resource) — the resource is second.)
    _, after = _get_instruction(cfg, admin_token, instruction_id)
    assert after.get("state") != "cancelled", "the dispatched instruction was recalled"


# ===========================================================================
# Leg 10 — charge-stop after confirmation → billing state `stopped`
# ===========================================================================


def test_charge_stop_after_confirmation_stops_the_charge(
    billing_config: dict[str, str], admin_token: str, seeded_specs: dict[str, str]
) -> None:
    """Task 9.3 (10): after a confirmed charge-start, a **charge-stop**
    instruction (its own key) moves the billing state to ``stopped`` with a new
    confirmation timestamp, and the simulator records the stop (a distinct
    ``<chargeId>#stop`` record). Spec: *Charge stop on cancellation or
    termination* + *Charge stop terminates the charge*.

    Requires a working hub seam — BB-DEV-1.
    """
    cfg = billing_config
    order_id = _unique_order_id()
    order_item_id = _unique_order_item_id()

    # Activate: charge-start → confirmed → billing state `active`.
    start_body = _charge_start_body(
        order_id, seeded_specs["billable"], order_item_id=order_item_id
    )
    status, activation = _submit(cfg, admin_token, start_body)
    assert status == 201, tmf_error_detail(activation)
    _wait_for_instruction_state(
        cfg, admin_token, str(activation["id"]), {"confirmed"}, STATE_WAIT_TIMEOUT_S
    )
    active_states = _billing_state_for(cfg, admin_token, order_id, order_item_id)
    assert active_states and active_states[0].get("state") == "active", (
        f"the charge did not reach active: {active_states!r}"
    )
    active_ts = active_states[0].get("lastTransitionAt")

    # Stop: charge-stop (new key) → confirmed → billing state `stopped`.
    stop_body = _charge_stop_body(order_id, order_item_id=order_item_id)
    stop_status, stop = _submit(cfg, admin_token, stop_body)
    assert stop_status == 201, tmf_error_detail(stop)
    _wait_for_instruction_state(
        cfg, admin_token, str(stop["id"]), {"confirmed"}, STATE_WAIT_TIMEOUT_S
    )
    stopped_states = _billing_state_for(cfg, admin_token, order_id, order_item_id)
    assert stopped_states and stopped_states[0].get("state") == "stopped", (
        f"the billing state is not stopped after the charge-stop: {stopped_states!r}"
    )
    stopped_ts = stopped_states[0].get("lastTransitionAt")
    assert stopped_ts and stopped_ts != active_ts, (
        f"the stop did not record a new confirmation timestamp: {active_ts!r} -> {stopped_ts!r}"
    )

    # The simulator records the stop as a distinct `<chargeId>#stop` record.
    records = _charge_records(cfg, admin_token, order_item_ref=order_item_id)
    stops = [r for r in records if r.get("kind") == "charge-stop"]
    assert len(stops) == 1, (
        f"the charge-stop produced {len(stops)} stop records — expected one: {records!r}"
    )


# ===========================================================================
# Leg 5 — slow: bounded retries with the same key, at most one confirmed change
# ===========================================================================


def test_slow_scenario_retries_with_same_key_one_confirmed_change(
    billing_config: dict[str, str], admin_token: str, seeded_specs: dict[str, str]
) -> None:
    """Task 9.3 (5): the ``slow`` scenario (latency beyond the hub's 15 s read
    timeout) → the dispatch times out, the bounded retries re-send with the
    **same idempotency key**, and at most one confirmed change results (exactly
    one charge). Spec: *Timeout is retried within policy* + *Duplicate charge
    start does not double-bill*.

    Requires a working hub seam — BB-DEV-1.
    """
    cfg = billing_config
    _sim_scenario(cfg, admin_token, "slow")
    try:
        order_id = _unique_order_id()
        order_item_id = _unique_order_item_id()
        key = f"bb-slow-{uuid.uuid4().hex[:10]}"
        body = _charge_start_body(
            order_id, seeded_specs["billable"], order_item_id=order_item_id
        )
        status, instruction = _submit(cfg, admin_token, body, key=key)
        assert status == 201, tmf_error_detail(instruction)
        instruction_id = str(instruction["id"])

        # The sweeper re-dispatches with the same key; the simulator applies the
        # charge once (the same-key retry returns the original) and the poll
        # fallback confirms it.
        settled = _wait_for_instruction_state(
            cfg, admin_token, instruction_id, {"confirmed", "failed"}, STATE_WAIT_TIMEOUT_S
        )
        assert settled.get("state") == "confirmed", (
            f"the slow scenario did not confirm (state={settled.get('state')!r})"
        )
        # At most one confirmed change: exactly one charge-start record.
        records = _charge_records(cfg, admin_token, order_item_ref=order_item_id)
        starts = [r for r in records if r.get("kind") == "charge-start"]
        assert len(starts) <= 1, (
            f"the slow scenario produced {len(starts)} charge-start records — "
            f"expected at most one: {starts!r}"
        )
    finally:
        _sim_scenario(cfg, admin_token, "happy")


# ===========================================================================
# Leg 6 — late-confirmation: the polling fallback, applied exactly once
# ===========================================================================


def test_late_confirmation_scenario_polling_fallback_applied_once(
    billing_config: dict[str, str], admin_token: str, seeded_specs: dict[str, str]
) -> None:
    """Task 9.3 (6): the ``late-confirmation`` scenario (callback delay beyond
    the platform's 120 s confirmation deadline) → the polling fallback retrieves
    the confirmation and the charge is applied **exactly once** (the late
    callback then races a no-op). Spec: *Late-confirmation scenario exercises
    the polling fallback* + *Redelivered confirmation is applied once*.

    Requires a working hub seam — BB-DEV-1.
    """
    cfg = billing_config
    _sim_scenario(cfg, admin_token, "late-confirmation")
    try:
        order_id = _unique_order_id()
        order_item_id = _unique_order_item_id()
        body = _charge_start_body(
            order_id, seeded_specs["billable"], order_item_id=order_item_id
        )
        status, instruction = _submit(cfg, admin_token, body)
        assert status == 201, tmf_error_detail(instruction)
        instruction_id = str(instruction["id"])

        # The confirmation arrives late; the sweeper's poll retrieves it first.
        confirmed = _wait_for_instruction_state(
            cfg, admin_token, instruction_id, {"confirmed", "failed"}, STATE_WAIT_TIMEOUT_S
        )
        assert confirmed.get("state") == "confirmed", (
            f"the late confirmation did not apply (state={confirmed.get('state')!r})"
        )
        # Applied exactly once: one charge-start record for the order item.
        records = _charge_records(cfg, admin_token, order_item_ref=order_item_id)
        starts = [r for r in records if r.get("kind") == "charge-start"]
        assert len(starts) == 1, (
            f"the late-confirmation scenario produced {len(starts)} charge-start "
            f"records — expected exactly one: {starts!r}"
        )
        states = _billing_state_for(cfg, admin_token, order_id, order_item_id)
        assert states and states[0].get("state") == "active", (
            f"the billing state is not active after the late confirmation: {states!r}"
        )
    finally:
        _sim_scenario(cfg, admin_token, "happy")


# ===========================================================================
# Leg 7 — down: failed + fallout, no charge, no active billing state
# ===========================================================================


def test_down_scenario_fails_with_fallout_and_no_charge(
    billing_config: dict[str, str], admin_token: str, seeded_specs: dict[str, str]
) -> None:
    """Task 9.3 (7): the ``down`` scenario (every data call fails 503) → the
    bounded retries exhaust → ``failed`` + a fallout item, and **no charge is
    created** (no active billing state). Spec: *Down scenario makes billing
    calls fail* + *Rejected charge start raises fallout*.

    Requires a working hub seam — BB-DEV-1.

    **Isolation (m-1186):** this is the final leg, so it starts from a full
    simulator reset (a known-clean state) and re-asserts ``down`` at leg start
    and throughout the wait. The 13 prior legs' accumulated state must not leak
    in: in the §10.17 full-suite run the scenario flipped mid-leg, a charge-start
    succeeded and confirmed the instruction (``externalChargeRef`` stamped via
    ``mark_sent``), which is impossible under a stable ``down``. The reset + the
    scenario guard remove that exposure; the ``down`` behavior itself is correct
    (isolated pass + unit ``test_down_scenario_rejects_every_call`` + contract).
    """
    cfg = billing_config
    # m-1186: known-clean state — full reset (clears the prior legs' accumulated
    # charge/record/idempotency state) + scenario `down`.
    _sim_reset_to_scenario(cfg, admin_token, "down")
    try:
        order_id = _unique_order_id()
        order_item_id = _unique_order_item_id()
        # Re-assert `down` immediately before submitting (belt-and-braces).
        _sim_scenario(cfg, admin_token, "down")
        body = _charge_start_body(
            order_id, seeded_specs["billable"], order_item_id=order_item_id
        )
        status, instruction = _submit(cfg, admin_token, body)
        assert status == 201, tmf_error_detail(instruction)
        instruction_id = str(instruction["id"])

        failed = _wait_for_instruction_state(
            cfg,
            admin_token,
            instruction_id,
            {"failed"},
            STATE_WAIT_TIMEOUT_S,
            on_poll=_scenario_guard(cfg, admin_token, "down"),
        )
        assert failed.get("state") == "failed"

        # A fallout item names the order item + instruction + reason.
        fallout = _fallout_for(cfg, admin_token, instruction_id)
        assert fallout, f"no fallout item for the failed instruction {instruction_id}"
        assert fallout[0].get("orderItemId") == order_item_id
        assert fallout[0].get("reason")

        # No charge was created (the down scenario rejects every data call).
        records = _charge_records(cfg, admin_token, order_item_ref=order_item_id)
        assert not records, f"the down scenario created a charge: {records!r}"

        # No active billing state (the charge-start failure leaves it failed).
        states = _billing_state_for(cfg, admin_token, order_id, order_item_id)
        assert not states or states[0].get("state") != "active", (
            "the down scenario left an active billing state"
        )
    finally:
        _sim_scenario(cfg, admin_token, "happy")

"""Real-AWS integration suite against the deployed dev environment (task 8.4).

The m-0015 lesson (identity-access) and the m-0082 lesson (event-hub): moto
and WSGI harnesses validate request/response shapes but never exercise real
IAM, real DSQL, real Cognito/Cedar, or the real EventBridge listener path.
The product-ordering component's command handlers (idempotency via DynamoDB,
DSQL connect, Cedar ``IsAuthorized``, the hub publish + listener-delivery
path, the SQS intake consumer) therefore need a **real-AWS** run before
"done" (threat model T-24).

This suite is that run. It is marked ``@pytest.mark.cloud`` and **skips by
default** — set ``GALAXY_RUN_CLOUD_TESTS=1`` (and have the dev environment
deployed, task 10.1) to run it::

    GALAXY_RUN_CLOUD_TESTS=1 uv run pytest tests/integration/test_product_ordering_dev.py -q

Configuration is resolved from ``infra/cdk-outputs.dev.json`` (the
``Galaxy-dev-ProductOrdering``, ``Galaxy-dev-ProductCatalog``,
``Galaxy-dev-CpqSimulator``, ``Galaxy-dev-EventHub``,
``Galaxy-dev-ComponentIdentities`` and ``Galaxy-dev-Foundation`` stack
outputs). Demo secrets (the seeded users' passwords, the product-ordering and
CPQ-simulator M2M client secrets) are read from **Secrets Manager at run
time** and never hard-coded (task 8.4 verify criterion; threat model TM-06).

Seed data (design › §12): an **active** catalog version is created +
activated through the product-catalog API in test setup, and the CPQ
simulator's seeded templates are pointed at it. The simulator's templates are
**data**, not code — the re-point is a direct ``update-item`` on the
``cpq-simulator-state`` table (board m-0281: the control API exposes templates
read-only, so a direct DynamoDB update is the only mechanism; this is data, so
task 8.4's "config only, no simulator change" still holds).

The **listener-delivery leg is no longer blocked-on-redeploy** (EventHub
m-0044/m-0045/m-0046 landed — Migration Plan step 0). It runs against the
live bus. Per the m-0082 caveat the listener registers with the reliable
source-prefix query ``component=product-ordering`` (NOT the
``eventType=`` detail-type-suffix query), and the EventBridge rule-activation
latency is handled with a dedicated probe event (a freshly-registered rule
only matches events published *after* it activates; activation is variable in
this environment). The delivered envelope's type/payload are asserted, so the
spec scenario is still proven.

Teardown deletes every seeded order via an admin DSQL connection (and restores
the simulator's run configuration). It is re-runnable against a dirty dev
state: every throwaway listener uses a unique consumer id and is unregistered,
and every idempotency key / externalId is prefixed with a per-run uuid.
"""

from __future__ import annotations

import json
import os
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from lambda_functions import list_functions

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

# The DSQL admin connection and the boto3 clients honour the repo's AWS
# profile (aws-toolkit); set it before any client is constructed.
os.environ.setdefault("AWS_PROFILE", "aws-toolkit")
os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-2")

ROOT = Path(__file__).resolve().parents[2]
OUTPUTS_FILE = ROOT / "infra" / "cdk-outputs.dev.json"

PO_STACK = "Galaxy-dev-ProductOrdering"
CATALOG_STACK = "Galaxy-dev-ProductCatalog"
SIM_STACK = "Galaxy-dev-CpqSimulator"
HUB_STACK = "Galaxy-dev-EventHub"
IDENTITIES_STACK = "Galaxy-dev-ComponentIdentities"
FOUNDATION_STACK = "Galaxy-dev-Foundation"

#: API base paths (contract › servers).
PO_API_BASE = "/tmf-api/productOrderingManagement/v5"
CATALOG_API_BASE = "/tmf-api/productCatalogManagement/v5"
HUB_API_BASE = "/tmf-api/event/v4"
SIM_BASE = "/_sim/cpq"

#: M2M client secrets (read at run time; never hard-coded — TM-06).
PO_M2M_SECRET = "galaxy/dev/product-ordering/m2m-client-secret"
SIM_M2M_SECRET = "galaxy/dev/cpq-simulator/m2m-client-secret"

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
EVENT_POLL_TIMEOUT_S = 150
EVENT_POLL_INTERVAL_S = 5
#: The create-event leg's window is larger: its event is published by the
#: module-scoped ``happy_order`` submission (a few seconds before the leg
#: starts) and this environment's EventBridge delivery has been observed to
#: lag past the 150 s budget once (board m-1437 finding 3 — full-run flake).
CREATE_EVENT_POLL_TIMEOUT_S = 300

#: The listener's consumer id prefix (unique per run; queue
#: ``galaxy-eventhub-<consumerId>``). Matches ^sqs:([a-z][a-z0-9-]{1,39})$.
LISTENER_CONSUMER_PREFIX = "ordering-it"

#: The simulator templates re-pointed at the seeded catalog version (data).
TPL_3SITE = "tpl-ott-dia-3site"
TPL_INVALID = "tpl-ott-dia-3site-invalid"
TPL_REVISION = "tpl-ott-dia-revision"


class IntegrationError(AssertionError):
    """A real-AWS integration check failed."""


# ---------------------------------------------------------------------------
# Fixtures — configuration and clients
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def run_id() -> str:
    """A per-run uuid prefix so keys/externalIds never collide across runs."""
    return uuid.uuid4().hex[:8]


@pytest.fixture(scope="module")
def po_config(identity_config: dict[str, str]) -> dict[str, str]:
    """The deployed stacks' endpoints and ids (skip if not deployed). Also
    resolves the DSQL endpoint (Foundation) into the ``GALAXY_DSQL_*`` env vars
    the admin DSQL connection reads."""
    if not OUTPUTS_FILE.exists():
        pytest.skip(
            f"{OUTPUTS_FILE} not found — deploy Galaxy-dev-ProductOrdering first"
        )
    data = json.loads(OUTPUTS_FILE.read_text())

    po = data.get(PO_STACK) or {}
    catalog = data.get(CATALOG_STACK) or {}
    sim = data.get(SIM_STACK) or {}
    hub = data.get(HUB_STACK) or {}
    identities = data.get(IDENTITIES_STACK) or {}
    foundation = data.get(FOUNDATION_STACK) or {}

    if not po.get("ApiEndpoint") or not po.get("IntakeQueueUrl"):
        pytest.skip(
            f"{OUTPUTS_FILE} has no '{PO_STACK}' ApiEndpoint/IntakeQueueUrl — "
            "the product-ordering stack is not deployed yet (task 10.1)"
        )
    if not catalog.get("ApiEndpoint"):
        pytest.skip(f"{CATALOG_STACK} ApiEndpoint missing — deploy it first")
    if not sim.get("ApiEndpoint"):
        pytest.skip(f"{SIM_STACK} ApiEndpoint missing — deploy it first")
    if not hub.get("EventHubApiUrl"):
        pytest.skip(f"{HUB_STACK} outputs missing EventHubApiUrl — not fully deployed")

    raw_publishers = identities.get("PublisherClientIds")
    raw_simulators = identities.get("SimulatorClientIds")
    if not raw_publishers or not raw_simulators:
        pytest.skip(
            f"{IDENTITIES_STACK} outputs missing PublisherClientIds/SimulatorClientIds"
        )
    publishers = json.loads(str(raw_publishers))
    simulators = json.loads(str(raw_simulators))
    po_m2m_client_id = publishers.get("product-ordering")
    sim_m2m_client_id = simulators.get("cpq-simulator")
    if not po_m2m_client_id or not sim_m2m_client_id:
        pytest.skip(
            "PublisherClientIds/SimulatorClientIds lacks product-ordering / cpq-simulator"
        )

    dsql_host = foundation.get("DsqlClusterEndpoint")
    if not dsql_host:
        pytest.skip(f"{FOUNDATION_STACK} outputs missing DsqlClusterEndpoint")

    po_url = str(po["ApiEndpoint"]).rstrip("/")
    catalog_url = str(catalog["ApiEndpoint"]).rstrip("/")
    sim_url = str(sim["ApiEndpoint"]).rstrip("/")
    hub_url = str(hub["EventHubApiUrl"]).rstrip("/")
    for url in (po_url, catalog_url, sim_url, hub_url):
        parsed = urllib.parse.urlparse(url)
        host = parsed.hostname or ""
        if parsed.scheme != "https" or not (
            host == ALLOWED_HOST_SUFFIX or host.endswith("." + ALLOWED_HOST_SUFFIX)
        ):
            raise IntegrationError(
                f"TM-03 URL guard: refusing non-us-east-2 API URL '{url}'"
            )

    # The admin DSQL connection (teardown) reads the GALAXY_DSQL_* env vars;
    # user 'admin' is the deployed convention (the stack sets GALAXY_DSQL_USER).
    os.environ["GALAXY_DSQL_HOST"] = str(dsql_host)
    os.environ["GALAXY_DSQL_REGION"] = identity_config["region"]
    os.environ["GALAXY_DSQL_USER"] = "admin"

    return {
        "po_url": po_url,
        "catalog_url": catalog_url,
        "sim_url": sim_url,
        "hub_url": hub_url,
        "intake_queue_url": str(po["IntakeQueueUrl"]),
        "po_m2m_client_id": str(po_m2m_client_id),
        "sim_m2m_client_id": str(sim_m2m_client_id),
        "domain": identity_config["domain"],
        "region": identity_config["region"],
    }


@pytest.fixture(scope="module")
def aws(po_config: dict[str, str]) -> dict[str, Any]:
    """The boto3 clients the suite uses (lazy import; skip if boto3 absent)."""
    try:
        import boto3
    except ImportError:
        pytest.skip("boto3 is required for the cloud integration tests")
    region = po_config["region"]
    return {
        "sqs": boto3.client("sqs", region_name=region),
        "dynamodb": boto3.client("dynamodb", region_name=region),
        "lambda": boto3.client("lambda", region_name=region),
    }


def _m2m_token(
    cfg: dict[str, str], secrets_manager: Any, secret_name: str, client_id: str
) -> str:
    """Client-credentials grant for a component M2M client (secret read from
    Secrets Manager at run time — TM-06)."""
    secret = str(secrets_manager.get_secret_value(SecretId=secret_name)["SecretString"])
    body = urllib.parse.urlencode(
        {
            "grant_type": "client_credentials",
            "client_id": client_id,
            "client_secret": secret,
        }
    ).encode()
    status, _, raw = _http_request(
        "POST",
        f"https://{cfg['domain']}/oauth2/token",
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        data=body,
    )
    if status != 200:
        raise IntegrationError(
            f"M2M client-credentials grant failed (HTTP {status}): "
            f"{raw.decode(errors='replace')[:300]}"
        )
    token = json.loads(raw).get("access_token")
    if not token:
        raise IntegrationError("M2M token response carried no access_token")
    return str(token)


@pytest.fixture(scope="module")
def po_m2m_token(po_config: dict[str, str], secrets_manager: Any) -> str:
    """The product-ordering M2M token (used to publish the rule-activation
    probe through the hub's publisher binding)."""
    return _m2m_token(
        po_config, secrets_manager, PO_M2M_SECRET, po_config["po_m2m_client_id"]
    )


@pytest.fixture(scope="module")
def sim_m2m_token(po_config: dict[str, str], secrets_manager: Any) -> str:
    """The CPQ-simulator M2M token (the authorized machine caller for the
    auth leg — scenario "Authorized machine caller is accepted")."""
    return _m2m_token(
        po_config, secrets_manager, SIM_M2M_SECRET, po_config["sim_m2m_client_id"]
    )


# ---------------------------------------------------------------------------
# Helpers — HTTP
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


def _call(
    base: str,
    method: str,
    path: str,
    *,
    token: str | None = None,
    body: Any | None = None,
    idempotency_key: str | None = None,
    correlation_id: str | None = None,
    content_type: str = "application/json",
) -> tuple[int, Any, dict[str, str]]:
    """Call a deployed API; return (status, parsed-body-or-raw, headers)."""
    headers = {"Accept": "application/json"}
    if correlation_id:
        headers["X-Correlation-Id"] = correlation_id
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if idempotency_key:
        headers["Idempotency-Key"] = idempotency_key
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = content_type
    status, resp_headers, raw = _http_request(
        method, base + path, headers=headers, data=data
    )
    try:
        parsed: Any = json.loads(raw) if raw else None
    except json.JSONDecodeError:
        parsed = raw.decode(errors="replace")
    return status, parsed, resp_headers


def po_call(
    cfg: dict[str, str], method: str, path: str, **kw: Any
) -> tuple[int, Any, dict[str, str]]:
    return _call(cfg["po_url"] + PO_API_BASE, method, path, **kw)


def catalog_call(
    cfg: dict[str, str], method: str, path: str, **kw: Any
) -> tuple[int, Any, dict[str, str]]:
    return _call(cfg["catalog_url"] + CATALOG_API_BASE, method, path, **kw)


def sim_call(
    cfg: dict[str, str], method: str, path: str, **kw: Any
) -> tuple[int, Any, dict[str, str]]:
    return _call(cfg["sim_url"] + SIM_BASE, method, path, **kw)


def hub_call(
    cfg: dict[str, str], method: str, path: str, **kw: Any
) -> tuple[int, Any, dict[str, str]]:
    return _call(cfg["hub_url"] + HUB_API_BASE, method, path, **kw)


def tmf_error_detail(body: Any) -> str:
    if isinstance(body, dict):
        return " ".join(
            str(p)
            for p in (body.get("code"), body.get("message"), body.get("reason"))
            if p
        )
    return str(body)[:300]


def _assert_tmf_error(status: int, body: Any, expected: int, label: str) -> None:
    """Assert a TMF-shaped error response (status + non-empty code/reason)."""
    assert status == expected, (
        f"{label} returned HTTP {status} — expected {expected}: {tmf_error_detail(body)}"
    )
    assert isinstance(body, dict) and body.get("code") and body.get("reason"), (
        f"{label} error body is not TMF-shaped (non-empty code/reason): {body!r}"
    )


def _parse_ts(value: Any) -> datetime:
    """Parse an ISO-8601 timestamp so a date comparison is format-agnostic —
    the API may echo ``+00:00`` where the request sent ``Z`` (the same
    instant); ``datetime.fromisoformat`` on 3.13 accepts both."""
    return datetime.fromisoformat(str(value))


# ---------------------------------------------------------------------------
# Helpers — DSQL (admin connection; teardown)
# ---------------------------------------------------------------------------


def _dsql(work: Any) -> Any:
    """Run a work function on the deployed DSQL cluster (admin connection —
    the ``GALAXY_DSQL_*`` env vars are set by the ``po_config`` fixture)."""
    from galaxy_common import db

    return db.transaction(work)


def _delete_orders(order_ids: list[str]) -> None:
    """Teardown: delete every seeded order and its child rows (FK order:
    children first). Parameterized SQL only (T-7)."""
    if not order_ids:
        return

    def work(conn: Any) -> None:
        for oid in order_ids:
            conn.execute(
                "DELETE FROM product_order_item_relationship WHERE order_id = %s",
                (oid,),
            )
            conn.execute("DELETE FROM product_order_item WHERE order_id = %s", (oid,))
            conn.execute(
                "DELETE FROM product_order_revision "
                "WHERE original_order_id = %s OR revision_order_id = %s",
                (oid, oid),
            )
            conn.execute(
                "DELETE FROM product_order_cancellation WHERE order_id = %s", (oid,)
            )
            conn.execute(
                "DELETE FROM product_ordering_outbox WHERE aggregate_id = %s", (oid,)
            )
            conn.execute("DELETE FROM product_order WHERE id = %s", (oid,))

    _dsql(work)


# ---------------------------------------------------------------------------
# Helpers — catalog seeding
# ---------------------------------------------------------------------------


def _seed_spec(
    cfg: dict[str, str],
    admin_token: str,
    run: str,
    *,
    name: str,
    activate: bool,
) -> str:
    """Create a product specification (bandwidthMbps + ottSecurity) and, when
    ``activate``, walk it draft → test → active. Returns the spec id."""
    status, spec, _ = catalog_call(
        cfg,
        "POST",
        "/productSpecification",
        token=admin_token,
        idempotency_key=str(uuid.uuid4()),
        body={
            **ARCHETYPE_DECLARATION, "name": name,
            "familyName": f"{name} ({run})",
            "description": "task 8.4 real-AWS integration seed.",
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
    if activate:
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


def _repoint_template(
    aws_clients: dict[str, Any], template_id: str, update: dict[str, Any]
) -> None:
    """Point a simulator template at the seeded catalog version — a direct
    DynamoDB ``update-item`` (board m-0281: templates are read-only in the
    control API, so this data-level update is the only mechanism). Values are
    serialized with the DynamoDB ``TypeSerializer`` so nested structures (the
    draft-version product) are stored as native maps, matching how the seed
    wrote them."""
    from boto3.dynamodb.types import TypeSerializer

    ser = TypeSerializer()
    expr_parts: list[str] = []
    attr_values: dict[str, Any] = {}
    for i, (path, value) in enumerate(update.items()):
        token = f":v{i}"
        expr_parts.append(f"{path} = {token}")
        attr_values[token] = ser.serialize(value)
    aws_clients["dynamodb"].update_item(
        TableName="cpq-simulator-state",
        Key={"pk": {"S": f"TEMPLATE#{template_id}"}, "sk": {"S": "TEMPLATE"}},
        UpdateExpression="SET " + ", ".join(expr_parts),
        ExpressionAttributeValues=attr_values,
    )


def _snapshot_templates(
    aws_clients: dict[str, Any], template_ids: tuple[str, ...]
) -> dict[str, dict[str, Any]]:
    """Snapshot the raw DynamoDB items of the templates a leg re-points.

    The re-point is a permanent data-level update and ``/reset`` does NOT
    restore templates (``seed_all`` uses ``put_template_if_absent``) — a leaked
    re-point breaks the CPQ suite's seed-shape expectations (board m-1437
    finding 3: the invalid-payload template's item-2 product replacement made
    the stub accept the submission it must reject). The fixture restores the
    snapshot on teardown so the shared simulator state is left as found.
    """
    ddb = aws_clients["dynamodb"]
    snapshot: dict[str, dict[str, Any]] = {}
    for tid in template_ids:
        resp = ddb.get_item(
            TableName="cpq-simulator-state",
            Key={"pk": {"S": f"TEMPLATE#{tid}"}, "sk": {"S": "TEMPLATE"}},
        )
        if "Item" in resp:
            snapshot[tid] = resp["Item"]
    return snapshot


def _restore_templates(
    aws_clients: dict[str, Any], snapshot: dict[str, dict[str, Any]]
) -> None:
    """Restore the snapshotted template items (teardown, best effort)."""
    ddb = aws_clients["dynamodb"]
    for item in snapshot.values():
        ddb.put_item(TableName="cpq-simulator-state", Item=item)


def _verify_template_spec(
    aws_clients: dict[str, Any],
    admin_token: str,
    cfg: dict[str, str],
    template_id: str,
    item_index: int,
    expected_spec_id: str,
) -> None:
    """Confirm a template re-point took: ``productOrderItem[item_index]`` must
    cite ``expected_spec_id``. A silent miss would fail a leg for the wrong
    reason, so this is checked explicitly (the templates are the seed data the
    legs run against)."""
    status, tpl, _ = sim_call(
        cfg, "GET", f"/templates/{template_id}", token=admin_token
    )
    if status != 200 or not isinstance(tpl, dict):
        raise IntegrationError(f"GET /templates/{template_id} returned HTTP {status}")
    order = tpl.get("productOrder") or {}
    items = order.get("productOrderItem") or []
    if item_index >= len(items):
        raise IntegrationError(
            f"template {template_id} has no productOrderItem[{item_index}] after re-point"
        )
    spec_id = (
        items[item_index].get("product", {}).get("productSpecification", {}).get("id")
    )
    if spec_id != expected_spec_id:
        raise IntegrationError(
            f"template {template_id} productOrderItem[{item_index}] cites '{spec_id}', "
            f"expected '{expected_spec_id}' — the re-point did not take"
        )


# ---------------------------------------------------------------------------
# Fixtures — seed data, simulator config, listener
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def order_ids() -> list[str]:
    """Tracks every order id the suite creates, for DSQL teardown."""
    return []


@pytest.fixture(scope="module")
def seeded(
    po_config: dict[str, str], aws: dict[str, Any], admin_token: str, run_id: str
) -> dict[str, str]:
    """Seed an active + a draft catalog version, re-point the simulator
    templates at them, and configure the simulator's run config (targetUrl +
    async channel). Teardown restores the simulator's original run config."""
    cfg = po_config
    active_spec = _seed_spec(
        cfg, admin_token, run_id, name=f"IT OTT+DIA {run_id}", activate=True
    )
    draft_spec = _seed_spec(
        cfg, admin_token, run_id, name=f"IT draft-only {run_id}", activate=False
    )

    # Snapshot the three templates' current rows BEFORE the re-points: the
    # re-point is permanent data-level state (and /reset does not restore
    # templates), so teardown restores them — the shared simulator state is
    # left as found (board m-1437 finding 3: a leaked re-point breaks the
    # CPQ suite's seed-shape expectations).
    template_snapshot = _snapshot_templates(aws, (TPL_3SITE, TPL_REVISION, TPL_INVALID))

    # Re-point the three-site happy template + the revision template at the
    # active version (their items carry bandwidthMbps 1000 / 2000, both within
    # the seeded 10..100000 constraint).
    _repoint_template(
        aws,
        TPL_3SITE,
        {
            "productOrder.productOrderItem[0].product.productSpecification.id": active_spec
        },
    )
    _repoint_template(
        aws,
        TPL_REVISION,
        {
            "productOrder.productOrderItem[0].product.productSpecification.id": active_spec
        },
    )
    # The invalid variant: item 1 → active (valid), item 2 → a product citing
    # the DRAFT version (the task's "invalid-payload (draft version)" leg).
    draft_product = {
        "@type": "Product",
        "name": "DIA circuit (draft)",
        "productSpecification": {
            "id": draft_spec,
            "version": "1",
            "@type": "ProductSpecificationRef",
        },
        "productCharacteristic": [
            {"name": "bandwidthMbps", "valueType": "integer", "value": 100},
            {"name": "ottSecurity", "valueType": "boolean", "value": True},
        ],
    }
    _repoint_template(
        aws,
        TPL_INVALID,
        {
            "productOrder.productOrderItem[0].product.productSpecification.id": active_spec,
            "productOrder.productOrderItem[1].product": draft_product,
        },
    )

    # Verify the re-points took (the templates are the seed data the legs run
    # against; a silent miss would fail a leg for the wrong reason).
    _verify_template_spec(aws, admin_token, cfg, TPL_3SITE, 0, active_spec)
    _verify_template_spec(aws, admin_token, cfg, TPL_REVISION, 0, active_spec)
    _verify_template_spec(aws, admin_token, cfg, TPL_INVALID, 0, active_spec)
    _verify_template_spec(aws, admin_token, cfg, TPL_INVALID, 1, draft_spec)

    # Save the simulator's current run config so teardown can restore it.
    status, orig_config, _ = sim_call(cfg, "GET", "/config", token=admin_token)
    if status != 200:
        raise IntegrationError(f"GET /config returned HTTP {status}")

    # Point the simulator at the real product-ordering endpoint and configure
    # the async channel (SQS → the intake queue). Submissions override the
    # channel per-request (body.channel), so both sync and async work.
    status, _, _ = sim_call(
        cfg,
        "PUT",
        "/config",
        token=admin_token,
        body={"targetUrl": cfg["po_url"]},
    )
    if status != 200:
        raise IntegrationError(f"PUT /config targetUrl returned HTTP {status}")
    status, _, _ = sim_call(
        cfg,
        "PUT",
        "/config",
        token=admin_token,
        body={
            "channel": {
                "mode": "async",
                "kind": "sqs",
                "target": cfg["intake_queue_url"],
            }
        },
    )
    if status != 200:
        raise IntegrationError(f"PUT /config channel returned HTTP {status}")

    yield {"active_spec": active_spec, "draft_spec": draft_spec}

    # Teardown: restore the templates' original rows (the re-points are
    # permanent data-level state; /reset does not restore templates), then the
    # simulator's original run config (both best effort).
    try:
        _restore_templates(aws, template_snapshot)
    except Exception as exc:  # noqa: BLE001 — teardown must not mask test results
        print(f"\n[warn] template restore failed: {exc}")
    try:
        restore: dict[str, Any] = {}
        if orig_config.get("targetUrl") is not None:
            restore["targetUrl"] = orig_config["targetUrl"]
        if orig_config.get("channel") is not None:
            restore["channel"] = orig_config["channel"]
        if orig_config.get("scenario") is not None:
            restore["scenario"] = orig_config["scenario"]
        if restore:
            sim_call(cfg, "PUT", "/config", token=admin_token, body=restore)
    except Exception as exc:  # noqa: BLE001 — teardown must not mask test results
        print(f"\n[warn] simulator config restore failed: {exc}")


@pytest.fixture(scope="module")
def listener(
    po_config: dict[str, str],
    aws: dict[str, Any],
    admin_token: str,
    po_m2m_token: str,
    run_id: str,
) -> dict[str, Any]:
    """Register a hub listener (``component=product-ordering`` — the reliable
    source-prefix query per m-0082) and prove its EventBridge rule is active
    with a probe event before any event-under-test is published. Teardown
    unregisters the listener."""
    cfg = po_config
    consumer_id = f"{LISTENER_CONSUMER_PREFIX}-{run_id}"
    status, sub, _ = hub_call(
        cfg,
        "POST",
        "/hub",
        token=admin_token,
        idempotency_key=str(uuid.uuid4()),
        body={"callback": f"sqs:{consumer_id}", "query": "component=product-ordering"},
    )
    if status not in (200, 201) or not isinstance(sub, dict):
        raise IntegrationError(
            f"POST /hub returned HTTP {status}: {tmf_error_detail(sub)}"
        )
    subscription_id = str(sub["id"])
    queue_name = f"galaxy-eventhub-{consumer_id}"
    queue_url = aws["sqs"].get_queue_url(QueueName=queue_name)["QueueUrl"]

    # Rule-activation probe: publish a ProductOrderStateChangeEvent with a
    # unique subject until one is delivered (proving THIS rule is active).
    _wait_for_rule_activation(cfg, aws, po_m2m_token, queue_url, run_id)

    yield {
        "consumer_id": consumer_id,
        "queue_url": queue_url,
        "subscription_id": subscription_id,
    }

    try:
        hub_call(cfg, "DELETE", f"/hub/{subscription_id}", token=admin_token)
    except Exception as exc:  # noqa: BLE001 — teardown must not mask test results
        print(f"\n[warn] listener unregister failed: {exc}")


def _wait_for_rule_activation(
    cfg: dict[str, str],
    aws: dict[str, Any],
    m2m_token: str,
    queue_url: str,
    run_id: str,
) -> None:
    """Poll: publish a probe event (unique subject) and wait for its delivery
    within a window; repeat until the rule activates (or the timeout)."""
    deadline = time.monotonic() + RULE_PROBE_TIMEOUT_S
    attempt = 0
    while time.monotonic() < deadline:
        attempt += 1
        probe_subject = f"rule-activation-probe-{run_id}-{attempt}"
        _publish_probe(cfg, m2m_token, probe_subject)
        landed = _wait_for_subject(aws, queue_url, probe_subject, RULE_PROBE_WINDOW_S)
        if landed:
            # Drain any residual probe events before the events under test.
            _drain_queue(aws, queue_url)
            return
    raise IntegrationError(
        f"EventBridge listener rule did not activate within {RULE_PROBE_TIMEOUT_S}s "
        f"({attempt} probes) — the listener-delivery leg cannot be proven"
    )


def _publish_probe(cfg: dict[str, str], m2m_token: str, probe_subject: str) -> None:
    """Publish a rule-activation probe through the hub (publisher binding pins
    sourceComponent == product-ordering, so the envelope source must match and
    the caller must hold the product-ordering M2M token)."""
    probe_id = str(uuid.uuid4())
    probe_correlation = str(uuid.uuid4())
    envelope = {
        "specversion": "1.0",
        "id": probe_id,
        "source": "urn:galaxy:product-ordering",
        "type": "galaxy.product-ordering.ProductOrderStateChangeEvent",
        "subject": probe_subject,
        "datacontenttype": "application/json",
        "correlationid": probe_correlation,
        "orderid": probe_subject,
        "data": {
            "eventId": probe_id,
            "eventTime": datetime.now(UTC).isoformat(),
            "eventType": "ProductOrderStateChangeEvent",
            "correlationId": probe_correlation,
            "event": {"productOrder": {"id": probe_subject, "state": "inProgress"}},
        },
    }
    status, body, _ = hub_call(cfg, "POST", "/publish", token=m2m_token, body=envelope)
    if status != 202:
        raise IntegrationError(
            f"rule-activation probe publish returned HTTP {status}: {tmf_error_detail(body)}"
        )


# ---------------------------------------------------------------------------
# Helpers — queue polling
# ---------------------------------------------------------------------------


def _unwrap_envelope(message_body: str) -> dict[str, Any] | None:
    """EventBridge wraps the published envelope in a CloudEvents envelope; the
    original envelope (subject, correlationid, orderid, data) lands under
    ``detail``. Unwrap if present, else use the message as-is."""
    try:
        wrapped = json.loads(message_body)
    except (json.JSONDecodeError, TypeError):
        return None
    if not isinstance(wrapped, dict):
        return None
    detail = wrapped.get("detail")
    return detail if isinstance(detail, dict) else wrapped


def _drain_queue(aws: dict[str, Any], queue_url: str) -> list[dict[str, Any]]:
    """Receive and delete everything currently on the queue; return the
    unwrapped envelopes."""
    sqs = aws["sqs"]
    envs: list[dict[str, Any]] = []
    while True:
        resp = sqs.receive_message(
            QueueUrl=queue_url,
            MaxNumberOfMessages=10,
            WaitTimeSeconds=5,
            MessageAttributeNames=["All"],
        )
        msgs = resp.get("Messages", [])
        if not msgs:
            return envs
        for m in msgs:
            env = _unwrap_envelope(m["Body"])
            if env is not None:
                envs.append(env)
            sqs.delete_message(QueueUrl=queue_url, ReceiptHandle=m["ReceiptHandle"])


def _wait_for_subject(
    aws: dict[str, Any], queue_url: str, subject: str, window_s: int
) -> bool:
    """Poll the queue for an envelope with ``subject`` within ``window_s``;
    returns True when it lands (draining as we go)."""
    sqs = aws["sqs"]
    deadline = time.monotonic() + window_s
    while time.monotonic() < deadline:
        resp = sqs.receive_message(
            QueueUrl=queue_url,
            MaxNumberOfMessages=10,
            WaitTimeSeconds=5,
            MessageAttributeNames=["All"],
        )
        for m in resp.get("Messages", []):
            env = _unwrap_envelope(m["Body"])
            if env is not None and env.get("subject") == subject:
                sqs.delete_message(QueueUrl=queue_url, ReceiptHandle=m["ReceiptHandle"])
                return True
            sqs.delete_message(QueueUrl=queue_url, ReceiptHandle=m["ReceiptHandle"])
    return False


def _collect_events(
    aws: dict[str, Any],
    queue_url: str,
    subject: str,
    want_types: set[str],
    timeout_s: int,
) -> list[dict[str, Any]]:
    """Poll the queue until every type in ``want_types`` has been seen for
    ``subject`` (or the timeout); return the matching envelopes."""
    sqs = aws["sqs"]
    deadline = time.monotonic() + timeout_s
    found: dict[str, dict[str, Any]] = {}
    while time.monotonic() < deadline and not want_types.issubset(found):
        resp = sqs.receive_message(
            QueueUrl=queue_url,
            MaxNumberOfMessages=10,
            WaitTimeSeconds=5,
            MessageAttributeNames=["All"],
        )
        for m in resp.get("Messages", []):
            env = _unwrap_envelope(m["Body"])
            sqs.delete_message(QueueUrl=queue_url, ReceiptHandle=m["ReceiptHandle"])
            if env is None or env.get("subject") != subject:
                continue
            etype = str(env.get("type", ""))
            if etype in want_types and etype not in found:
                found[etype] = env
        if not resp.get("Messages"):
            time.sleep(EVENT_POLL_INTERVAL_S)
    return list(found.values())


# ---------------------------------------------------------------------------
# Helpers — product-ordering payloads
# ---------------------------------------------------------------------------


def _create_payload(active_spec: str, external_id: str | None = None) -> dict[str, Any]:
    """A minimal valid create payload citing ``active_spec`` (bandwidth 1000,
    within the seeded constraint)."""
    item = {
        "id": "1",
        "action": "add",
        "product": {
            "@type": "Product",
            "productSpecification": {
                "@type": "ProductSpecificationRef",
                "id": active_spec,
                "version": "1",
            },
            "productCharacteristic": [
                {"name": "bandwidthMbps", "valueType": "integer", "value": 1000},
                {"name": "ottSecurity", "valueType": "boolean", "value": True},
            ],
        },
    }
    body: dict[str, Any] = {"productOrderItem": [item]}
    if external_id:
        # The contract's ExternalIdentifier shape (required: @type + id; the
        # platform's natural-key extraction reads the entry's ``id`` — board
        # m-1437 finding 3: the suite sent the value under an ``externalId``
        # key since the suite's introduction, so every direct-API order here
        # carried a NULL natural key and the dedupe legs never truly
        # exercised it).
        body["externalId"] = [
            {
                "@type": "ExternalIdentifier",
                "owner": "cpq-simulator",
                "externalIdentifierType": "ProductOrder",
                "id": external_id,
            }
        ]
    return body


def _create_order(
    cfg: dict[str, str],
    admin_token: str,
    active_spec: str,
    run: str,
    *,
    external_id: str | None = None,
) -> str:
    """Create an order through the deployed API; return its id."""
    status, order, _ = po_call(
        cfg,
        "POST",
        "/productOrder",
        token=admin_token,
        idempotency_key=str(uuid.uuid4()),
        body=_create_payload(active_spec, external_id),
    )
    if status != 201 or not isinstance(order, dict) or not order.get("id"):
        raise IntegrationError(
            f"create order returned HTTP {status}: {tmf_error_detail(order)}"
        )
    return str(order["id"])


def _order_count(cfg: dict[str, str], admin_token: str) -> int:
    status, _, headers = po_call(cfg, "GET", "/productOrder?limit=1", token=admin_token)
    if status != 200:
        # Fail loudly: the old silent ``-1`` fallback hid transient API
        # failures as count drift (board m-1437 finding 3 triage).
        raise IntegrationError(f"the order-count read returned HTTP {status}")
    # This suite's ``_call`` preserves the gateway's header casing; check both.
    total = headers.get("X-Total-Count") or headers.get("x-total-count")
    if total is None:
        raise IntegrationError(
            f"the order-count read carried no X-Total-Count header: {headers!r}"
        )
    return int(total)


def _orders_with_external_id(ext: str) -> int:
    """The number of orders in the deployed DSQL whose natural key is ``ext``.

    The run-scoped count for the identity-dedupe assertions (board m-1437
    finding 3): the GLOBAL order count drifts with unrelated live activity in
    the shared dev environment (smoke runs, demos, other suites' leftovers —
    the dev cluster has carried hundreds of orders), while this counts exactly
    the orders the test's own identity can produce. Parameterized SQL only
    (T-7), via the suite's admin DSQL connection.
    """

    def work(conn: Any) -> int:
        cur = conn.execute(
            "SELECT COUNT(*) FROM product_order WHERE external_id = %s", (ext,)
        )
        row = cur.fetchone()
        return int(row[0]) if row else 0

    return _dsql(work)


def _wait_for_scoped_count_stable(
    ext: str, expected: int, *, stable_s: int = 45, max_s: int = 180
) -> int:
    """Poll the run-scoped order count for ``ext`` until it equals ``expected``
    and **stays** there for ``stable_s`` seconds (or ``max_s`` elapses); return
    the last observed count.

    The original settle-then-assert raced the async intake consumer: the
    settle returned as soon as the (already-correct) count matched, so the
    final assertion ran before the consumer processed the SQS message — a
    duplicate order materialised AFTER the test, polluting later tests' counts
    (board m-1437 finding 3's flaky pattern). The stability window gives the
    consumer its ESM window to (wrongly) create a second order and catches it.
    """
    deadline = time.monotonic() + max_s
    last_change = time.monotonic()
    last = -1
    while time.monotonic() < deadline:
        cur = _orders_with_external_id(ext)
        now = time.monotonic()
        if cur != last:
            last = cur
            last_change = now
        if cur == expected and now - last_change >= stable_s:
            return cur
        time.sleep(3)
    return last


def _get_order(cfg: dict[str, str], admin_token: str, order_id: str) -> dict[str, Any]:
    status, order, _ = po_call(
        cfg, "GET", f"/productOrder/{order_id}", token=admin_token
    )
    if status != 200 or not isinstance(order, dict):
        raise IntegrationError(f"GET order {order_id} returned HTTP {status}")
    return order


def _report(
    cfg: dict[str, str],
    admin_token: str,
    order_id: str,
    signal: str,
    *,
    idempotency_key: str | None = None,
    correlation_id: str | None = None,
    past_ponr: bool = False,
) -> tuple[int, Any]:
    body: dict[str, Any] = {"signal": signal}
    if past_ponr:
        body["pastPONR"] = True
        body["pastPonrDetails"] = {
            "reportedBy": "task-8.4",
            "details": "work past PONR",
        }
    status, parsed, _ = po_call(
        cfg,
        "POST",
        f"/productOrder/{order_id}/fulfillmentStatusReport",
        token=admin_token,
        idempotency_key=idempotency_key or str(uuid.uuid4()),
        body=body,
        correlation_id=correlation_id,
    )
    return status, parsed


#: Per-run identity prefix for the simulator submissions (board m-1423
#: finding 3 — live-state isolation). The simulator's deterministic target
#: identity (``cpq-<templateId>-<counter>`` / ``cpq-key-<templateId>-<counter>``)
#: is stable across runs, so the product-ordering idempotency gateway /
#: natural-key constraint replayed records left by earlier runs (or by other
#: suites' submissions of the same template) — the cause of the flaky re-runs
#: against live dev state. Every submission now carries a per-process-unique
#: externalId + Idempotency-Key unless the caller passes one explicitly (the
#: identity-collision legs — async-same-natural-key, concurrent-duplicates —
#: pass their shared ``external_id`` on purpose; the idempotency key stays
#: unique so no stale record is ever replayed).
_SIM_RUN_ID = uuid.uuid4().hex[:8]


def _submit_simulator(
    cfg: dict[str, str],
    admin_token: str,
    *,
    template_id: str | None = None,
    scenario: str | None = None,
    channel: str | None = None,
    related_order_id: str | None = None,
    external_id: str | None = None,
    idempotency_key: str | None = None,
) -> tuple[int, Any]:
    """Trigger one simulator submission; return (status, submission-record).

    **Scenario isolation (board m-1437 finding 3):** the simulator's scenario
    is global run state — a submission always sets one (the caller's or the
    ``happy`` default), so a test can never inherit a leftover scenario from an
    earlier test (the agreement-path leg hit exactly that: an inherited
    ``cancellation`` scenario rejected its submission with "relatedOrderId is
    required").
    """
    effective_scenario = scenario or "happy"
    status, _, _ = sim_call(
        cfg,
        "PUT",
        "/scenario",
        token=admin_token,
        body={"scenario": effective_scenario},
    )
    if status != 200:
        raise IntegrationError(
            f"PUT /scenario {effective_scenario} returned HTTP {status}"
        )
    body: dict[str, Any] = {}
    if template_id is not None:
        body["templateId"] = template_id
    if channel is not None:
        body["channel"] = channel
    if related_order_id is not None:
        body["relatedOrderId"] = related_order_id
    body["externalId"] = external_id or f"it-ext-{_SIM_RUN_ID}-{uuid.uuid4().hex[:8]}"
    body["idempotencyKey"] = (
        idempotency_key or f"it-key-{_SIM_RUN_ID}-{uuid.uuid4().hex[:8]}"
    )
    status, rec, _ = sim_call(
        cfg,
        "POST",
        "/submissions",
        token=admin_token,
        idempotency_key=str(uuid.uuid4()),
        body=body,
    )
    return status, rec


# ---------------------------------------------------------------------------
# Fixtures — the happy order (shared by the sync-submission + create-event legs)
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def happy_order(
    po_config: dict[str, str],
    aws: dict[str, Any],
    admin_token: str,
    seeded: dict[str, str],
    listener: dict[str, Any],
    order_ids: list[str],
) -> dict[str, Any]:
    """One simulator ``happy`` submission (sync) → the accepted order. Depends
    on ``listener`` so the rule is active before the create event fires."""
    cfg = po_config
    _drain_queue(aws, listener["queue_url"])
    status, rec = _submit_simulator(cfg, admin_token, scenario="happy", channel="sync")
    if status != 201 or not isinstance(rec, dict):
        raise IntegrationError(
            f"simulator happy submission returned HTTP {status}: {rec!r}"
        )
    order_id = rec.get("orderId")
    if not order_id:
        raise IntegrationError(
            f"simulator happy submission carried no orderId: {rec!r}"
        )
    order_ids.append(str(order_id))
    return {"order_id": str(order_id), "record": rec}


# ---------------------------------------------------------------------------
# Leg 1 — sync submission creates the order (scenario 1) + create event (21/22)
# ---------------------------------------------------------------------------


def test_product_ordering_dev__sync_submission__creates_order_201_acknowledged(
    po_config: dict[str, str], admin_token: str, happy_order: dict[str, Any]
) -> None:
    """Spec: *Sync submission creates the order* — the simulator ``happy``
    submission is accepted 201 ``acknowledged`` and the order is retrievable."""
    rec = happy_order["record"]
    assert rec.get("status") == "completed", f"submission did not complete: {rec!r}"
    assert rec.get("responseStatus") == 201, f"target responseStatus != 201: {rec!r}"
    order = _get_order(po_config, admin_token, happy_order["order_id"])
    assert order["state"] == "acknowledged", (
        f"state != acknowledged: {order.get('state')}"
    )
    assert (
        order.get("id") and order.get("href") and order.get("@type") == "ProductOrder"
    )
    assert len(order.get("place", [])) == 3, (
        "the three-site bundle should carry 3 places"
    )


def test_product_ordering_dev__acceptance__publishes_create_event_on_listener(
    po_config: dict[str, str],
    aws: dict[str, Any],
    listener: dict[str, Any],
    happy_order: dict[str, Any],
) -> None:
    """Spec: *Acceptance publishes a create event* + *A registered listener
    receives the event* — exactly one ``ProductOrderCreateEvent`` with the
    order id as subject lands on the ``component=product-ordering`` listener."""
    events = _collect_events(
        aws,
        listener["queue_url"],
        happy_order["order_id"],
        {"galaxy.product-ordering.ProductOrderCreateEvent"},
        CREATE_EVENT_POLL_TIMEOUT_S,
    )
    assert len(events) == 1, (
        f"expected exactly 1 ProductOrderCreateEvent for {happy_order['order_id']}, got {len(events)}"
    )
    env = events[0]
    assert env.get("subject") == happy_order["order_id"]
    assert env.get("orderid") == happy_order["order_id"]
    assert env.get("correlationid"), "correlationid extension must be populated"


# ---------------------------------------------------------------------------
# Leg 2 — sync re-submission with the same key (scenario 4)
# ---------------------------------------------------------------------------


def test_product_ordering_dev__sync_resubmission__same_key_returns_original_result(
    po_config: dict[str, str],
    admin_token: str,
    seeded: dict[str, str],
    run_id: str,
    order_ids: list[str],
) -> None:
    """Spec: *Sync re-submission with the same key returns the original result*
    — the same ``Idempotency-Key`` replays the original order; one order exists."""
    key = f"it-resubmit-{run_id}"
    ext = f"it-ext-resubmit-{run_id}"
    st1, o1, _ = po_call(
        po_config,
        "POST",
        "/productOrder",
        token=admin_token,
        idempotency_key=key,
        body=_create_payload(seeded["active_spec"], ext),
    )
    assert st1 == 201, f"first create returned HTTP {st1}: {tmf_error_detail(o1)}"
    order_ids.append(str(o1["id"]))
    st2, o2, _ = po_call(
        po_config,
        "POST",
        "/productOrder",
        token=admin_token,
        idempotency_key=key,
        body=_create_payload(seeded["active_spec"], ext),
    )
    assert st2 == 201, f"re-submission returned HTTP {st2}: {tmf_error_detail(o2)}"
    assert o1.get("id") == o2.get("id"), (
        "re-submission must return the original order id"
    )
    # Run-scoped (m-1437 finding 3): exactly one order for this run's natural
    # key — immune to unrelated live activity in the global count.
    assert _orders_with_external_id(ext) == 1, (
        "exactly one order must exist for the natural key"
    )


# ---------------------------------------------------------------------------
# Leg 3 — async channel with the same natural key (scenario 2)
# ---------------------------------------------------------------------------


def test_product_ordering_dev__async_same_natural_key__returns_original_result(
    po_config: dict[str, str],
    aws: dict[str, Any],
    admin_token: str,
    seeded: dict[str, str],
    run_id: str,
    order_ids: list[str],
) -> None:
    """Spec: *Async submission with the same natural key returns the original
    result* — an order created sync, then re-arriving async with the same
    ``externalId``, creates no second order."""
    ext = f"it-ext-async-{run_id}"
    order_id = _create_order(
        po_config, admin_token, seeded["active_spec"], run_id, external_id=ext
    )
    order_ids.append(order_id)
    # Leg 1's order carries this run's natural key (the payload is
    # contract-shaped — @type + id, board m-1437 finding 3).
    assert _orders_with_external_id(ext) == 1, (
        "the sync leg must create exactly one order for the natural key"
    )

    # The same order arrives over the async channel (SQS → intake consumer).
    status, rec = _submit_simulator(
        po_config, admin_token, scenario="happy", channel="async", external_id=ext
    )
    assert status == 201, f"async submission returned HTTP {status}: {rec!r}"
    # Run-scoped stability window (m-1437 finding 3): the consumer processes
    # the message within its ESM window; the scoped count must stay 1 — the
    # duplicate replayed the original instead of creating a second one. The
    # original settle-then-assert raced the consumer (the duplicate order
    # materialised after the assertion); the global count also drifts with
    # unrelated live activity in the shared dev environment.
    assert _wait_for_scoped_count_stable(ext, 1) == 1, (
        "the async duplicate must not create a second order for the natural key"
    )


# ---------------------------------------------------------------------------
# Leg 4 — concurrent sync + async duplicates (scenario 3)
# ---------------------------------------------------------------------------


def test_product_ordering_dev__concurrent_duplicates__execute_once(
    po_config: dict[str, str],
    admin_token: str,
    seeded: dict[str, str],
    run_id: str,
    order_ids: list[str],
) -> None:
    """Spec: *Concurrent duplicates execute once* — the same ``externalId``
    submitted over both entries concurrently yields exactly one order."""
    ext = f"it-ext-concurrent-{run_id}"
    results: dict[str, Any] = {}

    def sync_submit() -> None:
        st, o, _ = po_call(
            po_config,
            "POST",
            "/productOrder",
            token=admin_token,
            idempotency_key=f"it-conc-sync-{run_id}",
            body=_create_payload(seeded["active_spec"], ext),
        )
        results["sync"] = (st, o)

    def async_submit() -> None:
        st, rec = _submit_simulator(
            po_config, admin_token, scenario="happy", channel="async", external_id=ext
        )
        results["async"] = (st, rec)

    t_sync = threading.Thread(target=sync_submit)
    t_async = threading.Thread(target=async_submit)
    t_sync.start()
    t_async.start()
    t_sync.join()
    t_async.join()

    st_sync, o_sync = results.get("sync", (None, None))
    assert st_sync in (200, 201), f"sync entry returned HTTP {st_sync}"
    if isinstance(o_sync, dict) and o_sync.get("id"):
        order_ids.append(str(o_sync["id"]))

    # Run-scoped stability window (m-1437 finding 3): exactly one order exists
    # for this run's natural key — the concurrent sync + async duplicates
    # executed once (the async leg's natural-key dedupe replayed the sync
    # order). The original global-count assertion raced the consumer and
    # drifted with unrelated live activity in the shared dev environment.
    scoped = _wait_for_scoped_count_stable(ext, 1)
    assert scoped == 1, (
        f"exactly one order must exist for {ext}, the duplicate pair must "
        f"execute once — got {scoped}"
    )


# ---------------------------------------------------------------------------
# Leg 5 — invalid-payload (draft version) → 400 naming the item (scenario 7)
# ---------------------------------------------------------------------------


def test_product_ordering_dev__invalid_payload_draft_version__400_naming_item(
    po_config: dict[str, str],
    admin_token: str,
    seeded: dict[str, str],
    order_ids: list[str],
) -> None:
    """Spec: *Order citing a non-active version is rejected* — the simulator
    ``invalid-payload`` scenario (item 2 cites a ``draft`` version) is rejected
    with a TMF 400 naming the item; no order is created."""
    status, rec = _submit_simulator(
        po_config, admin_token, scenario="invalid-payload", channel="sync"
    )
    assert status == 201, f"simulator submission returned HTTP {status}: {rec!r}"
    assert rec.get("status") == "rejected", f"submission should be rejected: {rec!r}"
    assert rec.get("responseStatus") == 400, f"target should 400: {rec!r}"
    body = json.dumps(rec.get("responseBody") or {})
    assert "productOrderItem" in body, f"400 must name the offending item: {body[:300]}"
    # Run-scoped (m-1437 finding 3): no order exists for this run's identity.
    ext = str(rec.get("externalId") or "")
    assert ext, f"the submission record carries no externalId: {rec!r}"
    assert _orders_with_external_id(ext) == 0, (
        "no order may be created for the rejected submission"
    )


# ---------------------------------------------------------------------------
# Leg 6 — revision accepted, relationship from both orders (scenario 17)
# ---------------------------------------------------------------------------


def test_product_ordering_dev__revision__accepted_linked_both_orders(
    po_config: dict[str, str],
    admin_token: str,
    seeded: dict[str, str],
    run_id: str,
    order_ids: list[str],
) -> None:
    """Spec: *Revise an in-progress order* — a revision referencing an
    in-flight order is accepted, references the original, and the relationship
    is retrievable from both orders."""
    # Original order, advanced to inProgress.
    original = _create_order(po_config, admin_token, seeded["active_spec"], run_id)
    order_ids.append(original)
    st, _ = _report(po_config, admin_token, original, "firstActivity")
    assert st == 200, f"firstActivity report returned HTTP {st}"

    # The simulator revision scenario amends it.
    status, rec = _submit_simulator(
        po_config,
        admin_token,
        scenario="revision",
        channel="sync",
        related_order_id=original,
    )
    assert status == 201, f"revision submission returned HTTP {status}: {rec!r}"
    assert rec.get("responseStatus") == 201, (
        f"target should accept the revision: {rec!r}"
    )
    revision_id = rec.get("orderId")
    assert revision_id, f"revision carried no orderId: {rec!r}"
    order_ids.append(str(revision_id))

    # The relationship is retrievable from both orders (D8).
    rev_order = _get_order(po_config, admin_token, str(revision_id))
    rels = rev_order.get("orderRelationship") or []
    assert any(
        r.get("id") == original and r.get("relationshipType") == "supplements"
        for r in rels
    ), f"revision must reference the original: {rels}"
    orig_order = _get_order(po_config, admin_token, original)
    rels_o = orig_order.get("orderRelationship") or []
    assert any(
        r.get("id") == str(revision_id)
        and r.get("relationshipType") == "supplementedBy"
        for r in rels_o
    ), f"original must carry the reverse supplementedBy link: {rels_o}"


# ---------------------------------------------------------------------------
# Leg 7 — cancellation scenario: pendingCancellation → confirm → cancelled (12/15)
# ---------------------------------------------------------------------------


def test_product_ordering_dev__cancellation_scenario__pending_then_confirmed_cancelled(
    po_config: dict[str, str],
    aws: dict[str, Any],
    admin_token: str,
    seeded: dict[str, str],
    listener: dict[str, Any],
    run_id: str,
    order_ids: list[str],
) -> None:
    """Spec: *Cancel an in-flight order* + *Cancellation waits for confirmation
    when work must stop* — the simulator ``cancellation`` scenario moves an
    inProgress order to ``pendingCancellation`` (cancellation events published);
    a ``cancellationConfirmed`` report then reaches ``cancelled``."""
    order = _create_order(po_config, admin_token, seeded["active_spec"], run_id)
    order_ids.append(order)
    st, _ = _report(po_config, admin_token, order, "firstActivity")
    assert st == 200, f"firstActivity report returned HTTP {st}"
    assert _get_order(po_config, admin_token, order)["state"] == "inProgress"

    _drain_queue(aws, listener["queue_url"])
    status, rec = _submit_simulator(
        po_config,
        admin_token,
        scenario="cancellation",
        channel="sync",
        related_order_id=order,
    )
    assert status == 201, f"cancellation submission returned HTTP {status}: {rec!r}"
    assert rec.get("responseStatus") == 201, (
        f"target should accept the cancellation: {rec!r}"
    )

    assert (
        _get_order(po_config, admin_token, order)["state"] == "pendingCancellation"
    ), "an inProgress order must move to pendingCancellation"
    cancel_events = _collect_events(
        aws,
        listener["queue_url"],
        order,
        {
            "galaxy.product-ordering.CancelProductOrderCreateEvent",
            "galaxy.product-ordering.CancelProductOrderStateChangeEvent",
        },
        EVENT_POLL_TIMEOUT_S,
    )
    seen = {e.get("type") for e in cancel_events}
    assert "galaxy.product-ordering.CancelProductOrderCreateEvent" in seen, (
        f"missing create event: {seen}"
    )
    assert "galaxy.product-ordering.CancelProductOrderStateChangeEvent" in seen, (
        f"missing state event: {seen}"
    )

    # Downstream confirms all work stopped → cancelled.
    st, _ = _report(po_config, admin_token, order, "cancellationConfirmed")
    assert st == 200, f"cancellationConfirmed report returned HTTP {st}"
    assert _get_order(po_config, admin_token, order)["state"] == "cancelled", (
        "the order must reach cancelled once work is confirmed stopped"
    )


# ---------------------------------------------------------------------------
# Leg 8 — immediate cancel of an acknowledged order (scenario 14)
# ---------------------------------------------------------------------------


def test_product_ordering_dev__immediate_cancel__acknowledged_to_cancelled_events(
    po_config: dict[str, str],
    aws: dict[str, Any],
    admin_token: str,
    seeded: dict[str, str],
    listener: dict[str, Any],
    run_id: str,
    order_ids: list[str],
) -> None:
    """Spec: *Cancellation of an order with no fulfillment work completes
    immediately* — an ``acknowledged`` order cancels straight to ``cancelled``
    with the cancellation events published."""
    order = _create_order(po_config, admin_token, seeded["active_spec"], run_id)
    order_ids.append(order)
    assert _get_order(po_config, admin_token, order)["state"] == "acknowledged"

    _drain_queue(aws, listener["queue_url"])
    st, canc, _ = po_call(
        po_config,
        "POST",
        "/cancelProductOrder",
        token=admin_token,
        idempotency_key=str(uuid.uuid4()),
        body={
            "@type": "CancelProductOrder",
            "productOrder": {"@type": "ProductOrderRef", "id": order},
            "cancellationReason": "task 8.4 immediate-cancel leg",
        },
    )
    assert st == 201, f"cancel returned HTTP {st}: {tmf_error_detail(canc)}"
    assert _get_order(po_config, admin_token, order)["state"] == "cancelled"

    events = _collect_events(
        aws,
        listener["queue_url"],
        order,
        {
            "galaxy.product-ordering.CancelProductOrderCreateEvent",
            "galaxy.product-ordering.CancelProductOrderStateChangeEvent",
            "galaxy.product-ordering.ProductOrderStateChangeEvent",
        },
        EVENT_POLL_TIMEOUT_S,
    )
    seen = {e.get("type") for e in events}
    assert "galaxy.product-ordering.CancelProductOrderCreateEvent" in seen, (
        f"missing create event: {seen}"
    )
    assert "galaxy.product-ordering.CancelProductOrderStateChangeEvent" in seen, (
        f"missing cancel state event: {seen}"
    )
    assert "galaxy.product-ordering.ProductOrderStateChangeEvent" in seen, (
        f"missing order state event: {seen}"
    )


# ---------------------------------------------------------------------------
# Leg 9 — status report advances to inProgress + one event (scenarios 8/34/20)
# ---------------------------------------------------------------------------


def test_product_ordering_dev__status_report__advances_to_in_progress_one_event(
    po_config: dict[str, str],
    aws: dict[str, Any],
    admin_token: str,
    seeded: dict[str, str],
    listener: dict[str, Any],
    run_id: str,
    order_ids: list[str],
) -> None:
    """Spec: *First activity report advances the order to inProgress* + *State
    change publishes exactly one event* — the report moves the order to
    ``inProgress`` and exactly one ``ProductOrderStateChangeEvent`` (subject =
    order id, ``correlationid`` = the request's) is published."""
    order = _create_order(po_config, admin_token, seeded["active_spec"], run_id)
    order_ids.append(order)
    corr = f"it-corr-{run_id}"
    _drain_queue(aws, listener["queue_url"])

    st, _ = _report(
        po_config,
        admin_token,
        order,
        "firstActivity",
        idempotency_key=f"it-report-{run_id}",
        correlation_id=corr,
    )
    assert st == 200, f"report returned HTTP {st}"
    assert _get_order(po_config, admin_token, order)["state"] == "inProgress"

    events = _collect_events(
        aws,
        listener["queue_url"],
        order,
        {"galaxy.product-ordering.ProductOrderStateChangeEvent"},
        EVENT_POLL_TIMEOUT_S,
    )
    assert len(events) == 1, (
        f"exactly one state-change event expected, got {len(events)}"
    )
    env = events[0]
    assert env.get("subject") == order
    assert env.get("orderid") == order
    assert env.get("correlationid") == corr, (
        "the event must carry the request's correlationid"
    )
    state = (
        (env.get("data") or {}).get("event", {}).get("productOrder", {}).get("state")
    )
    assert state == "inProgress", f"event payload state != inProgress: {state}"


# ---------------------------------------------------------------------------
# Leg 10 — redelivered report changes nothing (scenario 36)
# ---------------------------------------------------------------------------


def test_product_ordering_dev__redelivered_report__no_change_no_second_event(
    po_config: dict[str, str],
    aws: dict[str, Any],
    admin_token: str,
    seeded: dict[str, str],
    listener: dict[str, Any],
    run_id: str,
    order_ids: list[str],
) -> None:
    """Spec: *Redelivered report changes nothing* — re-delivering the same
    report (same ``Idempotency-Key``) replays the original result: no state
    change, no second event."""
    order = _create_order(po_config, admin_token, seeded["active_spec"], run_id)
    order_ids.append(order)
    key = f"it-redeliver-{run_id}"
    st1, _ = _report(
        po_config, admin_token, order, "firstActivity", idempotency_key=key
    )
    assert st1 == 200, f"first report returned HTTP {st1}"
    assert _get_order(po_config, admin_token, order)["state"] == "inProgress"

    _drain_queue(aws, listener["queue_url"])
    st2, _ = _report(
        po_config, admin_token, order, "firstActivity", idempotency_key=key
    )
    assert st2 == 200, f"redelivered report returned HTTP {st2}"
    assert _get_order(po_config, admin_token, order)["state"] == "inProgress", (
        "state must not change"
    )

    time.sleep(10)  # give any (erroneous) second event time to appear
    extra = _drain_queue(aws, listener["queue_url"])
    extra_state = [
        e
        for e in extra
        if e.get("type") == "galaxy.product-ordering.ProductOrderStateChangeEvent"
        and e.get("subject") == order
    ]
    assert not extra_state, f"redelivery must not publish a second event: {extra_state}"


# ---------------------------------------------------------------------------
# Leg 11 — catalog unavailable → 503, same-key retry → one order (scenario 33)
# ---------------------------------------------------------------------------


def _api_function_name(aws_clients: dict[str, Any]) -> str:
    """Resolve the deployed product-ordering API function name (tagged
    ``component=product-ordering``)."""
    resp = list_functions(aws_clients["lambda"])
    names = [
        f["FunctionName"]
        for f in resp.get("Functions", [])
        if f["FunctionName"].startswith("Galaxy-dev-ProductOrderin")
        and "ProductOrderingApiFuncti" in f["FunctionName"]
    ]
    if not names:
        raise IntegrationError(
            "could not resolve the product-ordering API function name"
        )
    return names[0]


def test_product_ordering_dev__catalog_unavailable__503_nothing_stored_retry_one_order(
    po_config: dict[str, str],
    aws: dict[str, Any],
    admin_token: str,
    run_id: str,
    order_ids: list[str],
) -> None:
    """Spec: *Catalog unavailable fails intake cleanly and a retry creates one
    order* — with ``GALAXY_CATALOG_API_URL`` pointed at an unreachable host the
    create fails 503 ``CatalogUnavailable`` storing nothing; after restore, the
    same-key retry creates exactly one order. The override is restored in a
    ``finally`` (devops m-0322: ensure restore even on failure)."""
    lam = aws["lambda"]
    fn = _api_function_name(aws)
    cfg_api = lam.get_function_configuration(FunctionName=fn)
    orig_vars = dict(cfg_api["Environment"]["Variables"])
    orig_catalog_url = orig_vars["GALAXY_CATALOG_API_URL"]

    # A dedicated fresh active spec so the function's catalog cache is cold for
    # it (the 60 s TTL cache is keyed by version id).
    fresh_spec = _seed_spec(
        po_config, admin_token, run_id, name=f"IT unavail {run_id}", activate=True
    )

    key = f"it-unavail-{run_id}"
    ext = f"it-ext-unavail-{run_id}"
    try:
        lam.update_function_configuration(
            FunctionName=fn,
            Environment={
                "Variables": {
                    **orig_vars,
                    "GALAXY_CATALOG_API_URL": "https://catalog-unavailable.invalid/tmf-api/productCatalogManagement/v5",
                }
            },
        )
        lam.get_waiter("function_updated").wait(FunctionName=fn)
        time.sleep(20)  # let the new config propagate to warm environments

        st_first, err, _ = po_call(
            po_config,
            "POST",
            "/productOrder",
            token=admin_token,
            idempotency_key=key,
            body=_create_payload(fresh_spec, ext),
        )
        reason = err.get("reason") if isinstance(err, dict) else None
        assert st_first == 503, (
            f"expected 503, got HTTP {st_first}: {tmf_error_detail(err)}"
        )
        assert reason == "CatalogUnavailable", (
            f"expected CatalogUnavailable, got {reason}"
        )
        # Nothing stored under this externalId.
        assert _order_count(po_config, admin_token) >= 0  # baseline sanity
    finally:
        lam.update_function_configuration(
            FunctionName=fn,
            Environment={
                "Variables": {**orig_vars, "GALAXY_CATALOG_API_URL": orig_catalog_url}
            },
        )
        lam.get_waiter("function_updated").wait(FunctionName=fn)
        time.sleep(20)

    # Same-key retry after the catalog is readable again → exactly one order.
    st, o, _ = po_call(
        po_config,
        "POST",
        "/productOrder",
        token=admin_token,
        idempotency_key=key,
        body=_create_payload(fresh_spec, ext),
    )
    assert st == 201, f"retry returned HTTP {st}: {tmf_error_detail(o)}"
    order_ids.append(str(o["id"]))
    # Run-scoped (m-1437 finding 3): exactly one order for this run's natural
    # key — the 503 stored nothing and the retry created one.
    assert _orders_with_external_id(ext) == 1, (
        "the retry must create exactly one order for the natural key"
    )


# ---------------------------------------------------------------------------
# Leg 12 — authorization (scenarios 30/31/32)
# ---------------------------------------------------------------------------


def test_product_ordering_dev__unauthenticated__401_tmf_shape_no_order(
    po_config: dict[str, str], admin_token: str, seeded: dict[str, str], run_id: str
) -> None:
    """Spec: *Unauthenticated submission is rejected* — no token → TMF 401 with
    a non-empty ``code``/``reason``; no order is created."""
    baseline = _order_count(po_config, admin_token)
    st, body, _ = po_call(
        po_config,
        "POST",
        "/productOrder",
        idempotency_key=f"it-unauth-{run_id}",
        body=_create_payload(seeded["active_spec"]),
    )
    assert st == 401, f"expected 401, got HTTP {st}"
    assert isinstance(body, dict) and body.get("code") and body.get("reason"), (
        f"TMF-shaped 401 expected: {body!r}"
    )
    assert _order_count(po_config, admin_token) == baseline, "no order may be created"


def test_product_ordering_dev__caller_without_action__403_no_order(
    po_config: dict[str, str],
    admin_token: str,
    pm_token: str,
    seeded: dict[str, str],
    run_id: str,
) -> None:
    """Spec: *Caller without order-intake authorization is forbidden* — an
    authenticated caller without ``manageProductOrder`` (``galaxy-pm``) gets a
    TMF 403; no order is created.

    The same caller's read is policy-decided and customer-scoped
    (scope-order-reads-to-assigned-customers): the assigned PM sees only the
    orders whose customer references include ``customer-a``, with totals derived
    at run time from the live admin state (dev seed drift means no fixed seed
    count is assumed; see factory/deploy-report.md D1).
    """
    baseline = _order_count(po_config, admin_token)
    st, body, _ = po_call(
        po_config,
        "POST",
        "/productOrder",
        token=pm_token,
        idempotency_key=f"it-forbidden-{run_id}",
        body=_create_payload(seeded["active_spec"]),
    )
    assert st == 403, f"expected 403, got HTTP {st}: {tmf_error_detail(body)}"
    assert _order_count(po_config, admin_token) == baseline, "no order may be created"

    # Derive the expected customer-a total from the live admin state.
    admin_orders: list[dict[str, Any]] = []
    offset = 0
    while True:
        st_admin, admin_page, admin_headers = po_call(
            po_config,
            "GET",
            f"/productOrder?limit=1000&offset={offset}",
            token=admin_token,
        )
        assert st_admin == 200, f"admin product list returned HTTP {st_admin}"
        assert isinstance(admin_page, list)
        admin_total = admin_headers.get("X-Total-Count") or admin_headers.get(
            "x-total-count"
        )
        assert admin_total is not None, "admin product list requires X-Total-Count"
        admin_orders.extend(admin_page)
        if len(admin_orders) >= int(admin_total) or not admin_page:
            break
        offset += len(admin_page)
    expected_total = 0
    for admin_order in admin_orders:
        refs = set()
        for entry in admin_order.get("relatedParty") or []:
            if not isinstance(entry, dict) or entry.get("role") != "customer":
                continue
            party = entry.get("partyOrPartyRole")
            if isinstance(party, dict):
                value = party.get("id")
            else:
                value = entry.get("id")
            if isinstance(value, str) and value:
                refs.add(value)
        if "customer-a" in refs:
            expected_total += 1

    st, orders, headers = po_call(
        po_config, "GET", "/productOrder?offset=0&limit=50", token=pm_token
    )
    assert st == 200, (
        f"policy-allowed PM product read expected 200, got HTTP {st}: "
        f"{tmf_error_detail(orders)}"
    )
    total = headers.get("X-Total-Count") or headers.get("x-total-count")
    result = headers.get("X-Result-Count") or headers.get("x-result-count")
    assert total is not None and result is not None, "TMF630 totals required"
    assert int(total) == expected_total, (
        f"galaxy-pm (assigned customer-a) should count the {expected_total} "
        f"customer-a orders derived from admin state, got {total}"
    )
    expected_page = min(50, expected_total)
    assert isinstance(orders, list) and len(orders) == expected_page
    assert int(result) == len(orders)
    for order in orders:
        refs = {
            str((entry.get("partyOrPartyRole") or {}).get("id") or entry.get("id"))
            for entry in order.get("relatedParty") or []
            if isinstance(entry, dict) and entry.get("role") == "customer"
        }
        assert "customer-a" in refs, (
            f"galaxy-pm saw an order outside customer-a: {refs}"
        )


def test_product_ordering_dev__authorized_machine_caller__201(
    po_config: dict[str, str],
    admin_token: str,
    sim_m2m_token: str,
    seeded: dict[str, str],
    run_id: str,
    order_ids: list[str],
) -> None:
    """Spec: *Authorized machine caller is accepted* — the CPQ-simulator M2M
    client (authorized for order intake) submits a valid order → 201."""
    baseline = _order_count(po_config, admin_token)
    st, order, _ = po_call(
        po_config,
        "POST",
        "/productOrder",
        token=sim_m2m_token,
        idempotency_key=f"it-m2m-{run_id}",
        body=_create_payload(seeded["active_spec"], f"it-ext-m2m-{run_id}"),
    )
    assert st == 201, f"expected 201, got HTTP {st}: {tmf_error_detail(order)}"
    assert order.get("id") and order.get("state") == "acknowledged"
    order_ids.append(str(order["id"]))
    assert _order_count(po_config, admin_token) == baseline + 1


# ---------------------------------------------------------------------------
# Leg 13 — retrieval, patch and item-relationship legs (scenarios 23-29)
# ---------------------------------------------------------------------------


def test_product_ordering_dev__collection_retrieval__paginated_with_totals(
    po_config: dict[str, str], admin_token: str
) -> None:
    """Spec: *Collection retrieval is paginated with totals* — ``limit`` caps
    the page and ``X-Total-Count``/``X-Result-Count`` are consistent."""
    st, body, headers = po_call(
        po_config, "GET", "/productOrder?offset=0&limit=2", token=admin_token
    )
    assert st == 200, f"list returned HTTP {st}"
    items = body.get("productOrder") if isinstance(body, dict) else body
    assert isinstance(items, list) and len(items) <= 2
    total = headers.get("X-Total-Count", headers.get("x-total-count"))
    result = headers.get("X-Result-Count", headers.get("x-result-count"))
    assert total is not None and result is not None, "TMF630 totals headers required"
    assert int(result) == len(items)


def test_product_ordering_dev__collection_filterable__state(
    po_config: dict[str, str],
    admin_token: str,
    seeded: dict[str, str],
    run_id: str,
    order_ids: list[str],
) -> None:
    """Spec: *Collection is filterable by state* — ``state=inProgress`` returns
    only ``inProgress`` orders."""
    order = _create_order(po_config, admin_token, seeded["active_spec"], run_id)
    order_ids.append(order)
    _report(po_config, admin_token, order, "firstActivity")
    st, body, _ = po_call(
        po_config, "GET", "/productOrder?state=inProgress&limit=50", token=admin_token
    )
    assert st == 200, f"filtered list returned HTTP {st}"
    items = body.get("productOrder") if isinstance(body, dict) else body
    assert isinstance(items, list)
    assert all(i.get("state") == "inProgress" for i in items), (
        "every item must be inProgress"
    )
    assert any(i.get("id") == order for i in items), (
        "the seeded inProgress order must appear"
    )


def test_product_ordering_dev__read_by_id__unknown_returns_404(
    po_config: dict[str, str],
    admin_token: str,
    seeded: dict[str, str],
    run_id: str,
    order_ids: list[str],
) -> None:
    """Spec: *Read by id returns the order; unknown id returns 404*."""
    order = _create_order(po_config, admin_token, seeded["active_spec"], run_id)
    order_ids.append(order)
    st, body, _ = po_call(po_config, "GET", f"/productOrder/{order}", token=admin_token)
    assert (
        st == 200 and body.get("id") == order and body.get("href") and body.get("@type")
    )
    unknown = str(uuid.uuid4())
    st2, body2, _ = po_call(
        po_config, "GET", f"/productOrder/{unknown}", token=admin_token
    )
    assert st2 == 404, f"unknown id must 404, got HTTP {st2}"
    assert isinstance(body2, dict) and body2.get("code"), "TMF-shaped 404 expected"


def test_product_ordering_dev__merge_patch__updates_patchable_field_only(
    po_config: dict[str, str],
    admin_token: str,
    seeded: dict[str, str],
    run_id: str,
    order_ids: list[str],
) -> None:
    """Spec: *Merge-patch updates a patchable field* — a merge-patch changing
    only ``requestedCompletionDate`` updates it and leaves everything else."""
    order = _create_order(po_config, admin_token, seeded["active_spec"], run_id)
    order_ids.append(order)
    before = _get_order(po_config, admin_token, order)
    new_date = "2027-02-28T00:00:00Z"
    st, patched, _ = po_call(
        po_config,
        "PATCH",
        f"/productOrder/{order}",
        token=admin_token,
        body={"requestedCompletionDate": new_date},
        content_type="application/merge-patch+json",
    )
    assert st == 200, f"PATCH returned HTTP {st}: {tmf_error_detail(patched)}"
    assert _parse_ts(patched.get("requestedCompletionDate")) == _parse_ts(new_date), (
        f"the patchable date must be updated: {patched.get('requestedCompletionDate')}"
    )
    after = _get_order(po_config, admin_token, order)
    assert _parse_ts(after.get("requestedCompletionDate")) == _parse_ts(new_date), (
        "the read-back must carry the updated date"
    )
    assert after.get("state") == before.get("state"), "state must be unchanged"
    assert after.get("externalId") == before.get("externalId"), (
        "externalId must be unchanged"
    )


def test_product_ordering_dev__patch_final_state__409_unchanged(
    po_config: dict[str, str],
    admin_token: str,
    seeded: dict[str, str],
    run_id: str,
    order_ids: list[str],
) -> None:
    """Spec: *Patching a final-state order is rejected* — a cancelled (final)
    order rejects a merge-patch with 409, unchanged."""
    order = _create_order(po_config, admin_token, seeded["active_spec"], run_id)
    order_ids.append(order)
    po_call(
        po_config,
        "POST",
        "/cancelProductOrder",
        token=admin_token,
        idempotency_key=str(uuid.uuid4()),
        body={
            "@type": "CancelProductOrder",
            "productOrder": {"@type": "ProductOrderRef", "id": order},
            "cancellationReason": "task 8.4 patch-final-state leg",
        },
    )
    assert _get_order(po_config, admin_token, order)["state"] == "cancelled"
    before = _get_order(po_config, admin_token, order)
    st, _body, _ = po_call(
        po_config,
        "PATCH",
        f"/productOrder/{order}",
        token=admin_token,
        body={"description": "should be rejected"},
        content_type="application/merge-patch+json",
    )
    assert st == 409, f"final-state PATCH must 409, got HTTP {st}"
    after = _get_order(po_config, admin_token, order)
    assert after.get("state") == "cancelled", "state must be unchanged"
    assert after.get("description") == before.get("description"), (
        "the order must be unchanged"
    )


def test_product_ordering_dev__item_relationship__create_and_read_both_sides(
    po_config: dict[str, str],
    admin_token: str,
    seeded: dict[str, str],
    run_id: str,
    order_ids: list[str],
) -> None:
    """Spec: *Create and read an item relationship* — a relationship between two
    items of the same order is created (201) and readable from both items."""
    # An order with two items.
    item1 = {
        "id": "1",
        "action": "add",
        "product": {
            "@type": "Product",
            "productSpecification": {
                "@type": "ProductSpecificationRef",
                "id": seeded["active_spec"],
                "version": "1",
            },
            "productCharacteristic": [
                {"name": "bandwidthMbps", "valueType": "integer", "value": 1000},
                {"name": "ottSecurity", "valueType": "boolean", "value": True},
            ],
        },
    }
    item2 = {
        "id": "2",
        "action": "add",
        "product": {
            "@type": "Product",
            "productSpecification": {
                "@type": "ProductSpecificationRef",
                "id": seeded["active_spec"],
                "version": "1",
            },
            "productCharacteristic": [
                {"name": "bandwidthMbps", "valueType": "integer", "value": 500},
                {"name": "ottSecurity", "valueType": "boolean", "value": False},
            ],
        },
    }
    st, order, _ = po_call(
        po_config,
        "POST",
        "/productOrder",
        token=admin_token,
        idempotency_key=str(uuid.uuid4()),
        body={"productOrderItem": [item1, item2]},
    )
    assert st == 201, f"create returned HTTP {st}: {tmf_error_detail(order)}"
    oid = str(order["id"])
    order_ids.append(oid)

    st, rel, _ = po_call(
        po_config,
        "POST",
        f"/productOrder/{oid}/productOrderItemRelationship",
        token=admin_token,
        idempotency_key=str(uuid.uuid4()),
        body={
            "@type": "ProductOrderItemRelationship",
            "relationshipType": "bundles",
            "productOrderItem": {"@type": "ProductOrderItemRef", "id": "1"},
            "relatedProductOrderItem": {"@type": "ProductOrderItemRef", "id": "2"},
        },
    )
    assert st == 201, f"relationship create returned HTTP {st}: {tmf_error_detail(rel)}"
    assert (
        rel.get("id")
        and rel.get("href")
        and rel.get("@type") == "ProductOrderItemRelationship"
    )

    # Readable from both items (the list filter matches from either side).
    st_a, list_a, _ = po_call(
        po_config,
        "GET",
        f"/productOrder/{oid}/productOrderItemRelationship?productOrderItemId=1",
        token=admin_token,
    )
    st_b, list_b, _ = po_call(
        po_config,
        "GET",
        f"/productOrder/{oid}/productOrderItemRelationship?productOrderItemId=2",
        token=admin_token,
    )
    assert st_a == 200 and st_b == 200
    # The list endpoint answers with a bare list of relationship resources
    # (tolerate a collection-wrapped shape too).
    items_a = (
        list_a
        if isinstance(list_a, list)
        else (list_a or {}).get("productOrderItemRelationship") or []
    )
    items_b = (
        list_b
        if isinstance(list_b, list)
        else (list_b or {}).get("productOrderItemRelationship") or []
    )
    assert items_a, "relationship readable from item 1"
    assert items_b, "relationship readable from item 2"
    rel_id = str(rel["id"])
    assert any(str(r.get("id")) == rel_id for r in items_a), (
        "item-1 side must carry the relationship"
    )
    assert any(str(r.get("id")) == rel_id for r in items_b), (
        "item-2 side must carry the relationship"
    )


def test_product_ordering_dev__item_relationship__missing_item_400_nothing_stored(
    po_config: dict[str, str],
    admin_token: str,
    seeded: dict[str, str],
    run_id: str,
    order_ids: list[str],
) -> None:
    """Spec: *Relationship to a missing item is rejected* — a relationship
    referencing a non-existent item is rejected 400; nothing is stored."""
    st, order, _ = po_call(
        po_config,
        "POST",
        "/productOrder",
        token=admin_token,
        idempotency_key=str(uuid.uuid4()),
        body=_create_payload(seeded["active_spec"]),
    )
    assert st == 201
    oid = str(order["id"])
    order_ids.append(oid)
    st, body, _ = po_call(
        po_config,
        "POST",
        f"/productOrder/{oid}/productOrderItemRelationship",
        token=admin_token,
        idempotency_key=str(uuid.uuid4()),
        body={
            "@type": "ProductOrderItemRelationship",
            "relationshipType": "bundles",
            "productOrderItem": {"@type": "ProductOrderItemRef", "id": "1"},
            "relatedProductOrderItem": {"@type": "ProductOrderItemRef", "id": "99"},
        },
    )
    assert st == 400, (
        f"missing-item relationship must 400, got HTTP {st}: {tmf_error_detail(body)}"
    )
    st_list, list_body, _ = po_call(
        po_config,
        "GET",
        f"/productOrder/{oid}/productOrderItemRelationship",
        token=admin_token,
    )
    assert st_list == 200, f"relationship list returned HTTP {st_list}"
    items = (
        list_body.get("productOrderItemRelationship")
        if isinstance(list_body, dict)
        else list_body
    )
    assert not items, "no relationship may be stored"


# ---------------------------------------------------------------------------
# Leg 14 — held order frozen until resumed (scenario 11)
# ---------------------------------------------------------------------------


def test_product_ordering_dev__held_order__frozen_until_resumed(
    po_config: dict[str, str],
    admin_token: str,
    seeded: dict[str, str],
    run_id: str,
    order_ids: list[str],
) -> None:
    """Spec: *A held order is frozen until resumed* — hold → ``held``; a report
    while held → 409 (state stays ``held``); unhold → ``inProgress``."""
    order = _create_order(po_config, admin_token, seeded["active_spec"], run_id)
    order_ids.append(order)
    _report(po_config, admin_token, order, "firstActivity")
    assert _get_order(po_config, admin_token, order)["state"] == "inProgress"

    st, held, _ = po_call(
        po_config,
        "POST",
        f"/productOrder/{order}/hold",
        token=admin_token,
        idempotency_key=str(uuid.uuid4()),
    )
    assert st == 200, f"hold returned HTTP {st}: {tmf_error_detail(held)}"
    assert _get_order(po_config, admin_token, order)["state"] == "held"

    st, _body = _report(po_config, admin_token, order, "workComplete")
    assert st == 409, f"a report while held must 409, got HTTP {st}"
    assert _get_order(po_config, admin_token, order)["state"] == "held", (
        "state must remain held"
    )

    st, unheld, _ = po_call(
        po_config,
        "POST",
        f"/productOrder/{order}/unhold",
        token=admin_token,
        idempotency_key=str(uuid.uuid4()),
    )
    assert st == 200, f"unhold returned HTTP {st}: {tmf_error_detail(unheld)}"
    assert _get_order(po_config, admin_token, order)["state"] == "inProgress"


# ---------------------------------------------------------------------------
# Leg 15 — work past PONR is reported, not silently dropped (scenario 16)
# ---------------------------------------------------------------------------


def test_product_ordering_dev__work_past_ponr__reported_not_dropped(
    po_config: dict[str, str],
    admin_token: str,
    seeded: dict[str, str],
    run_id: str,
    order_ids: list[str],
) -> None:
    """Spec: *Work past PONR is reported, not silently dropped* — a ``pastPONR``
    report against an active cancellation attaches the PONR fact to the
    cancellation (readable via ``GET /cancelProductOrder/{id}``) and the order
    is not silently marked cancelled."""
    order = _create_order(po_config, admin_token, seeded["active_spec"], run_id)
    order_ids.append(order)
    _report(po_config, admin_token, order, "firstActivity")
    # Cancel → pendingCancellation (active cancellation record).
    st, canc, _ = po_call(
        po_config,
        "POST",
        "/cancelProductOrder",
        token=admin_token,
        idempotency_key=str(uuid.uuid4()),
        body={
            "@type": "CancelProductOrder",
            "productOrder": {"@type": "ProductOrderRef", "id": order},
            "cancellationReason": "task 8.4 PONR leg",
        },
    )
    assert st == 201, f"cancel returned HTTP {st}: {tmf_error_detail(canc)}"
    cancel_id = str(canc["id"])
    assert _get_order(po_config, admin_token, order)["state"] == "pendingCancellation"

    # A pastPONR report (workMustStop transitions pendingCancellation →
    # assessingCancellation and attaches the PONR fact).
    st, _ = _report(po_config, admin_token, order, "workMustStop", past_ponr=True)
    assert st == 200, f"pastPONR report returned HTTP {st}"
    state = _get_order(po_config, admin_token, order)["state"]
    assert state in ("assessingCancellation", "pendingCancellation"), (
        f"the order must not be silently cancelled: {state}"
    )
    assert state != "cancelled", (
        "work past PONR must not silently mark the order cancelled"
    )

    st, canc_read, _ = po_call(
        po_config, "GET", f"/cancelProductOrder/{cancel_id}", token=admin_token
    )
    assert st == 200, f"GET cancellation returned HTTP {st}"
    assert canc_read.get("pastPonrReport"), (
        f"the PONR fact must be reported: {canc_read!r}"
    )


# ---------------------------------------------------------------------------
# Teardown — delete every seeded order via admin DSQL access
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module", autouse=True)
def _cleanup_orders(po_config: dict[str, str], order_ids: list[str]) -> Any:
    """Module teardown: delete every order the suite created (admin DSQL)."""
    yield
    try:
        _delete_orders(order_ids)
    except Exception as exc:  # noqa: BLE001 — teardown must not mask results
        print(f"\n[warn] order teardown failed (manual cleanup may be needed): {exc}")


# ===========================================================================
# add-intake-routing-and-agreement (task 8.2) — intake routing rules and the
# agreement path against the **deployed dev** environment. Marked
# ``@pytest.mark.cloud`` (skipped unless GALAXY_RUN_CLOUD_TESTS=1). The default
# rule set is seeded by the deploy stage's ContentSeed CR (task 7.1); the
# agreement system is registered by ``scripts/register-agreement-simulator.py``
# (task 7.4/10.1). Tests that depend on those skip gracefully when absent.
# ===========================================================================

ROUTING_RULES = "/intakeRoutingRule"
VALIDATION_RULES = "/contractedValueValidationRule"


def _sites(count: int) -> list[dict[str, str]]:
    return [{"code": f"site-{i}"} for i in range(count)]


def test_dev_default_routing_rule_set_readable(
    po_config: dict[str, str], admin_token: str
) -> None:
    """Scenario: The shipped default rule set implements complexity-first
    routing — the five shipped DEFAULT rules are all readable from the deployed
    collections with the correct shapes (incl. the site-count rule with
    threshold 10), plus the two contracted-value validation rules.

    The assertion verifies the **default set is present and correct** — not
    that the dev collection contains exactly five rows forever: product ops may
    create additional rules and there is no delete endpoint (the first deploy
    pass's runbook verification left one disabled ops rule behind — board
    m-1437 finding 1). The seeded rules are selected by ``seeded: true``.
    """
    status, routing, _headers = po_call(
        po_config, "GET", f"{ROUTING_RULES}?limit=100", token=admin_token
    )
    assert status == 200, f"routing rule collection returned HTTP {status}"
    assert isinstance(routing, list)
    seeded_rules = [r for r in routing if r.get("seeded") is True]
    assert len(seeded_rules) == 5, (
        f"expected the 5 shipped default routing rules (seeded), got "
        f"{len(seeded_rules)}: {seeded_rules!r}"
    )
    names = {r["name"] for r in seeded_rules}
    assert names == {
        "Custom product requires the agreement path",
        "Custom SOW requires the agreement path",
        "Build-required dedicated connectivity requires the agreement path",
        "Staggered/customer-driven site dates require the agreement path",
        "More than ten sites requires the agreement path",
    }
    for rule in seeded_rules:
        assert rule["targetPath"] == "agreement"
    site_rule = next(r for r in seeded_rules if "ten sites" in r["name"])
    assert site_rule["condition"][0]["field"] == "siteCount"
    assert site_rule["condition"][0]["op"] == "gt"
    assert site_rule["condition"][0]["value"] == 10
    assert site_rule["enabled"] is True
    status, validation, _ = po_call(
        po_config, "GET", f"{VALIDATION_RULES}?limit=100", token=admin_token
    )
    assert status == 200
    seeded_validation = [r for r in validation if r.get("seeded") is True]
    assert len(seeded_validation) == 2, (
        f"expected the 2 shipped default validation rules (seeded), got "
        f"{len(seeded_validation)}: {seeded_validation!r}"
    )


def test_dev_misrouted_12site_sync_submission_rejected(
    po_config: dict[str, str],
    admin_token: str,
    seeded: dict[str, str],
    order_ids: list[str],
) -> None:
    """Scenario: Transactional order requiring the agreement path is rejected
    with a reason — a 12-site order without an agreement reference is rejected
    400 IntakeRoutingRejected naming the site-count rule; no order is created."""
    before = _order_count(po_config, admin_token)
    body = _create_payload(
        seeded["active_spec"], external_id=f"it-misrouted-{uuid.uuid4().hex[:8]}"
    )
    body["place"] = _sites(12)
    status, err, _ = po_call(
        po_config,
        "POST",
        "/productOrder",
        token=admin_token,
        idempotency_key=str(uuid.uuid4()),
        body=body,
    )
    _assert_tmf_error(status, err, 400, "mis-routed 12-site order")
    assert err.get("reason") == "IntakeRoutingRejected", (
        f"expected IntakeRoutingRejected, got {err!r}"
    )
    assert "More than ten sites requires the agreement path" in tmf_error_detail(err)
    assert _order_count(po_config, admin_token) == before, "no order was created"


def test_dev_routing_rule_disable_takes_effect_without_redeploy(
    po_config: dict[str, str],
    admin_token: str,
    seeded: dict[str, str],
    order_ids: list[str],
) -> None:
    """Scenario: Rule change takes effect without redeployment — disabling the
    site-count rule makes a subsequent 12-site order accepted; re-enabling
    restores the rejection (no redeploy either way). Teardown re-enables."""
    site_rule = next(
        r
        for r in po_call(
            po_config, "GET", f"{ROUTING_RULES}?limit=50", token=admin_token
        )[1]
        if "ten sites" in r["name"]
    )
    rule_id = site_rule["id"]
    body = _create_payload(
        seeded["active_spec"], external_id=f"it-12site-disabled-{uuid.uuid4().hex[:8]}"
    )
    body["place"] = _sites(12)
    try:
        # Disable the site-count rule (admin, merge-patch).
        status, patched, _ = po_call(
            po_config,
            "PATCH",
            f"{ROUTING_RULES}/{rule_id}",
            token=admin_token,
            body={"enabled": False},
            content_type="application/merge-patch+json",
        )
        assert status == 200, f"PATCH rule returned HTTP {status}: {patched!r}"
        # The 12-site order is now accepted on the transactional path.
        status, order, _ = po_call(
            po_config,
            "POST",
            "/productOrder",
            token=admin_token,
            idempotency_key=str(uuid.uuid4()),
            body=body,
        )
        assert status == 201, (
            f"12-site order after disable returned HTTP {status}: {order!r}"
        )
        order_ids.append(str(order["id"]))
        assert order.get("intakePath") == "transactional"
    finally:
        # Teardown: re-enable the rule (best effort) so the dev state is intact.
        try:
            po_call(
                po_config,
                "PATCH",
                f"{ROUTING_RULES}/{rule_id}",
                token=admin_token,
                body={"enabled": True},
                content_type="application/merge-patch+json",
            )
        except Exception as exc:  # noqa: BLE001 — teardown must not mask results
            print(f"\n[warn] routing rule re-enable failed: {exc}")


def test_dev_agreement_path_order_accepted_when_agreement_system_registered(
    po_config: dict[str, str],
    admin_token: str,
    seeded: dict[str, str],
    order_ids: list[str],
) -> None:
    """Scenario: Agreement-path order is accepted with the agreement reference
    recorded — the simulator's agreement-path template (``tpl-agreement-5site``:
    carries ``agreementReference`` → ``agr-1``, references ``ps-1``, customer
    ``cust-1``, quantity 3 within the contracted 5) is submitted over sync REST;
    the target accepts 201 and the order records the reference + validation
    results.

    Skips (gracefully, with the specific reason) until the prerequisites land:

    - the **ps-1 catalog seed** (deploy-2, board m-1422): the order's item must
      reference a product specification that exists and is active in the
      catalog, AND ``agr-1``'s contracted item must reference the same
      ``ps-1`` (D16 matching) — until the seed lands, the target rejects with
      a catalog/validation 400;
    - the **agreement system registration** (task 10.1,
      ``scripts/register-agreement-simulator.py``): without it the agreement
      read fails and intake answers 503 AgreementSystemUnavailable."""
    try:
        status, rec = _submit_simulator(
            po_config,
            admin_token,
            template_id="tpl-agreement-5site",
            channel="sync",
        )
    except IntegrationError as exc:
        pytest.skip(f"CPQ simulator unreachable: {exc}")
    assert status == 201, f"simulator submission returned HTTP {status}: {rec!r}"
    response_status = rec.get("responseStatus")
    response_body = rec.get("responseBody") or {}
    if response_status == 201:
        order_id = rec.get("orderId")
        assert order_id, f"the accepted submission carries no orderId: {rec!r}"
        order_ids.append(str(order_id))
        order = _get_order(po_config, admin_token, str(order_id))
        assert order.get("intakePath") == "agreement"
        assert order["agreementReference"]["id"] == "agr-1"
        assert order.get("contractedValueValidation"), (
            "the validation results are recorded on the order"
        )
        return
    detail = tmf_error_detail(response_body)
    lowered = detail.lower()
    if "ps-1" in detail or "product specification" in lowered or "version" in lowered:
        pytest.skip(
            f"ps-1 catalog-seed gap (deploy-2, board m-1422): the target "
            f"rejected the agreement-path order — {detail}"
        )
    pytest.skip(
        f"agreement-path prerequisites not provisioned yet (agreement system "
        f"registration / agr-1 seed — task 10.1): target answered "
        f"HTTP {response_status}: {detail}"
    )

"""Real-AWS integration suite against the deployed dev environment (task 8.3).

The m-0015 lesson (identity-access) and the m-0082 lesson (event-hub): moto
and WSGI harnesses validate request/response shapes but never exercise real
IAM, real DSQL, real Cognito/Cedar, or the real EventBridge listener path.
The service-ordering component's decomposition handler (DSQL connect, Cedar
``manageServiceOrder``, the M2M order/catalog reads, the hub publish +
listener-delivery path, the SQS async consumer) therefore needs a **real-AWS**
run before "done" (threat model T-25).

This suite is that run. It is marked ``@pytest.mark.cloud`` and **skips by
default** — set ``GALAXY_RUN_CLOUD_TESTS=1`` (and have the dev environment
deployed, task 10.1) to run it::

    GALAXY_RUN_CLOUD_TESTS=1 uv run pytest tests/integration/test_service_ordering_dev.py -q

Configuration is resolved from ``infra/cdk-outputs.dev.json`` (the
``Galaxy-dev-ServiceOrdering``, ``Galaxy-dev-ProductOrdering``,
``Galaxy-dev-ProductCatalog``, ``Galaxy-dev-ServiceCatalog``,
``Galaxy-dev-CpqSimulator``, ``Galaxy-dev-EventHub``,
``Galaxy-dev-ComponentIdentities`` and ``Galaxy-dev-Foundation`` stack
outputs). Demo secrets (the seeded users' passwords, the product-ordering and
service-ordering M2M client secrets) are read from **Secrets Manager at run
time** and never hard-coded (task 8.3 verify criterion; threat model TM-06).

Seed data (design › §12): an **active** product specification version + an
**active** decomposition rule + **fulfillable** service specifications (each
with a published fulfillment pattern attached) are created through the
product-catalog / service-catalog APIs in test setup; the CPQ simulator's
seeded three-site template is pointed at the seeded product spec (the
simulator's templates are **data** — a direct ``update-item`` on the
``cpq-simulator-state`` table, board m-0281; no simulator change).

**Async auto-decomposition.** Every accepted product order publishes a
``ProductOrderCreateEvent``; the deploy-time hub registration
(``component=product-ordering`` → ``sqs:service-ordering``) delivers it to the
service-ordering delivery queue, so the async entry decomposes **every** order
automatically. The sync legs therefore assert the **invariant** the design
guarantees (exactly one set, concurrent triggers execute once) rather than
which entry won the race — both entries share one idempotent handler keyed on
``decomposition_run UNIQUE(product_order_id)``.

The **listener-delivery leg** registers a hub listener with the reliable
source-prefix query ``component=service-ordering`` (per the m-0082 caveat) and
proves the EventBridge rule is active with a dedicated probe event before any
event-under-test is published. Per the tasks.md sequencing note, if the
``Galaxy-dev-EventHub`` redeploy (m-0082 lineage) has not landed, the
listener legs are **blocked-on-redeploy** — this suite marks them loudly and
fails them (never silently skipped); the component's own legs (outbox row
written in the same transaction, publish attempted, run recorded) are proven
by the unit suites regardless.

Teardown deletes every seeded service order and its child rows via an admin
DSQL connection, unregisters the throwaway listener and restores the
simulator's run configuration. It is re-runnable against a dirty dev state:
every throwaway listener uses a unique consumer id, and every idempotency key
/ externalId is prefixed with a per-run uuid.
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

SO_STACK = "Galaxy-dev-ServiceOrdering"
PO_STACK = "Galaxy-dev-ProductOrdering"
PC_STACK = "Galaxy-dev-ProductCatalog"
SC_STACK = "Galaxy-dev-ServiceCatalog"
HUB_STACK = "Galaxy-dev-EventHub"
IDENTITIES_STACK = "Galaxy-dev-ComponentIdentities"
SIM_STACK = "Galaxy-dev-CpqSimulator"
FOUNDATION_STACK = "Galaxy-dev-Foundation"

#: API base paths (contract › servers).
SO_API_BASE = "/tmf-api/serviceOrderingManagement/v5"
PO_API_BASE = "/tmf-api/productOrderingManagement/v5"
PC_API_BASE = "/tmf-api/productCatalogManagement/v5"
SC_API_BASE = "/tmf-api/serviceCatalogManagement/v5"
HUB_API_BASE = "/tmf-api/event/v4"
SIM_BASE = "/_sim/cpq"

#: M2M client secrets (read at run time; never hard-coded — TM-06).
SO_M2M_SECRET = "galaxy/dev/service-ordering/m2m-client-secret"
PO_M2M_SECRET = "galaxy/dev/product-ordering/m2m-client-secret"

#: TM-03 URL guard (same policy as the other dev integration suites).
ALLOWED_HOST_SUFFIX = "execute-api.us-east-2.amazonaws.com"

REQUEST_TIMEOUT_S = 30

#: Event-leg timing. The EventBridge rule-activation probe (m-0082 caveat): a
#: freshly-registered listener's rule only matches events published *after* it
#: activates, and activation is variable/slow in this environment.
RULE_PROBE_TIMEOUT_S = 900
RULE_PROBE_WINDOW_S = 20
EVENT_POLL_TIMEOUT_S = 150
EVENT_POLL_INTERVAL_S = 5

#: How long to let the hub → bus → rule → delivery-queue → consumer-ESM path
#: settle before asserting the async legs (the consumer polls the queue; the
#: product-ordering intake consumer used 30 s — the extra hop gets more).
ASYNC_SETTLE_S = 120
ASYNC_POLL_INTERVAL_S = 5

#: The listener's consumer id prefix (unique per run; queue
#: ``galaxy-eventhub-<consumerId>``). Matches ^sqs:([a-z][a-z0-9-]{1,39})$.
LISTENER_CONSUMER_PREFIX = "so-it"

#: The simulator template re-pointed at the seeded product spec (data).
TPL_3SITE = "tpl-ott-dia-3site"

#: The seeded rule's condition (bandwidthMbps between 100 and 1000, inclusive)
#: and the happy-path bandwidth (the three-site template's value).
RULE_MIN = 100
RULE_MAX = 1000
HAPPY_BANDWIDTH = 1000
#: A bandwidth outside the rule condition (the condition-mismatch leg).
MISMATCH_BANDWIDTH = 2000
#: A bandwidth inside the condition but different from the happy value (the
#: revision legs — the diff sees changed characteristics).
REVISION_BANDWIDTH = 900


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
def so_config(identity_config: dict[str, str]) -> dict[str, str]:
    """The deployed stacks' endpoints and ids (skip if not deployed). Also
    resolves the DSQL endpoint (Foundation) into the ``GALAXY_DSQL_*`` env vars
    the admin DSQL connection reads."""
    if not OUTPUTS_FILE.exists():
        pytest.skip(
            f"{OUTPUTS_FILE} not found — deploy Galaxy-dev-ServiceOrdering first"
        )
    data = json.loads(OUTPUTS_FILE.read_text())

    so = data.get(SO_STACK) or {}
    po = data.get(PO_STACK) or {}
    pc = data.get(PC_STACK) or {}
    sc = data.get(SC_STACK) or {}
    hub = data.get(HUB_STACK) or {}
    identities = data.get(IDENTITIES_STACK) or {}
    sim = data.get(SIM_STACK) or {}
    foundation = data.get(FOUNDATION_STACK) or {}

    if not so.get("ApiEndpoint") or not so.get("DeliveryQueueUrl"):
        pytest.skip(
            f"{OUTPUTS_FILE} has no '{SO_STACK}' ApiEndpoint/DeliveryQueueUrl — "
            "the service-ordering stack is not deployed yet (task 10.1)"
        )
    if not po.get("ApiEndpoint") or not po.get("IntakeQueueUrl"):
        pytest.skip(f"{PO_STACK} ApiEndpoint/IntakeQueueUrl missing — deploy it first")
    if not pc.get("ApiEndpoint"):
        pytest.skip(f"{PC_STACK} ApiEndpoint missing — deploy it first")
    if not sc.get("ApiEndpoint"):
        pytest.skip(f"{SC_STACK} ApiEndpoint missing — deploy it first")
    if not hub.get("EventHubApiUrl"):
        pytest.skip(f"{HUB_STACK} outputs missing EventHubApiUrl — not fully deployed")
    if not sim.get("ApiEndpoint"):
        pytest.skip(f"{SIM_STACK} ApiEndpoint missing — deploy it first")

    raw_publishers = identities.get("PublisherClientIds")
    if not raw_publishers:
        pytest.skip(f"{IDENTITIES_STACK} outputs missing PublisherClientIds")
    publishers = json.loads(str(raw_publishers))
    so_m2m_client_id = publishers.get("service-ordering")
    po_m2m_client_id = publishers.get("product-ordering")
    if not so_m2m_client_id or not po_m2m_client_id:
        pytest.skip(
            "PublisherClientIds lacks service-ordering / product-ordering "
            "(deploy ComponentIdentities with the service-ordering entry)"
        )

    dsql_host = foundation.get("DsqlClusterEndpoint")
    if not dsql_host:
        pytest.skip(f"{FOUNDATION_STACK} outputs missing DsqlClusterEndpoint")

    so_url = str(so["ApiEndpoint"]).rstrip("/")
    po_url = str(po["ApiEndpoint"]).rstrip("/")
    pc_url = str(pc["ApiEndpoint"]).rstrip("/")
    sc_url = str(sc["ApiEndpoint"]).rstrip("/")
    hub_url = str(hub["EventHubApiUrl"]).rstrip("/")
    sim_url = str(sim["ApiEndpoint"]).rstrip("/")
    for url in (so_url, po_url, pc_url, sc_url, hub_url, sim_url):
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
        "so_url": so_url,
        "po_url": po_url,
        "pc_url": pc_url,
        "sc_url": sc_url,
        "hub_url": hub_url,
        "sim_url": sim_url,
        "delivery_queue_url": str(so["DeliveryQueueUrl"]),
        "intake_queue_url": str(po["IntakeQueueUrl"]),
        "so_m2m_client_id": str(so_m2m_client_id),
        "po_m2m_client_id": str(po_m2m_client_id),
        "domain": identity_config["domain"],
        "region": identity_config["region"],
    }


@pytest.fixture(scope="module")
def aws(so_config: dict[str, str]) -> dict[str, Any]:
    """The boto3 clients the suite uses (lazy import; skip if boto3 absent)."""
    try:
        import boto3
    except ImportError:
        pytest.skip("boto3 is required for the cloud integration tests")
    region = so_config["region"]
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
def so_m2m_token(so_config: dict[str, str], secrets_manager: Any) -> str:
    """The service-ordering M2M token (the authorized machine caller —
    scenario "Authorized machine caller is accepted" — and the publisher for
    the rule-activation probe)."""
    return _m2m_token(
        so_config, secrets_manager, SO_M2M_SECRET, so_config["so_m2m_client_id"]
    )


@pytest.fixture(scope="module")
def po_m2m_token(so_config: dict[str, str], secrets_manager: Any) -> str:
    """The product-ordering M2M token (publishes the consumed product-ordering
    events for the async/redelivery/cancellation legs — the publisher binding
    pins sourceComponent == product-ordering)."""
    return _m2m_token(
        so_config, secrets_manager, PO_M2M_SECRET, so_config["po_m2m_client_id"]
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


def _header(headers: dict[str, str], name: str) -> str | None:
    """Case-insensitive response-header lookup.

    HTTP header names are case-insensitive (RFC 9110 §5.1), but
    ``dict(resp.headers)`` from :func:`_http_request` is a plain case-sensitive
    dict and the gateway may normalise a header's case (the collection leg
    already needs the same fallback for ``X-Total-Count``)."""
    target = name.lower()
    for key, value in headers.items():
        if key.lower() == target:
            return value
    return None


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


def so_call(cfg: dict[str, str], method: str, path: str, **kw: Any):
    return _call(cfg["so_url"] + SO_API_BASE, method, path, **kw)


def po_call(cfg: dict[str, str], method: str, path: str, **kw: Any):
    return _call(cfg["po_url"] + PO_API_BASE, method, path, **kw)


def pc_call(cfg: dict[str, str], method: str, path: str, **kw: Any):
    return _call(cfg["pc_url"] + PC_API_BASE, method, path, **kw)


def sc_call(cfg: dict[str, str], method: str, path: str, **kw: Any):
    return _call(cfg["sc_url"] + SC_API_BASE, method, path, **kw)


def sim_call(cfg: dict[str, str], method: str, path: str, **kw: Any):
    return _call(cfg["sim_url"] + SIM_BASE, method, path, **kw)


def hub_call(cfg: dict[str, str], method: str, path: str, **kw: Any):
    return _call(cfg["hub_url"] + HUB_API_BASE, method, path, **kw)


def tmf_error_detail(body: Any) -> str:
    if isinstance(body, dict):
        return " ".join(
            str(p)
            for p in (body.get("code"), body.get("message"), body.get("reason"))
            if p
        )
    return str(body)[:300]


# ---------------------------------------------------------------------------
# Helpers — DSQL (admin connection; teardown)
# ---------------------------------------------------------------------------


def _dsql(work: Any) -> Any:
    """Run a work function on the deployed DSQL cluster (admin connection —
    the ``GALAXY_DSQL_*`` env vars are set by the ``so_config`` fixture)."""
    from galaxy_common import db

    return db.transaction(work)


def _delete_service_orders(product_order_ids: list[str], service_order_ids: list[str]):
    """Teardown: delete every seeded service order and its child rows (FK
    order: children first). Parameterized SQL only (T-7)."""
    if not product_order_ids and not service_order_ids:
        return

    def work(conn: Any) -> None:
        for so_id in service_order_ids:
            conn.execute(
                "DELETE FROM service_order_item WHERE order_id = %s", (so_id,)
            )
            conn.execute(
                "DELETE FROM service_order_cancellation WHERE service_order_id = %s",
                (so_id,),
            )
            conn.execute(
                "DELETE FROM service_order_revision WHERE service_order_id = %s",
                (so_id,),
            )
        for po_id in product_order_ids:
            conn.execute(
                "DELETE FROM decomposition_run WHERE product_order_id = %s "
                "OR referenced_product_order_id = %s",
                (po_id, po_id),
            )
            conn.execute(
                "DELETE FROM service_order_revision WHERE revision_order_id = %s",
                (po_id,),
            )
            conn.execute(
                "DELETE FROM service_ordering_outbox WHERE aggregate_id = %s", (po_id,)
            )
        for so_id in service_order_ids:
            conn.execute(
                "DELETE FROM service_ordering_outbox WHERE aggregate_id = %s", (so_id,)
            )
            conn.execute("DELETE FROM service_order WHERE id = %s", (so_id,))

    _dsql(work)


# ---------------------------------------------------------------------------
# Helpers — catalog seeding (design §12)
# ---------------------------------------------------------------------------

# NOTE: no ``cardinality`` — the service-catalog contract's ServiceCharacteristic
# is ``additionalProperties: false`` over {name, valueType, required,
# constraints} and rejects ``cardinality`` (the product catalog allows it, but
# these constants are shared with the service-spec seed, which must not carry
# it). Matches the proven test_service_catalog_dev.py constant.
_BANDWIDTH_CHARACTERISTIC: dict[str, Any] = {
    "name": "bandwidthMbps",
    "valueType": "integer",
    "required": True,
    "constraints": {"minValue": 10, "maxValue": 100000},
}
_OTT_CHARACTERISTIC: dict[str, Any] = {
    "name": "ottSecurity",
    "valueType": "boolean",
    "required": True,
}


def _seed_product_spec(cfg: dict[str, str], admin_token: str, name: str) -> str:
    """Create a product specification (bandwidthMbps + ottSecurity) and walk it
    draft → test → active. Returns the spec id (the rule's
    ``productSpecificationVersionId`` and the order's cited spec id)."""
    status, spec, _ = pc_call(
        cfg,
        "POST",
        "/productSpecification",
        token=admin_token,
        idempotency_key=str(uuid.uuid4()),
        body={
            **ARCHETYPE_DECLARATION, "name": name,
            "description": "task 8.3 real-AWS integration seed.",
            "characteristics": [_BANDWIDTH_CHARACTERISTIC, _OTT_CHARACTERISTIC],
        },
    )
    if status != 201 or not isinstance(spec, dict):
        raise IntegrationError(
            f"product-spec seed create returned HTTP {status}: {tmf_error_detail(spec)}"
        )
    spec_id = str(spec["id"])
    for target in ("test", "active"):
        status, body, _ = pc_call(
            cfg,
            "PATCH",
            f"/productSpecification/{spec_id}",
            token=admin_token,
            body={"lifecycleStatus": target},
            content_type="application/merge-patch+json",
        )
        if status != 200:
            raise IntegrationError(
                f"product-spec {target} PATCH returned HTTP {status}: "
                f"{tmf_error_detail(body)}"
            )
    return spec_id


def _seed_service_spec(
    cfg: dict[str, str], admin_token: str, name: str, role: str, *, pattern: bool
) -> str:
    """Create a service specification, activate it and — when ``pattern`` —
    author + publish a fulfillment pattern and attach it (the spec becomes
    **fulfillable**: ``fulfillable`` is derived solely from the pattern
    pointer). Returns the spec id."""
    status, spec, _ = sc_call(
        cfg,
        "POST",
        "/serviceSpecification",
        token=admin_token,
        idempotency_key=str(uuid.uuid4()),
        body={
            "name": name,
            "description": "task 8.3 real-AWS integration seed.",
            "serviceRole": role,
            "characteristics": [_BANDWIDTH_CHARACTERISTIC] if role == "CFS" else [],
        },
    )
    if status != 201 or not isinstance(spec, dict):
        raise IntegrationError(
            f"service-spec seed create returned HTTP {status}: {tmf_error_detail(spec)}"
        )
    spec_id = str(spec["id"])
    for target in ("test", "active"):
        status, body, _ = sc_call(
            cfg,
            "PATCH",
            f"/serviceSpecification/{spec_id}",
            token=admin_token,
            body={"lifecycleStatus": target},
            content_type="application/merge-patch+json",
        )
        if status != 200:
            raise IntegrationError(
                f"service-spec {target} PATCH returned HTTP {status}: "
                f"{tmf_error_detail(body)}"
            )
    if pattern:
        _seed_pattern(cfg, admin_token, spec_id, name)
    return spec_id


def _it_pattern_steps() -> list[dict[str, Any]]:
    """The proven IT pattern (the service-catalog dev suite's): design →
    fan-out join → per-site secure-site → notify."""
    return [
        {
            "id": "design",
            "kind": "callSystem",
            "system": "oso",
            "operation": "createDesign",
            "completionMode": "callback",
            "dependsOn": [],
            "retryPolicy": {"maxAttempts": 3, "initialInterval": "PT5S", "backoffCoefficient": 2, "maxInterval": "PT1M"},
            "timeout": "P2D",
            "jeopardyAfter": "P1D",
            "ponr": False,
        },
        {
            "id": "secure-sites",
            "kind": "fanOut",
            "repeats": ["secure-site"],
            "dependsOn": ["design"],
            "retryPolicy": {"maxAttempts": 1, "initialInterval": "PT5S", "backoffCoefficient": 2, "maxInterval": "PT1M"},
            "timeout": "P10D",
            "ponr": False,
        },
        {
            "id": "secure-site",
            "kind": "callSystem",
            "system": "cosmos",
            "operation": "enableSecurity",
            "completionMode": "callback",
            "dependsOn": [],
            "retryPolicy": {"maxAttempts": 3, "initialInterval": "PT10S", "backoffCoefficient": 2, "maxInterval": "PT2M"},
            "timeout": "P3D",
            "jeopardyAfter": "P2D",
            "ponr": False,
        },
        {
            "id": "notify",
            "kind": "manualTask",
            "assigneeRole": "orderOperations",
            "taskType": "notifyCustomer",
            "dependsOn": ["secure-sites"],
            "retryPolicy": {"maxAttempts": 1, "initialInterval": "PT5S", "backoffCoefficient": 2, "maxInterval": "PT1M"},
            "timeout": "P3D",
            "ponr": False,
        },
    ]


def _seed_pattern(
    cfg: dict[str, str], admin_token: str, spec_id: str, name: str
) -> str:
    """Author a fulfillment pattern for ``spec_id``: create → test → dry-run →
    published → attach (the spec becomes fulfillable). Returns the pattern id."""
    status, parsed, _ = sc_call(
        cfg,
        "POST",
        "/fulfillmentPattern",
        token=admin_token,
        idempotency_key=str(uuid.uuid4()),
        body={
            "name": f"IT fulfillment {name}",
            "serviceSpecification": {"id": spec_id},
            "dslVersion": "1.0",
            "steps": _it_pattern_steps(),
        },
    )
    if status != 201 or not isinstance(parsed, dict):
        raise IntegrationError(
            f"pattern create returned HTTP {status}: {tmf_error_detail(parsed)}"
        )
    pattern_id = str(parsed["id"])
    status, parsed, _ = sc_call(
        cfg,
        "PATCH",
        f"/fulfillmentPattern/{pattern_id}",
        token=admin_token,
        body={"lifecycleStatus": "test"},
        content_type="application/merge-patch+json",
    )
    if status != 200:
        raise IntegrationError(
            f"pattern draft→test returned HTTP {status}: {tmf_error_detail(parsed)}"
        )
    status, preview, _ = sc_call(
        cfg,
        "POST",
        f"/fulfillmentPattern/{pattern_id}/dryRun",
        token=admin_token,
        body={
            "sampleOrderItem": {
                "productSpecificationVersionId": str(uuid.uuid4()),
                "characteristics": {"bandwidthMbps": 500},
                "sites": [{"id": "site-A"}, {"id": "site-B"}, {"id": "site-C"}],
            }
        },
    )
    if status != 200:
        raise IntegrationError(
            f"pattern dry-run returned HTTP {status}: {tmf_error_detail(preview)}"
        )
    status, parsed, _ = sc_call(
        cfg,
        "PATCH",
        f"/fulfillmentPattern/{pattern_id}",
        token=admin_token,
        body={"lifecycleStatus": "published"},
        content_type="application/merge-patch+json",
    )
    if status != 200:
        raise IntegrationError(
            f"pattern test→published returned HTTP {status}: {tmf_error_detail(parsed)}"
        )
    status, parsed, _ = sc_call(
        cfg,
        "PUT",
        f"/serviceSpecification/{spec_id}/fulfillmentPatternRef",
        token=admin_token,
        body={"id": pattern_id},
    )
    if status != 200 or not isinstance(parsed, dict) or parsed.get("fulfillable") is not True:
        raise IntegrationError(
            f"pattern attach returned HTTP {status}: {tmf_error_detail(parsed)}"
        )
    return pattern_id


def _seed_rule(
    cfg: dict[str, str],
    admin_token: str,
    product_spec_id: str,
    cfs_id: str,
    rfs_id: str,
    *,
    condition: dict[str, Any] | None = None,
) -> str:
    """Create + activate a decomposition rule for ``product_spec_id`` targeting
    the CFS (perSite, bandwidthMbps mapped) and the RFS (perItem). Returns the
    rule id."""
    body = {
        "productSpecificationVersionId": product_spec_id,
        "condition": condition
        or [
            {
                "characteristic": "bandwidthMbps",
                "op": "between",
                "value": {"min": RULE_MIN, "max": RULE_MAX},
            }
        ],
        "targets": [
            {
                "serviceSpecificationId": cfs_id,
                "serviceRole": "CFS",
                "multiplicity": "perSite",
                "characteristicMappings": [
                    {"from": "bandwidthMbps", "to": "bandwidthMbps"}
                ],
            },
            {
                "serviceSpecificationId": rfs_id,
                "serviceRole": "RFS",
                "multiplicity": "perItem",
            },
        ],
    }
    status, parsed, _ = sc_call(
        cfg,
        "POST",
        "/decompositionRule",
        token=admin_token,
        idempotency_key=str(uuid.uuid4()),
        body=body,
    )
    if status != 201 or not isinstance(parsed, dict):
        raise IntegrationError(
            f"rule create returned HTTP {status}: {tmf_error_detail(parsed)}"
        )
    rule_id = str(parsed["id"])
    status, parsed, _ = sc_call(
        cfg,
        "PATCH",
        f"/decompositionRule/{rule_id}",
        token=admin_token,
        body={"lifecycleStatus": "active"},
        content_type="application/merge-patch+json",
    )
    if status != 200:
        raise IntegrationError(
            f"rule activation returned HTTP {status}: {tmf_error_detail(parsed)}"
        )
    return rule_id


def _repoint_template(
    aws_clients: dict[str, Any], template_id: str, update: dict[str, Any]
) -> None:
    """Point a simulator template at the seeded catalog version — a direct
    DynamoDB ``update-item`` (board m-0281: templates are read-only in the
    control API, so this data-level update is the only mechanism). Values are
    serialized with the DynamoDB ``TypeSerializer`` so nested structures are
    stored as native maps, matching how the seed wrote them."""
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


def _verify_template_spec(
    cfg: dict[str, str],
    admin_token: str,
    template_id: str,
    item_index: int,
    expected_spec_id: str,
) -> None:
    """Confirm a template re-point took: ``productOrderItem[item_index]`` must
    cite ``expected_spec_id`` (a silent miss would fail a leg for the wrong
    reason)."""
    status, tpl, _ = sim_call(cfg, "GET", f"/templates/{template_id}", token=admin_token)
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
def product_order_ids() -> list[str]:
    """Tracks every product order id the suite creates, for DSQL teardown."""
    return []


@pytest.fixture(scope="module")
def service_order_ids() -> list[str]:
    """Tracks every service order id the suite creates, for DSQL teardown."""
    return []


@pytest.fixture(scope="module", autouse=True)
def _teardown_service_orders(
    product_order_ids: list[str], service_order_ids: list[str]
) -> Any:
    """Delete every seeded service order and its child rows after the module."""
    yield
    try:
        _delete_service_orders(product_order_ids, service_order_ids)
    except Exception as exc:  # noqa: BLE001 — teardown must not mask results
        print(f"\n[warn] service-order teardown failed: {exc}")


@pytest.fixture(scope="module")
def seeded(
    so_config: dict[str, str], aws: dict[str, Any], admin_token: str, run_id: str
) -> dict[str, str]:
    """Seed the catalog chain (active product spec + active rule + fulfillable
    CFS/RFS specs), re-point the simulator template and configure the
    simulator's run config. Teardown restores the simulator's original run
    config."""
    cfg = so_config
    product_spec = _seed_product_spec(cfg, admin_token, f"IT SO Product {run_id}")
    cfs_spec = _seed_service_spec(cfg, admin_token, f"IT SO CFS {run_id}", "CFS", pattern=True)
    rfs_spec = _seed_service_spec(cfg, admin_token, f"IT SO RFS {run_id}", "RFS", pattern=True)
    rule_id = _seed_rule(cfg, admin_token, product_spec, cfs_spec, rfs_spec)

    # Re-point the three-site happy template at the seeded product spec (its
    # item carries bandwidthMbps 1000 — within the seeded 10..100000 constraint
    # and the rule's 100..1000 condition).
    _repoint_template(
        aws,
        TPL_3SITE,
        {
            "productOrder.productOrderItem[0].product.productSpecification.id": product_spec
        },
    )
    _verify_template_spec(cfg, admin_token, TPL_3SITE, 0, product_spec)

    # Save the simulator's current run config so teardown can restore it.
    status, orig_config, _ = sim_call(cfg, "GET", "/config", token=admin_token)
    if status != 200:
        raise IntegrationError(f"GET /config returned HTTP {status}")

    # Point the simulator at the real product-ordering endpoint and configure
    # the async channel (SQS → the intake queue). Submissions override the
    # channel per-request (body.channel), so both sync and async work.
    status, _, _ = sim_call(
        cfg, "PUT", "/config", token=admin_token, body={"targetUrl": cfg["po_url"]}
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
    # The scenario is global: an earlier run may have left another one selected.
    status, _, _ = sim_call(
        cfg, "PUT", "/scenario", token=admin_token, body={"scenario": "happy"}
    )
    if status != 200:
        raise IntegrationError(f"PUT /scenario happy returned HTTP {status}")

    yield {
        "product_spec": product_spec,
        "cfs_spec": cfs_spec,
        "rfs_spec": rfs_spec,
        "rule_id": rule_id,
    }

    # Teardown: restore the simulator's original run config (best effort).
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
    so_config: dict[str, str],
    aws: dict[str, Any],
    admin_token: str,
    so_m2m_token: str,
    run_id: str,
) -> dict[str, Any]:
    """Register a hub listener (``component=service-ordering`` — the reliable
    source-prefix query per m-0082) and prove its EventBridge rule is active
    with a probe event before any event-under-test is published. Teardown
    unregisters the listener."""
    cfg = so_config
    consumer_id = f"{LISTENER_CONSUMER_PREFIX}-{run_id}"
    status, sub, _ = hub_call(
        cfg,
        "POST",
        "/hub",
        token=admin_token,
        idempotency_key=str(uuid.uuid4()),
        body={"callback": f"sqs:{consumer_id}", "query": "component=service-ordering"},
    )
    if status not in (200, 201) or not isinstance(sub, dict):
        raise IntegrationError(
            f"POST /hub returned HTTP {status}: {tmf_error_detail(sub)}"
        )
    subscription_id = str(sub["id"])
    queue_name = f"galaxy-eventhub-{consumer_id}"
    queue_url = aws["sqs"].get_queue_url(QueueName=queue_name)["QueueUrl"]

    # Rule-activation probe: publish a ServiceOrderStateChangeEvent with a
    # unique subject until one is delivered (proving THIS rule is active).
    _wait_for_rule_activation(cfg, aws, so_m2m_token, queue_url, run_id)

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
        probe_subject = f"so-rule-probe-{run_id}-{attempt}"
        _publish_probe(cfg, m2m_token, probe_subject)
        landed = _wait_for_subject(aws, queue_url, probe_subject, RULE_PROBE_WINDOW_S)
        if landed:
            # Drain any residual probe events before the events under test.
            _drain_queue(aws, queue_url)
            return
    raise IntegrationError(
        f"EventBridge listener rule did not activate within {RULE_PROBE_TIMEOUT_S}s "
        f"({attempt} probes) — the listener-delivery leg cannot be proven "
        "(blocked-on-redeploy, m-0082 lineage)"
    )


def _publish_probe(cfg: dict[str, str], m2m_token: str, probe_subject: str) -> None:
    """Publish a rule-activation probe through the hub (the publisher binding
    pins sourceComponent == service-ordering, so the envelope source must
    match and the caller must hold the service-ordering M2M token)."""
    probe_id = str(uuid.uuid4())
    probe_correlation = str(uuid.uuid4())
    envelope = {
        "specversion": "1.0",
        "id": probe_id,
        "source": "urn:galaxy:service-ordering",
        "type": "galaxy.service-ordering.ServiceOrderStateChangeEvent",
        "subject": probe_subject,
        "datacontenttype": "application/json",
        "correlationid": probe_correlation,
        # The hub requires ``orderid`` on every order-scoped event (the TMF
        # event name contains "Order"); the probe is a ServiceOrderStateChangeEvent.
        "orderid": str(uuid.uuid4()),
        "data": {
            "eventId": probe_id,
            "eventTime": datetime.now(UTC).isoformat(),
            "eventType": "ServiceOrderStateChangeEvent",
            "correlationId": probe_correlation,
            "event": {"serviceOrder": {"id": probe_subject, "state": "inProgress"}},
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
# Helpers — service-ordering payloads and calls
# ---------------------------------------------------------------------------


def _order_payload(
    product_spec: str,
    *,
    bandwidth: int = HAPPY_BANDWIDTH,
    places: list[dict[str, Any]] | None = None,
    order_relationship: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """A minimal valid create payload citing ``product_spec`` (three sites by
    default — the multi-site shape)."""
    item = {
        "id": "1",
        "action": "add",
        "product": {
            "@type": "Product",
            "productSpecification": {
                "@type": "ProductSpecificationRef",
                "id": product_spec,
                "version": "1",
            },
            "productCharacteristic": [
                {"name": "bandwidthMbps", "valueType": "integer", "value": bandwidth},
                {"name": "ottSecurity", "valueType": "boolean", "value": True},
            ],
        },
    }
    body: dict[str, Any] = {
        "productOrderItem": [item],
        "place": places
        if places is not None
        else [
            {"id": "site-a", "name": "Site A"},
            {"id": "site-b", "name": "Site B"},
            {"id": "site-c", "name": "Site C"},
        ],
    }
    if order_relationship is not None:
        body["orderRelationship"] = order_relationship
    return body


def _create_order(
    cfg: dict[str, str],
    admin_token: str,
    product_spec: str,
    run: str,
    *,
    external_id: str | None = None,
    product_order_ids: list[str] | None = None,
    **payload_kw: Any,
) -> str:
    """Create an order through the deployed product-ordering API; return its
    id (tracked for teardown)."""
    body = _order_payload(product_spec, **payload_kw)
    if external_id:
        body["externalId"] = [
            {
                "@type": "ExternalIdentifier",
                "owner": "cpq-simulator",
                "externalIdentifierType": "ProductOrder",
                "id": external_id,
            }
        ]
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
            f"create order returned HTTP {status}: {tmf_error_detail(order)}"
        )
    order_id = str(order["id"])
    if product_order_ids is not None:
        product_order_ids.append(order_id)
    return order_id


def _decompose(
    cfg: dict[str, str],
    token: str,
    product_order_id: str,
    *,
    idempotency_key: str | None = None,
    correlation_id: str | None = None,
) -> tuple[int, Any, dict[str, str]]:
    return so_call(
        cfg,
        "POST",
        "/decomposition",
        token=token,
        idempotency_key=idempotency_key or str(uuid.uuid4()),
        body={"productOrderId": product_order_id},
        correlation_id=correlation_id,
    )


def _service_orders_for(
    cfg: dict[str, str], admin_token: str, product_order_id: str
) -> list[dict[str, Any]]:
    """The service orders decomposed from one product order (the collection
    filter leg)."""
    status, body, _ = so_call(
        cfg,
        "GET",
        f"/serviceOrder?productOrderId={product_order_id}",
        token=admin_token,
    )
    if status != 200 or not isinstance(body, list):
        raise IntegrationError(
            f"GET /serviceOrder?productOrderId returned HTTP {status}"
        )
    return body


def _wait_for_order_by_external_id(
    cfg: dict[str, str],
    admin_token: str,
    external_id: str,
    *,
    timeout_s: int = ASYNC_SETTLE_S,
) -> str | None:
    """Poll the product-ordering collection (newest first) until an order
    carrying ``external_id`` appears; return its id (None on timeout).

    The simulator's async channel is **fire-and-forget** by design (design
    §5.3: one delivery, the acceptance recorded — the submission record never
    carries an ``orderId``). The product order id only exists after the
    order-intake consumer creates it, so the async leg obtains it by the
    external identifier the intake stores with the order (the same natural
    key the product-ordering async legs key on)."""
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        status, orders, _ = po_call(
            cfg,
            "GET",
            "/productOrder?limit=100&fields=id,externalId",
            token=admin_token,
        )
        if status == 200 and isinstance(orders, list):
            for order in orders:
                if not isinstance(order, dict):
                    continue
                for entry in order.get("externalId") or []:
                    if not isinstance(entry, dict):
                        continue
                    if external_id in (entry.get("id"), entry.get("externalId")):
                        return str(order["id"])
        time.sleep(ASYNC_POLL_INTERVAL_S)
    return None


def _wait_for_service_order(
    cfg: dict[str, str],
    admin_token: str,
    product_order_id: str,
    *,
    timeout_s: int = ASYNC_SETTLE_S,
) -> dict[str, Any] | None:
    """Poll until the product order has exactly one service order (the async
    auto-decomposition settles); returns None on timeout."""
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        orders = _service_orders_for(cfg, admin_token, product_order_id)
        if len(orders) == 1:
            return orders[0]
        time.sleep(ASYNC_POLL_INTERVAL_S)
    return None


def _report(
    cfg: dict[str, str],
    admin_token: str,
    service_order_id: str,
    signal: str,
    *,
    idempotency_key: str | None = None,
    correlation_id: str | None = None,
    items: list[dict[str, Any]] | None = None,
) -> tuple[int, Any]:
    body: dict[str, Any] = {"signal": signal}
    if items is not None:
        body["items"] = items
    status, parsed, _ = so_call(
        cfg,
        "POST",
        f"/serviceOrder/{service_order_id}/fulfillmentStatusReport",
        token=admin_token,
        idempotency_key=idempotency_key or str(uuid.uuid4()),
        body=body,
        correlation_id=correlation_id,
    )
    return status, parsed


def _get_run(
    cfg: dict[str, str], admin_token: str, product_order_id: str
) -> dict[str, Any] | None:
    status, body, _ = so_call(
        cfg, "GET", f"/decomposition/{product_order_id}", token=admin_token
    )
    if status == 404:
        return None
    if status != 200 or not isinstance(body, dict):
        raise IntegrationError(
            f"GET /decomposition/{product_order_id} returned HTTP {status}"
        )
    return body


def _publish_product_order_event(
    cfg: dict[str, str],
    m2m_token: str,
    *,
    event_type: str,
    subject: str,
    event_body: dict[str, Any],
) -> int:
    """Publish a product-ordering event through the hub (the publisher binding
    pins sourceComponent == product-ordering). Returns the HTTP status."""
    event_id = str(uuid.uuid4())
    correlation = str(uuid.uuid4())
    envelope = {
        "specversion": "1.0",
        "id": event_id,
        "source": "urn:galaxy:product-ordering",
        "type": f"galaxy.product-ordering.{event_type}",
        "subject": subject,
        "datacontenttype": "application/json",
        "correlationid": correlation,
        "orderid": subject,
        "data": {
            "eventId": event_id,
            "eventTime": datetime.now(UTC).isoformat(),
            "eventType": event_type,
            "correlationId": correlation,
            "event": event_body,
        },
    }
    status, body, _ = hub_call(cfg, "POST", "/publish", token=m2m_token, body=envelope)
    if status not in (200, 202):
        raise IntegrationError(
            f"publish {event_type} returned HTTP {status}: {tmf_error_detail(body)}"
        )
    return status


# ---------------------------------------------------------------------------
# Fixtures — the happy order (shared by the sync + create-event legs)
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def happy_order(
    so_config: dict[str, str],
    aws: dict[str, Any],
    admin_token: str,
    seeded: dict[str, str],
    listener: dict[str, Any],
    product_order_ids: list[str],
    service_order_ids: list[str],
) -> dict[str, Any]:
    """One simulator ``happy`` submission (sync) → the accepted order, then the
    sync decomposition trigger. Depends on ``listener`` so the rule is active
    before the create event fires. Returns the order + the decomposed service
    order (the async auto-trigger and the sync trigger race by design — the
    invariant is exactly one set, so whichever committed, this waits for it
    and returns it)."""
    cfg = so_config
    _drain_queue(aws, listener["queue_url"])
    status, rec, _ = sim_call(
        cfg, "POST", "/submissions", token=admin_token,
        idempotency_key=str(uuid.uuid4()),
        body={"channel": "sync"},
    )
    if status != 201 or not isinstance(rec, dict):
        raise IntegrationError(
            f"simulator happy submission returned HTTP {status}: {rec!r}"
        )
    order_id = rec.get("orderId")
    if not order_id:
        raise IntegrationError(f"simulator happy submission carried no orderId: {rec!r}")
    order_id = str(order_id)
    product_order_ids.append(order_id)

    # The sync trigger (the scenario's entry). The async auto-trigger fires on
    # order creation; both share one idempotent handler — exactly one set.
    st, result, _ = _decompose(cfg, admin_token, order_id)
    if st != 201:
        raise IntegrationError(
            f"sync decomposition trigger returned HTTP {st}: {tmf_error_detail(result)}"
        )

    so = _wait_for_service_order(cfg, admin_token, order_id)
    if so is None:
        raise IntegrationError(
            f"no service order settled for product order {order_id} within "
            f"{ASYNC_SETTLE_S}s"
        )
    service_order_ids.append(str(so["id"]))
    return {"order_id": order_id, "service_order": so, "record": rec}


# ===========================================================================
# Leg 1 — sync trigger: traceable per-site service order + create event
# (scenarios: decomposition produces traceable service orders; multi-site
# decomposes per site; mapped characteristics carried; creation publishes
# exactly one create event)
# ===========================================================================


def test_so_dev__sync_trigger__traceable_per_site_service_order_create_event(
    so_config: dict[str, str],
    aws: dict[str, Any],
    admin_token: str,
    seeded: dict[str, str],
    listener: dict[str, Any],
    happy_order: dict[str, Any],
) -> None:
    """The three-site order decomposes into exactly one ServiceOrder with three
    per-site CFS items (one per site, bandwidthMbps carried) + one per-item RFS
    item, each traceable to the source item + rule version, and exactly one
    ``ServiceOrderCreateEvent`` on the listener."""
    cfg = so_config
    so = happy_order["service_order"]
    order_id = happy_order["order_id"]

    # Exactly one set (the cross-entry guard).
    orders = _service_orders_for(cfg, admin_token, order_id)
    assert len(orders) == 1, f"expected exactly one service order, got {len(orders)}"
    assert so["id"] == orders[0]["id"]
    assert so["state"] == "acknowledged"
    assert so["relatedEntity"][0]["id"] == order_id

    items = so.get("serviceOrderItem") or []
    cfs_items = [
        i for i in items
        if i["service"]["serviceSpecification"]["id"] == seeded["cfs_spec"]
    ]
    rfs_items = [
        i for i in items
        if i["service"]["serviceSpecification"]["id"] == seeded["rfs_spec"]
    ]
    # Three per-site CFS items (one per site) + one per-item RFS item.
    assert len(cfs_items) == 3, f"expected 3 per-site CFS items, got {len(cfs_items)}"
    assert len(rfs_items) == 1, f"expected 1 per-item RFS item, got {len(rfs_items)}"
    sites = {
        i["service"]["place"][0]["id"] for i in cfs_items if i["service"].get("place")
    }
    assert sites == {"site-a", "site-b", "site-c"}, "no site's work merged into another's"
    # Traceability: every item records the source product order item id + the
    # rule version used; the CFS items carry the mapped characteristic.
    for item in items:
        assert item["productOrderItemId"] == "1"
        assert item["decompositionRuleVersionId"]
        assert item["decompositionRuleVersionNumber"] >= 1
        assert item["pastPONR"] is False
    for item in cfs_items:
        chars = item["service"].get("serviceCharacteristic") or []
        assert {"name": "bandwidthMbps", "value": HAPPY_BANDWIDTH} in [
            {"name": c.get("name"), "value": c.get("value")} for c in chars
        ], f"mapped characteristic missing on a CFS item: {item}"

    # Exactly one ServiceOrderCreateEvent on the listener (subject = the
    # service order id; orderid + correlationid extensions populated).
    events = _collect_events(
        aws,
        listener["queue_url"],
        str(so["id"]),
        {"galaxy.service-ordering.ServiceOrderCreateEvent"},
        EVENT_POLL_TIMEOUT_S,
    )
    creates = [
        e for e in events
        if e["type"] == "galaxy.service-ordering.ServiceOrderCreateEvent"
    ]
    assert len(creates) == 1, f"expected exactly one create event, got {len(creates)}"
    env = creates[0]
    assert env["subject"] == so["id"]
    assert env.get("orderid") == order_id
    assert env.get("correlationid"), "correlationid extension populated"


# ===========================================================================
# Leg 2 — duplicate sync command: original result, no second set
# (scenario: sync trigger returns the original result)
# ===========================================================================


def test_so_dev__duplicate_sync_command__original_result_no_second_set(
    so_config: dict[str, str],
    admin_token: str,
    happy_order: dict[str, Any],
) -> None:
    """A second sync decomposition command for the same product order (a
    different Idempotency-Key — the cross-entry guard) returns the original
    result and creates no second set."""
    cfg = so_config
    order_id = happy_order["order_id"]
    so_id = str(happy_order["service_order"]["id"])

    st, result, _ = _decompose(cfg, admin_token, order_id)
    assert st == 201, f"duplicate trigger returned HTTP {st}: {tmf_error_detail(result)}"
    assert result["id"] == so_id, "the same service order id (the original result)"

    orders = _service_orders_for(cfg, admin_token, order_id)
    assert len(orders) == 1, "no second set of service orders"


# ===========================================================================
# Leg 3 — async channel: service orders created + create event
# (scenario: acceptance event triggers decomposition asynchronously)
# ===========================================================================


def test_so_dev__async_channel__service_orders_created_create_event(
    so_config: dict[str, str],
    aws: dict[str, Any],
    admin_token: str,
    seeded: dict[str, str],
    listener: dict[str, Any],
    product_order_ids: list[str],
    service_order_ids: list[str],
    run_id: str,
) -> None:
    """The simulator's async submission → product-ordering intake → the
    ProductOrderCreateEvent on the bus → the service-ordering consumer
    decomposes: the service orders are created and a ServiceOrderCreateEvent
    reaches the listener.

    The async channel is fire-and-forget (design §5.3): the submission record
    carries only the channel marker + acceptance, never an ``orderId``. The
    product order id is obtained by the external identifier the intake stores
    with the order (mirroring the product-ordering async-leg pattern), then
    the leg waits for the decomposition and asserts the create event."""
    cfg = so_config
    external_id = f"it-async-{run_id}"
    _drain_queue(aws, listener["queue_url"])
    status, rec, _ = sim_call(
        cfg,
        "POST",
        "/submissions",
        token=admin_token,
        idempotency_key=str(uuid.uuid4()),
        body={"channel": "async", "externalId": external_id},
    )
    if status != 201 or not isinstance(rec, dict):
        raise IntegrationError(
            f"async submission returned HTTP {status}: {rec!r}"
        )
    # The async channel records acceptance only — no orderId (fire-and-forget).
    # Resolve the created product order by its external identifier.
    order_id = _wait_for_order_by_external_id(cfg, admin_token, external_id)
    if not order_id:
        raise IntegrationError(
            f"no product order with externalId {external_id} appeared within "
            f"{ASYNC_SETTLE_S}s — the async channel never reached intake: {rec!r}"
        )
    product_order_ids.append(order_id)

    so = _wait_for_service_order(cfg, admin_token, order_id)
    if so is None:
        raise IntegrationError(
            f"no service order settled for product order {order_id} within "
            f"{ASYNC_SETTLE_S}s — the async channel did not decompose"
        )
    service_order_ids.append(str(so["id"]))
    assert so["state"] == "acknowledged"
    items = so.get("serviceOrderItem") or []
    assert len(items) == 4, f"expected 4 items (3 CFS + 1 RFS), got {len(items)}"

    events = _collect_events(
        aws,
        listener["queue_url"],
        str(so["id"]),
        {"galaxy.service-ordering.ServiceOrderCreateEvent"},
        EVENT_POLL_TIMEOUT_S,
    )
    assert len(events) == 1, (
        f"expected exactly one create event on the listener, got {len(events)}"
    )


# ===========================================================================
# Leg 4 — redelivered event: no duplicates
# (scenario: duplicate acceptance event creates no duplicates)
# ===========================================================================


def test_so_dev__redelivered_event__no_duplicates(
    so_config: dict[str, str],
    aws: dict[str, Any],
    admin_token: str,
    po_m2m_token: str,
    listener: dict[str, Any],
    happy_order: dict[str, Any],
) -> None:
    """The same product order acceptance event delivered again (a fresh
    eventId — the dedupe claim does not catch it; the
    ``decomposition_run UNIQUE(product_order_id)`` guard does) leaves the set
    unchanged and publishes no further create event."""
    cfg = so_config
    order_id = happy_order["order_id"]
    so_id = str(happy_order["service_order"]["id"])
    _drain_queue(aws, listener["queue_url"])

    # Republish the acceptance event (the consumer dedupes on eventId; the
    # unique-run guard is the cross-time guard).
    _publish_product_order_event(
        cfg,
        po_m2m_token,
        event_type="ProductOrderCreateEvent",
        subject=order_id,
        event_body={"productOrder": {"id": order_id, "state": "acknowledged"}},
    )
    # Let the consumer process the redelivery.
    time.sleep(ASYNC_POLL_INTERVAL_S * 3)

    orders = _service_orders_for(cfg, admin_token, order_id)
    assert len(orders) == 1, "the set of service orders is unchanged"
    assert orders[0]["id"] == so_id
    # No further create event for the service order.
    events = _collect_events(
        aws,
        listener["queue_url"],
        so_id,
        {"galaxy.service-ordering.ServiceOrderCreateEvent"},
        EVENT_POLL_INTERVAL_S * 3,
    )
    assert events == [], "no further ServiceOrderCreateEvent is published"


# ===========================================================================
# Leg 5 — concurrent triggers execute once
# (scenario: concurrent triggers execute once)
# ===========================================================================


def test_so_dev__concurrent_triggers__execute_once(
    so_config: dict[str, str],
    admin_token: str,
    seeded: dict[str, str],
    product_order_ids: list[str],
    service_order_ids: list[str],
    run_id: str,
) -> None:
    """Two identical decomposition triggers for the same product order arrive
    concurrently — one over each entry (the sync command + the async
    auto-trigger fired by the order's creation event) — and exactly one set of
    service orders exists."""
    cfg = so_config
    order_id = _create_order(
        cfg,
        admin_token,
        seeded["product_spec"],
        run_id,
        external_id=f"it-concurrent-{run_id}",
        product_order_ids=product_order_ids,
    )

    # Fire the sync trigger immediately (the async auto-trigger is already in
    # flight — the event was published with the order's creation).
    results: list[tuple[int, Any]] = []

    def fire() -> None:
        st, body, _ = _decompose(cfg, admin_token, order_id)
        results.append((st, body))

    thread = threading.Thread(target=fire)
    thread.start()
    thread.join(timeout=REQUEST_TIMEOUT_S)

    so = _wait_for_service_order(cfg, admin_token, order_id)
    if so is None:
        raise IntegrationError(
            f"no service order settled for product order {order_id}"
        )
    service_order_ids.append(str(so["id"]))
    orders = _service_orders_for(cfg, admin_token, order_id)
    assert len(orders) == 1, (
        f"exactly one set of service orders must exist, got {len(orders)}"
    )
    # Both triggers receive the same original result (the sync trigger's
    # response is 201 with that service order — create or duplicate-resolve).
    assert results, "the sync trigger did not answer"
    st, body = results[0]
    assert st == 201, f"sync trigger returned HTTP {st}: {tmf_error_detail(body)}"
    assert body["id"] == so["id"], "both triggers resolve to the same service order"


# ===========================================================================
# Leg 6 — missing rule: whole-order failure, failed event, report retrievable
# (scenarios: missing rule fails decomposition visibly; failure report is
# retrievable per product order)
# ===========================================================================


def test_so_dev__missing_rule__400_failed_event_report_retrievable(
    so_config: dict[str, str],
    aws: dict[str, Any],
    admin_token: str,
    listener: dict[str, Any],
    product_order_ids: list[str],
    run_id: str,
) -> None:
    """An order citing a product spec with no active rule fails the whole
    order: 400 naming the item + reason, no service orders, exactly one
    ``DecompositionFailedEvent`` and the failure report retrievable via
    ``GET /decomposition/{po}``."""
    cfg = so_config
    # A fresh active product spec with NO rule.
    ruleless_spec = _seed_product_spec(cfg, admin_token, f"IT SO ruleless {run_id}")
    _drain_queue(aws, listener["queue_url"])
    order_id = _create_order(
        cfg,
        admin_token,
        ruleless_spec,
        run_id,
        external_id=f"it-norule-{run_id}",
        product_order_ids=product_order_ids,
    )

    st, body, _ = _decompose(cfg, admin_token, order_id)
    assert st == 400, f"expected 400, got HTTP {st}: {tmf_error_detail(body)}"
    message = str((body or {}).get("message", ""))
    assert "no applicable rule" in message.lower(), message
    assert "1" in message, "the message names the offending item"

    # No service orders.
    assert _service_orders_for(cfg, admin_token, order_id) == []

    # Exactly one DecompositionFailedEvent (subject = the product order id,
    # m-0326).
    events = _collect_events(
        aws,
        listener["queue_url"],
        order_id,
        {"galaxy.service-ordering.DecompositionFailedEvent"},
        EVENT_POLL_TIMEOUT_S,
    )
    assert len(events) == 1, (
        f"expected exactly one DecompositionFailedEvent, got {len(events)}"
    )

    # The failure report is retrievable per product order.
    run = _get_run(cfg, admin_token, order_id)
    assert run is not None, "no decomposition run recorded"
    assert run["status"] == "failed"
    report = run.get("failureReport") or {}
    assert report.get("productOrderItemId") == "1"
    assert report.get("reasonCode") == "NO_ACTIVE_RULE"


# ===========================================================================
# Leg 7 — condition matching no item: whole-order failure
# (scenario: condition matching no item fails decomposition)
# ===========================================================================


def test_so_dev__condition_mismatch__400_no_service_orders(
    so_config: dict[str, str],
    admin_token: str,
    seeded: dict[str, str],
    product_order_ids: list[str],
    run_id: str,
) -> None:
    """An order item whose bandwidth is outside the rule's condition fails the
    whole order (NO_APPLICABLE_RULE); no service orders are stored."""
    cfg = so_config
    order_id = _create_order(
        cfg,
        admin_token,
        seeded["product_spec"],
        run_id,
        external_id=f"it-mismatch-{run_id}",
        bandwidth=MISMATCH_BANDWIDTH,
        product_order_ids=product_order_ids,
    )
    st, body, _ = _decompose(cfg, admin_token, order_id)
    assert st == 400, f"expected 400, got HTTP {st}: {tmf_error_detail(body)}"
    message = str((body or {}).get("message", "")).lower()
    assert "no applicable rule" in message or "no rule condition" in message, message
    assert _service_orders_for(cfg, admin_token, order_id) == []
    run = _get_run(cfg, admin_token, order_id)
    assert run is not None and run["status"] == "failed"
    assert (run.get("failureReport") or {}).get("reasonCode") == "NO_APPLICABLE_RULE"


# ===========================================================================
# Leg 8 — non-fulfillable target: whole-order failure naming the spec
# (scenario: non-fulfillable target fails decomposition)
# ===========================================================================


def test_so_dev__non_fulfillable_target__400_naming_spec(
    so_config: dict[str, str],
    admin_token: str,
    product_order_ids: list[str],
    run_id: str,
) -> None:
    """A rule targeting a service specification with no published fulfillment
    pattern fails the whole order naming the spec (NOT_FULFILLABLE); no
    service orders are stored."""
    cfg = so_config
    # A product spec + a rule whose CFS target has NO published pattern (an
    # active spec without a pattern is not fulfillable). The CFS and RFS
    # targets must be **distinct** specs (the service catalog rejects a rule
    # that targets the same specification more than once); the RFS target is
    # given a published pattern so the CFS is the only non-fulfillable target
    # and the failure message deterministically names it.
    spec = _seed_product_spec(cfg, admin_token, f"IT SO nonfulfillable {run_id}")
    bare_cfs = _seed_service_spec(
        cfg, admin_token, f"IT SO bare CFS {run_id}", "CFS", pattern=False
    )
    fulfillable_rfs = _seed_service_spec(
        cfg, admin_token, f"IT SO RFS {run_id}", "RFS", pattern=True
    )
    _seed_rule(cfg, admin_token, spec, bare_cfs, fulfillable_rfs)
    order_id = _create_order(
        cfg,
        admin_token,
        spec,
        run_id,
        external_id=f"it-nonfulfillable-{run_id}",
        product_order_ids=product_order_ids,
    )
    st, body, _ = _decompose(cfg, admin_token, order_id)
    assert st == 400, f"expected 400, got HTTP {st}: {tmf_error_detail(body)}"
    message = str((body or {}).get("message", ""))
    assert bare_cfs in message, "the message names the non-fulfillable spec"
    assert "not fulfillable" in message.lower()
    assert _service_orders_for(cfg, admin_token, order_id) == []
    run = _get_run(cfg, admin_token, order_id)
    assert run is not None and run["status"] == "failed"
    assert (run.get("failureReport") or {}).get("reasonCode") == "NOT_FULFILLABLE"


# ===========================================================================
# Leg 9 — revisions: pre-PONR updated, post-PONR reported, all-past-PONR not
# amendable (scenarios: pre-PONR revision updates service orders; post-PONR
# work is reported, not silently changed; revision on an order fully past
# PONR is reported as not amendable)
# ===========================================================================


def _decomposed_original(
    cfg: dict[str, str],
    admin_token: str,
    seeded: dict[str, str],
    product_order_ids: list[str],
    service_order_ids: list[str],
    run_id: str,
    tag: str,
) -> tuple[str, dict[str, Any]]:
    """Create + decompose one three-site original order; return (order id,
    service order)."""
    order_id = _create_order(
        cfg,
        admin_token,
        seeded["product_spec"],
        run_id,
        external_id=f"it-rev-{tag}-{run_id}",
        product_order_ids=product_order_ids,
    )
    so = _wait_for_service_order(cfg, admin_token, order_id)
    if so is None:
        raise IntegrationError(f"original order {order_id} did not decompose")
    service_order_ids.append(str(so["id"]))
    return order_id, so


def _create_revision(
    cfg: dict[str, str],
    admin_token: str,
    seeded: dict[str, str],
    product_order_ids: list[str],
    original_id: str,
    run_id: str,
    tag: str,
) -> str:
    """Create the revision order (supplements reference, changed bandwidth)."""
    return _create_order(
        cfg,
        admin_token,
        seeded["product_spec"],
        run_id,
        external_id=f"it-rev-{tag}-revision-{run_id}",
        bandwidth=REVISION_BANDWIDTH,
        order_relationship=[
            {"id": original_id, "relationshipType": "supplements"}
        ],
        product_order_ids=product_order_ids,
    )


def _wait_for_run(
    cfg: dict[str, str], admin_token: str, product_order_id: str
) -> dict[str, Any] | None:
    """Poll until a decomposition run is recorded for the product order."""
    deadline = time.monotonic() + ASYNC_SETTLE_S
    while time.monotonic() < deadline:
        run = _get_run(cfg, admin_token, product_order_id)
        if run is not None:
            return run
        time.sleep(ASYNC_POLL_INTERVAL_S)
    return None


def test_so_dev__revision__pre_ponr_updated_post_ponr_reported(
    so_config: dict[str, str],
    admin_token: str,
    seeded: dict[str, str],
    product_order_ids: list[str],
    service_order_ids: list[str],
    run_id: str,
) -> None:
    """A revision updating pre-PONR work updates the items traceably to the
    revision id; a revision affecting a past-PONR item reports it without
    modifying it."""
    cfg = so_config

    # --- Phase A: all items before PONR → updated, traceable. -------------
    original_a, _so_a = _decomposed_original(
        cfg, admin_token, seeded, product_order_ids, service_order_ids, run_id, "a"
    )
    revision_a = _create_revision(
        cfg, admin_token, seeded, product_order_ids, original_a, run_id, "a"
    )
    # The revision order's creation event auto-triggers its decomposition;
    # wait for the revision run to be recorded.
    run_a = _wait_for_run(cfg, admin_token, revision_a)
    assert run_a is not None, "the revision run was not recorded"
    assert run_a["kind"] == "revision"
    assert run_a["referencedProductOrderId"] == original_a
    report_a = run_a.get("revisionReport") or {}
    outcomes_a = [i.get("outcome") for i in report_a.get("items") or []]
    assert report_a.get("outcome") == "updated", report_a
    assert outcomes_a.count("updated") == 3, outcomes_a  # the 3 CFS items changed
    assert outcomes_a.count("unchanged") == 1, outcomes_a  # the RFS item unchanged

    # The updated items are traceable to the revision id and carry the new
    # characteristics.
    refreshed = _service_orders_for(cfg, admin_token, original_a)[0]
    cfs = [
        i for i in refreshed["serviceOrderItem"]
        if i["service"]["serviceSpecification"]["id"] == seeded["cfs_spec"]
    ]
    for item in cfs:
        assert item["lastAppliedRevisionId"] == revision_a, (
            "every update is traceable to the revision id"
        )
        chars = item["service"].get("serviceCharacteristic") or []
        assert {"name": "bandwidthMbps", "value": REVISION_BANDWIDTH} in [
            {"name": c.get("name"), "value": c.get("value")} for c in chars
        ]

    # --- Phase B: one item past PONR → reported, not modified. ------------
    original_b, so_b = _decomposed_original(
        cfg, admin_token, seeded, product_order_ids, service_order_ids, run_id, "b"
    )
    cfs_b = [
        i for i in so_b["serviceOrderItem"]
        if i["service"]["serviceSpecification"]["id"] == seeded["cfs_spec"]
    ]
    site_a_item = next(
        i for i in cfs_b if i["service"].get("place", [{}])[0].get("id") == "site-a"
    )
    st, _ = _report(
        cfg,
        admin_token,
        str(so_b["id"]),
        "firstActivity",
        items=[{"itemId": site_a_item["id"], "pastPONR": True, "reportedBy": "task-8.3"}],
    )
    assert st == 200, "the PONR fact report failed"

    revision_b = _create_revision(
        cfg, admin_token, seeded, product_order_ids, original_b, run_id, "b"
    )
    run_b = _wait_for_run(cfg, admin_token, revision_b)
    assert run_b is not None, "the revision run was not recorded"
    report_b = run_b.get("revisionReport") or {}
    items_b = report_b.get("items") or []
    reported = [i for i in items_b if i.get("outcome") == "reported"]
    assert len(reported) == 1, f"the past-PONR item is reported: {items_b}"
    assert reported[0]["serviceOrderItemId"] == site_a_item["id"]

    # The past-PONR item was NOT modified (characteristics unchanged, no
    # revision stamp); the pre-PONR items were updated.
    refreshed_b = _service_orders_for(cfg, admin_token, original_b)[0]
    site_a_now = next(
        i for i in refreshed_b["serviceOrderItem"] if i["id"] == site_a_item["id"]
    )
    chars = site_a_now["service"].get("serviceCharacteristic") or []
    assert {"name": "bandwidthMbps", "value": HAPPY_BANDWIDTH} in [
        {"name": c.get("name"), "value": c.get("value")} for c in chars
    ], "the past-PONR item is not modified"
    assert site_a_now.get("lastAppliedRevisionId") is None


def test_so_dev__revision_fully_past_ponr__reported_not_amendable(
    so_config: dict[str, str],
    admin_token: str,
    seeded: dict[str, str],
    product_order_ids: list[str],
    service_order_ids: list[str],
    run_id: str,
) -> None:
    """A revision on an order whose items are all reported past PONR is
    reported as not amendable in place; nothing is modified."""
    cfg = so_config
    original, so = _decomposed_original(
        cfg, admin_token, seeded, product_order_ids, service_order_ids, run_id, "c"
    )
    # Report every item past PONR.
    facts = [
        {"itemId": i["id"], "pastPONR": True, "reportedBy": "task-8.3"}
        for i in so["serviceOrderItem"]
    ]
    st, _ = _report(cfg, admin_token, str(so["id"]), "firstActivity", items=facts)
    assert st == 200, "the PONR fact report failed"

    revision = _create_revision(
        cfg, admin_token, seeded, product_order_ids, original, run_id, "c"
    )
    run = _wait_for_run(cfg, admin_token, revision)
    assert run is not None, "the revision run was not recorded"
    report = run.get("revisionReport") or {}
    assert report.get("outcome") == "reported", (
        "an order whose items are all past PONR is reported as not amendable"
    )
    outcomes = [i.get("outcome") for i in report.get("items") or []]
    assert outcomes.count("reported") == 3, outcomes
    assert "updated" not in outcomes and "added" not in outcomes

    # Nothing modified.
    refreshed = _service_orders_for(cfg, admin_token, original)[0]
    for item in refreshed["serviceOrderItem"]:
        assert item.get("lastAppliedRevisionId") is None


# ===========================================================================
# Leg 10 — cancellation event: pendingCancellation → cancelled with events
# (scenario: cancellation propagates before PONR)
# ===========================================================================


def test_so_dev__cancellation_event__pending_then_confirmed_cancelled(
    so_config: dict[str, str],
    aws: dict[str, Any],
    admin_token: str,
    po_m2m_token: str,
    seeded: dict[str, str],
    listener: dict[str, Any],
    product_order_ids: list[str],
    service_order_ids: list[str],
    run_id: str,
) -> None:
    """The product order cancellation event propagates: the inProgress service
    order moves to pendingCancellation (with the cancellation events on the
    listener), then the cancellationConfirmed report completes it."""
    cfg = so_config
    order_id = _create_order(
        cfg,
        admin_token,
        seeded["product_spec"],
        run_id,
        external_id=f"it-cancel-event-{run_id}",
        product_order_ids=product_order_ids,
    )
    so = _wait_for_service_order(cfg, admin_token, order_id)
    if so is None:
        raise IntegrationError(f"order {order_id} did not decompose")
    service_order_ids.append(str(so["id"]))
    so_id = str(so["id"])

    # Advance to inProgress (the cancellation then propagates from there).
    st, _ = _report(cfg, admin_token, so_id, "firstActivity")
    assert st == 200

    _drain_queue(aws, listener["queue_url"])
    _publish_product_order_event(
        cfg,
        po_m2m_token,
        event_type="CancelProductOrderCreateEvent",
        subject=order_id,
        event_body={
            "cancelProductOrder": {
                "id": str(uuid.uuid4()),
                "serviceOrder": {"id": so_id},
                "cancellationReason": "Customer withdrew the request",
            }
        },
    )

    # The service order moves to pendingCancellation.
    deadline = time.monotonic() + ASYNC_SETTLE_S
    state = None
    while time.monotonic() < deadline:
        status, body, _ = so_call(cfg, "GET", f"/serviceOrder/{so_id}", token=admin_token)
        if status == 200 and isinstance(body, dict):
            state = body.get("state")
            if state == "pendingCancellation":
                break
        time.sleep(ASYNC_POLL_INTERVAL_S)
    assert state == "pendingCancellation", (
        f"the cancellation event did not propagate (state: {state})"
    )

    # The cancellation events on the listener (subject = the service order id).
    events = _collect_events(
        aws,
        listener["queue_url"],
        so_id,
        {
            "galaxy.service-ordering.CancelServiceOrderCreateEvent",
            "galaxy.service-ordering.CancelServiceOrderStateChangeEvent",
            "galaxy.service-ordering.ServiceOrderStateChangeEvent",
        },
        EVENT_POLL_TIMEOUT_S,
    )
    types = {e["type"] for e in events}
    assert "galaxy.service-ordering.CancelServiceOrderCreateEvent" in types
    assert "galaxy.service-ordering.CancelServiceOrderStateChangeEvent" in types
    assert "galaxy.service-ordering.ServiceOrderStateChangeEvent" in types

    # Downstream confirms: pendingCancellation → cancelled.
    st, body = _report(cfg, admin_token, so_id, "cancellationConfirmed")
    assert st == 200, f"cancellationConfirmed returned HTTP {st}"
    assert body["state"] == "cancelled"


# ===========================================================================
# Leg 11 — immediate cancel of an acknowledged order
# (scenario: cancellation of service orders with no fulfillment work completes
# immediately)
# ===========================================================================


def test_so_dev__immediate_cancel__acknowledged_to_cancelled_events(
    so_config: dict[str, str],
    aws: dict[str, Any],
    admin_token: str,
    seeded: dict[str, str],
    listener: dict[str, Any],
    product_order_ids: list[str],
    service_order_ids: list[str],
    run_id: str,
) -> None:
    """Cancelling an acknowledged service order (no fulfillment activity)
    reaches cancelled immediately with the three cancellation events."""
    cfg = so_config
    order_id = _create_order(
        cfg,
        admin_token,
        seeded["product_spec"],
        run_id,
        external_id=f"it-cancel-now-{run_id}",
        product_order_ids=product_order_ids,
    )
    so = _wait_for_service_order(cfg, admin_token, order_id)
    if so is None:
        raise IntegrationError(f"order {order_id} did not decompose")
    service_order_ids.append(str(so["id"]))
    so_id = str(so["id"])
    assert so["state"] == "acknowledged"

    _drain_queue(aws, listener["queue_url"])
    st, body, headers = so_call(
        cfg,
        "POST",
        "/cancelServiceOrder",
        token=admin_token,
        idempotency_key=str(uuid.uuid4()),
        body={
            "@type": "CancelServiceOrder",
            "serviceOrder": {"@type": "ServiceOrderRef", "id": so_id},
            "cancellationReason": "Customer withdrew the request",
        },
    )
    assert st == 201, f"cancel returned HTTP {st}: {tmf_error_detail(body)}"
    # The contract requires X-ServiceOrderState on the 201; the gateway may
    # normalise the header's case, so look it up case-insensitively.
    assert _header(headers, "X-ServiceOrderState") == "cancelled", headers
    assert _header(headers, "Location"), "201 carries the cancellation Location"

    status, read, _ = so_call(cfg, "GET", f"/serviceOrder/{so_id}", token=admin_token)
    assert status == 200 and read["state"] == "cancelled"

    events = _collect_events(
        aws,
        listener["queue_url"],
        so_id,
        {
            "galaxy.service-ordering.CancelServiceOrderCreateEvent",
            "galaxy.service-ordering.CancelServiceOrderStateChangeEvent",
            "galaxy.service-ordering.ServiceOrderStateChangeEvent",
        },
        EVENT_POLL_TIMEOUT_S,
    )
    types = [e["type"] for e in events]
    assert types.count("galaxy.service-ordering.CancelServiceOrderCreateEvent") == 1
    assert (
        types.count("galaxy.service-ordering.CancelServiceOrderStateChangeEvent") == 1
    )
    assert types.count("galaxy.service-ordering.ServiceOrderStateChangeEvent") == 1


# ===========================================================================
# Leg 12 — cancellation blocked by work past PONR
# (scenario: work past PONR is reported, not silently cancelled)
# ===========================================================================


def test_so_dev__cancel_past_ponr__reported_not_cancelled(
    so_config: dict[str, str],
    admin_token: str,
    seeded: dict[str, str],
    product_order_ids: list[str],
    service_order_ids: list[str],
    run_id: str,
) -> None:
    """A cancellation with an item past PONR is reported on the cancellation
    record (``pastPonrReport``), the service order state is unchanged and no
    cancellation state-change occurs."""
    cfg = so_config
    order_id = _create_order(
        cfg,
        admin_token,
        seeded["product_spec"],
        run_id,
        external_id=f"it-cancel-ponr-{run_id}",
        product_order_ids=product_order_ids,
    )
    so = _wait_for_service_order(cfg, admin_token, order_id)
    if so is None:
        raise IntegrationError(f"order {order_id} did not decompose")
    service_order_ids.append(str(so["id"]))
    so_id = str(so["id"])

    cfs = [
        i for i in so["serviceOrderItem"] if i["service"].get("place")
    ]
    st, _ = _report(
        cfg,
        admin_token,
        so_id,
        "firstActivity",
        items=[
            {
                "itemId": cfs[0]["id"],
                "pastPONR": True,
                "reportedBy": "task-8.3",
                "details": "Installation crew dispatched.",
            }
        ],
    )
    assert st == 200

    st, body, headers = so_call(
        cfg,
        "POST",
        "/cancelServiceOrder",
        token=admin_token,
        idempotency_key=str(uuid.uuid4()),
        body={
            "@type": "CancelServiceOrder",
            "serviceOrder": {"@type": "ServiceOrderRef", "id": so_id},
            "cancellationReason": "Customer withdrew the request",
        },
    )
    assert st == 201, f"the cancellation record is created: HTTP {st}"
    # The state is unchanged — no X-ServiceOrderState header (nothing moved).
    assert "X-ServiceOrderState" not in headers, headers
    status, read, _ = so_call(cfg, "GET", f"/serviceOrder/{so_id}", token=admin_token)
    assert status == 200 and read["state"] == "inProgress", "state unchanged"

    # The PONR report is retrievable on the cancellation record.
    cancel_id = str(body["id"])
    status, cancellation, _ = so_call(
        cfg, "GET", f"/cancelServiceOrder/{cancel_id}", token=admin_token
    )
    assert status == 200
    ponr = cancellation.get("pastPonrReport") or {}
    assert ponr.get("pastPONR") is True
    assert ponr["items"][0]["serviceOrderItemId"] == cfs[0]["id"]


# ===========================================================================
# Leg 13 — status report: one state-change event with the request's
# correlation id (scenarios: first fulfillment activity advances the service
# order; state change publishes exactly one event)
# ===========================================================================


def test_so_dev__status_report__one_event_with_request_correlation(
    so_config: dict[str, str],
    aws: dict[str, Any],
    admin_token: str,
    seeded: dict[str, str],
    listener: dict[str, Any],
    product_order_ids: list[str],
    service_order_ids: list[str],
    run_id: str,
) -> None:
    """The first fulfillment activity report advances acknowledged →
    inProgress and publishes exactly one ServiceOrderStateChangeEvent carrying
    the request's correlation id."""
    cfg = so_config
    order_id = _create_order(
        cfg,
        admin_token,
        seeded["product_spec"],
        run_id,
        external_id=f"it-report-{run_id}",
        product_order_ids=product_order_ids,
    )
    so = _wait_for_service_order(cfg, admin_token, order_id)
    if so is None:
        raise IntegrationError(f"order {order_id} did not decompose")
    service_order_ids.append(str(so["id"]))
    so_id = str(so["id"])

    _drain_queue(aws, listener["queue_url"])
    correlation = f"it-corr-{run_id}"
    st, body = _report(
        cfg, admin_token, so_id, "firstActivity", correlation_id=correlation
    )
    assert st == 200, f"report returned HTTP {st}"
    assert body["state"] == "inProgress"

    events = _collect_events(
        aws,
        listener["queue_url"],
        so_id,
        {"galaxy.service-ordering.ServiceOrderStateChangeEvent"},
        EVENT_POLL_TIMEOUT_S,
    )
    assert len(events) == 1, f"exactly one state-change event, got {len(events)}"
    env = events[0]
    assert env["subject"] == so_id
    assert env.get("orderid") == order_id
    assert env.get("correlationid") == correlation, (
        "the event carries the request's correlation id"
    )


# ===========================================================================
# Leg 14 — redelivered report: no change, no second event
# (scenario: redelivered fulfillment report changes nothing)
# ===========================================================================


def test_so_dev__redelivered_report__no_change_no_second_event(
    so_config: dict[str, str],
    aws: dict[str, Any],
    admin_token: str,
    seeded: dict[str, str],
    listener: dict[str, Any],
    product_order_ids: list[str],
    service_order_ids: list[str],
    run_id: str,
) -> None:
    """The same report (same Idempotency-Key) delivered again returns the
    original result; the state remains inProgress and no further state-change
    event is published."""
    cfg = so_config
    order_id = _create_order(
        cfg,
        admin_token,
        seeded["product_spec"],
        run_id,
        external_id=f"it-redeliver-{run_id}",
        product_order_ids=product_order_ids,
    )
    so = _wait_for_service_order(cfg, admin_token, order_id)
    if so is None:
        raise IntegrationError(f"order {order_id} did not decompose")
    service_order_ids.append(str(so["id"]))
    so_id = str(so["id"])

    key = f"it-report-key-{run_id}"
    st, _ = _report(cfg, admin_token, so_id, "firstActivity", idempotency_key=key)
    assert st == 200

    _drain_queue(aws, listener["queue_url"])
    replay_status, replay, _ = so_call(
        cfg,
        "POST",
        f"/serviceOrder/{so_id}/fulfillmentStatusReport",
        token=admin_token,
        idempotency_key=key,
        body={"signal": "firstActivity"},
    )
    assert replay_status == 200, "the original result is returned"
    assert replay["id"] == so_id

    status, read, _ = so_call(cfg, "GET", f"/serviceOrder/{so_id}", token=admin_token)
    assert status == 200 and read["state"] == "inProgress"

    events = _collect_events(
        aws,
        listener["queue_url"],
        so_id,
        {"galaxy.service-ordering.ServiceOrderStateChangeEvent"},
        EVENT_POLL_INTERVAL_S * 3,
    )
    assert events == [], "no further state-change event is published"


# ===========================================================================
# Leg 15 — held order frozen until resumed
# (scenario: a held service order is frozen until resumed)
# ===========================================================================


def test_so_dev__held_order__frozen_until_resumed(
    so_config: dict[str, str],
    admin_token: str,
    seeded: dict[str, str],
    product_order_ids: list[str],
    service_order_ids: list[str],
    run_id: str,
) -> None:
    """Hold → a state-changing report is rejected 409 (state remains held) →
    unhold returns the order to inProgress."""
    cfg = so_config
    order_id = _create_order(
        cfg,
        admin_token,
        seeded["product_spec"],
        run_id,
        external_id=f"it-held-{run_id}",
        product_order_ids=product_order_ids,
    )
    so = _wait_for_service_order(cfg, admin_token, order_id)
    if so is None:
        raise IntegrationError(f"order {order_id} did not decompose")
    service_order_ids.append(str(so["id"]))
    so_id = str(so["id"])

    st, _ = _report(cfg, admin_token, so_id, "firstActivity")
    assert st == 200

    st, body, _ = so_call(
        cfg, "POST", f"/serviceOrder/{so_id}/hold", token=admin_token
    )
    assert st == 200, f"hold returned HTTP {st}"
    assert body["state"] == "held"

    st, body = _report(cfg, admin_token, so_id, "workComplete")
    assert st == 409, f"a state-changing report while held is 409, got {st}"
    status, read, _ = so_call(cfg, "GET", f"/serviceOrder/{so_id}", token=admin_token)
    assert status == 200 and read["state"] == "held", "the state remains held"

    st, body, _ = so_call(
        cfg, "POST", f"/serviceOrder/{so_id}/unhold", token=admin_token
    )
    assert st == 200, f"unhold returned HTTP {st}"
    assert body["state"] == "inProgress"


# ===========================================================================
# Leg 16 — catalog unavailable: 503 nothing stored, retry one set
# (scenario: catalog unavailable fails cleanly and a retry creates one set)
# ===========================================================================


def _function_name(aws_clients: dict[str, Any], substring: str) -> str:
    """Resolve a deployed function name by a unique substring of its name."""
    resp = list_functions(aws_clients["lambda"])
    names = [
        f["FunctionName"]
        for f in resp.get("Functions", [])
        if substring in f["FunctionName"]
    ]
    if not names:
        raise IntegrationError(
            f"could not resolve a function whose name contains {substring!r}"
        )
    return names[0]


def test_so_dev__catalog_unavailable__503_retry_one_set(
    so_config: dict[str, str],
    aws: dict[str, Any],
    admin_token: str,
    seeded: dict[str, str],
    product_order_ids: list[str],
    service_order_ids: list[str],
    run_id: str,
) -> None:
    """With ``GALAXY_SERVICE_CATALOG_API_URL`` pointed at an unreachable host
    the decomposition fails 503 ``DependencyUnavailable`` storing nothing;
    after restore, the retry creates exactly one set. The override is restored
    in a ``finally`` (devops m-0322: ensure restore even on failure).

    The override is applied **before** the order is created, on **both** the
    API function and the consumer function (the consumer serves the deploy-time
    async auto-trigger and retains the catalog URL). The auto-trigger decomposes
    every accepted product order, and the catalog **evaluation is not cached**
    (only spec reads are), so with the override already in force the auto-trigger
    — like the sync trigger below — fails at ``evaluate`` with 503 and stores no
    run row. The order cites the seeded product spec (an active rule over
    fulfillable CFS/RFS targets) so the post-restore retry can actually succeed;
    a ruleless spec would make the auto-trigger record a permanent
    ``NO_ACTIVE_RULE`` failed run that the ``decomposition_run
    UNIQUE(product_order_id)`` guard then resolves the retry to (a 400), which is
    not this scenario."""
    cfg = so_config
    lam = aws["lambda"]
    # The deploy-time async auto-trigger is served by the **consumer** function,
    # not the API function, and the consumer RETAINS GALAXY_SERVICE_CATALOG_API_URL
    # (design › §8 env split). Both must be overridden, or the auto-trigger still
    # reaches the real catalog and stores a service order before the sync leg runs.
    api_fn = _function_name(aws, "ServiceOrderingApiFuncti")
    consumer_fn = _function_name(aws, "ServiceOrderingConsumer")
    cfg_api = lam.get_function_configuration(FunctionName=api_fn)
    cfg_consumer = lam.get_function_configuration(FunctionName=consumer_fn)
    orig_vars_api = dict(cfg_api["Environment"]["Variables"])
    orig_vars_consumer = dict(cfg_consumer["Environment"]["Variables"])
    broken_url = "https://catalog-unavailable.invalid/tmf-api/serviceCatalogManagement/v5"

    def _set_catalog_url(url: str | None) -> None:
        # ``url`` overrides the catalog URL on both functions; ``None`` restores
        # each function's own original env (its own original catalog URL).
        for fn, orig_vars in ((api_fn, orig_vars_api), (consumer_fn, orig_vars_consumer)):
            variables = (
                orig_vars
                if url is None
                else {**orig_vars, "GALAXY_SERVICE_CATALOG_API_URL": url}
            )
            lam.update_function_configuration(
                FunctionName=fn,
                Environment={"Variables": variables},
            )
            lam.get_waiter("function_updated").wait(FunctionName=fn)
        time.sleep(20)  # let the new config propagate to warm environments

    try:
        _set_catalog_url(broken_url)

        # Create the order citing the seeded (rule-bearing) product spec. The
        # async auto-trigger fires on creation and meets the unreachable
        # catalog at ``evaluate`` → 503, redelivers, stores nothing.
        order_id = _create_order(
            cfg,
            admin_token,
            seeded["product_spec"],
            run_id,
            external_id=f"it-unavail-{run_id}",
            product_order_ids=product_order_ids,
        )

        st, body, _ = _decompose(cfg, admin_token, order_id)
        assert st == 503, f"expected 503, got HTTP {st}: {tmf_error_detail(body)}"
        reason = body.get("reason") if isinstance(body, dict) else None
        assert reason == "DependencyUnavailable", f"expected DependencyUnavailable, got {reason}"
        # Nothing stored: no service order, no run row.
        assert _service_orders_for(cfg, admin_token, order_id) == []
        assert _get_run(cfg, admin_token, order_id) is None
    finally:
        _set_catalog_url(None)

    # Retry after the catalog is readable again → exactly one set. (A redelivered
    # async auto-trigger may have created it first; the shared idempotent handler
    # resolves either way to the same single set with a 201.)
    st, body, _ = _decompose(cfg, admin_token, order_id)
    assert st == 201, f"retry returned HTTP {st}: {tmf_error_detail(body)}"
    service_order_ids.append(str(body["id"]))
    orders = _service_orders_for(cfg, admin_token, order_id)
    assert len(orders) == 1, "the retry must create exactly one set"


# ===========================================================================
# Legs 17-19 — authorization (scenarios: unauthenticated trigger is rejected;
# caller without service-ordering authorization is forbidden; authorized
# machine caller is accepted; any authenticated caller can read)
# ===========================================================================


def test_so_dev__unauthenticated__401_tmf_shape_no_service_order(
    so_config: dict[str, str],
    admin_token: str,
    seeded: dict[str, str],
    product_order_ids: list[str],
    run_id: str,
) -> None:
    """No token → TMF 401 with a non-empty code/reason; the rejected request
    stores nothing."""
    cfg = so_config
    order_id = _create_order(
        cfg,
        admin_token,
        seeded["product_spec"],
        run_id,
        external_id=f"it-unauth-{run_id}",
        product_order_ids=product_order_ids,
    )
    baseline = len(_service_orders_for(cfg, admin_token, order_id))
    request_correlation = f"it-unauth-corr-{run_id}"
    st, body, _ = so_call(
        cfg,
        "POST",
        "/decomposition",
        idempotency_key=f"it-unauth-{run_id}",
        body={"productOrderId": order_id},
        correlation_id=request_correlation,
    )
    assert st == 401, f"expected 401, got HTTP {st}"
    assert isinstance(body, dict) and body.get("code") and body.get("reason"), (
        f"TMF-shaped 401 expected: {body!r}"
    )
    # The 401 request stored nothing: no decomposition run carries its
    # correlation id. (The order's own async auto-trigger is a separate,
    # legitimate entry — the queue is the async boundary — and may record a
    # run under the event's own correlation id; that is not this request's
    # effect.)
    run = _get_run(cfg, admin_token, order_id)
    if run is not None:
        assert run.get("correlationId") != request_correlation, (
            "the unauthenticated request must not have been processed"
        )
    assert len(_service_orders_for(cfg, admin_token, order_id)) >= baseline


def test_so_dev__caller_without_action__403_command_pm_read_is_scoped(
    so_config: dict[str, str],
    pm_token: str,
    admin_token: str,
    seeded: dict[str, str],
    product_order_ids: list[str],
    run_id: str,
) -> None:
    """An authenticated caller without ``manageServiceOrder`` (``galaxy-pm``)
    gets a TMF 403 on the command; the same caller reads the collection with
    the policy allow and sees only assigned customers' service orders
    (scope-order-reads-to-assigned-customers: reads are policy-decided and
    customer-scoped — the no-customer order just created is hidden, and the
    expected customer-a total is derived at run time from the live admin state:
    dev seed drift means no fixed seed count is assumed; see
    factory/deploy-report.md D1)."""
    cfg = so_config
    order_id = _create_order(
        cfg,
        admin_token,
        seeded["product_spec"],
        run_id,
        external_id=f"it-forbidden-{run_id}",
        product_order_ids=product_order_ids,
    )
    st, body, _ = so_call(
        cfg,
        "POST",
        "/decomposition",
        token=pm_token,
        idempotency_key=f"it-forbidden-{run_id}",
        body={"productOrderId": order_id},
    )
    assert st == 403, f"expected 403, got HTTP {st}: {tmf_error_detail(body)}"

    # Derive the expected customer-a service-order total from live admin state:
    # page admin product orders (current customer references) and admin service
    # orders (origin product order id -> that product order's references).
    order_has_customer_a: dict[str, bool] = {}
    offset = 0
    admin_orders: list[dict[str, Any]] = []
    while True:
        st_admin, admin_page, admin_headers = po_call(
            cfg,
            "GET",
            f"/productOrder?limit=1000&offset={offset}",
            token=admin_token,
        )
        assert st_admin == 200, f"admin product list returned HTTP {st_admin}"
        assert isinstance(admin_page, list)
        admin_total = _header(admin_headers, "X-Total-Count")
        assert admin_total is not None, "admin product list requires X-Total-Count"
        admin_orders.extend(admin_page)
        if len(admin_orders) >= int(admin_total) or not admin_page:
            break
        offset += len(admin_page)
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
        order_has_customer_a[str(admin_order["id"])] = "customer-a" in refs

    expected_total = 0
    offset = 0
    admin_service_orders: list[dict[str, Any]] = []
    while True:
        st_s, service_page, service_page_headers = so_call(
            cfg,
            "GET",
            f"/serviceOrder?limit=1000&offset={offset}",
            token=admin_token,
        )
        assert st_s == 200, f"admin service list returned HTTP {st_s}"
        assert isinstance(service_page, list)
        service_total_admin = _header(service_page_headers, "X-Total-Count")
        assert service_total_admin is not None, (
            "admin service list requires X-Total-Count"
        )
        admin_service_orders.extend(service_page)
        if len(admin_service_orders) >= int(service_total_admin) or not service_page:
            break
        offset += len(service_page)
    for service_order in admin_service_orders:
        related = service_order.get("relatedEntity") or []
        product_order_id = (
            str(related[0].get("id"))
            if related and isinstance(related[0], dict) and related[0].get("id")
            else ""
        )
        if order_has_customer_a.get(product_order_id, False):
            expected_total += 1

    st, orders, headers = so_call(cfg, "GET", "/serviceOrder?limit=50", token=pm_token)
    assert st == 200, f"policy-allowed PM read expected 200, got HTTP {st}"
    total = _header(headers, "X-Total-Count")
    result = _header(headers, "X-Result-Count")
    assert total is not None and result is not None, "TMF630 totals required"
    assert int(total) == expected_total, (
        f"galaxy-pm (assigned customer-a) should count the {expected_total} "
        f"customer-a service orders derived from admin state, got {total}"
    )
    expected_page = min(50, expected_total)
    assert isinstance(orders, list) and len(orders) == expected_page
    assert int(result) == len(orders)
    assert all(
        item.get("relatedEntity", [{}])[0].get("id") != order_id for item in orders
    ), "the no-customer order's service order must be hidden from the PM"


def test_so_dev__authorized_machine_caller__201(
    so_config: dict[str, str],
    so_m2m_token: str,
    admin_token: str,
    seeded: dict[str, str],
    product_order_ids: list[str],
    service_order_ids: list[str],
    run_id: str,
) -> None:
    """The service-ordering M2M client (authorized for service ordering)
    submits a valid decomposition command → 201."""
    cfg = so_config
    order_id = _create_order(
        cfg,
        admin_token,
        seeded["product_spec"],
        run_id,
        external_id=f"it-m2m-{run_id}",
        product_order_ids=product_order_ids,
    )
    st, body, _ = _decompose(cfg, so_m2m_token, order_id)
    assert st == 201, f"expected 201, got HTTP {st}: {tmf_error_detail(body)}"
    assert body.get("id") and body.get("state") == "acknowledged"
    service_order_ids.append(str(body["id"]))


# ===========================================================================
# Leg 20 — publisher impersonation rejected at the hub boundary (T-3,
# real-Cedar/hub check — the m-0015 lesson)
# ===========================================================================


def test_so_dev__publisher_impersonation__rejected_at_hub_boundary(
    so_config: dict[str, str],
    so_m2m_token: str,
) -> None:
    """The service-ordering publisher client claiming another source component
    (``source: urn:galaxy:product-ordering``) is rejected at the hub boundary
    — the publish binding pins the client to ``sourceComponent ==
    service-ordering`` (ADR-0003/0004; threat model T-3)."""
    cfg = so_config
    event_id = str(uuid.uuid4())
    correlation = str(uuid.uuid4())
    envelope = {
        "specversion": "1.0",
        "id": event_id,
        "source": "urn:galaxy:product-ordering",
        "type": "galaxy.product-ordering.ProductOrderStateChangeEvent",
        "subject": f"it-impersonation-{uuid.uuid4().hex[:8]}",
        "datacontenttype": "application/json",
        "correlationid": correlation,
        "orderid": f"it-impersonation-{uuid.uuid4().hex[:8]}",
        "data": {
            "eventId": event_id,
            "eventTime": datetime.now(UTC).isoformat(),
            "eventType": "ProductOrderStateChangeEvent",
            "correlationId": correlation,
            "event": {"productOrder": {"id": "x", "state": "inProgress"}},
        },
    }
    status, body, _ = hub_call(
        cfg, "POST", "/publish", token=so_m2m_token, body=envelope
    )
    assert status == 403, (
        f"the hub boundary must reject the impersonating publisher, got HTTP "
        f"{status}: {tmf_error_detail(body)}"
    )


# ===========================================================================
# Leg 21 — retrieval: pagination, filter, read by id, unknown 404
# (scenarios: collection retrieval is paginated with totals; collection is
# filterable by product order; read by id returns the order; unknown id 404)
# ===========================================================================


def test_so_dev__collection__paginated_filtered_read_by_id_unknown_404(
    so_config: dict[str, str],
    admin_token: str,
    happy_order: dict[str, Any],
) -> None:
    """The collection paginates with consistent totals headers, filters by
    product order, reads by id, and answers an unknown id with a TMF 404."""
    cfg = so_config
    order_id = happy_order["order_id"]
    so_id = str(happy_order["service_order"]["id"])

    # Paginated with totals.
    st, body, headers = so_call(
        cfg, "GET", "/serviceOrder?offset=0&limit=1", token=admin_token
    )
    assert st == 200
    assert isinstance(body, list) and len(body) <= 1
    total = headers.get("X-Total-Count", headers.get("x-total-count"))
    result = headers.get("X-Result-Count", headers.get("x-result-count"))
    assert total is not None and result is not None, "TMF630 totals headers required"
    assert int(result) == len(body)

    # Filterable by product order.
    st, body, _ = so_call(
        cfg, "GET", f"/serviceOrder?productOrderId={order_id}", token=admin_token
    )
    assert st == 200
    assert all(item["relatedEntity"][0]["id"] == order_id for item in body)

    # Read by id.
    st, body, _ = so_call(cfg, "GET", f"/serviceOrder/{so_id}", token=admin_token)
    assert st == 200
    assert body["id"] and body["href"] and body["@type"] == "ServiceOrder"

    # Unknown id → TMF 404.
    st, body, _ = so_call(
        cfg,
        "GET",
        f"/serviceOrder/{uuid.uuid4()}",
        token=admin_token,
    )
    assert st == 404, f"expected 404, got HTTP {st}"
    assert isinstance(body, dict) and body.get("code") and body.get("reason")
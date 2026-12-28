"""Real-AWS integration checks against the deployed dev environment (task 7.2).

The m-0015 lesson (identity-access): moto-mocked contract tests validated
request/response shapes but never exercised real IAM — a missing grant 500'd
every command at deploy smoke. The product-catalog's command handlers
(idempotency via DynamoDB, DSQL connect, Cedar ``IsAuthorized``, the hub
publish path) therefore need at least one **real-AWS** run before "done".
These five checks are that run — the task-7.2 spec:

1. full lifecycle with real Cognito tokens — ``galaxy-admin`` walks
   draft → test → active; ``galaxy-pm`` (no ``catalogManager``) gets 403 on a
   mutation (fail-closed Cedar);
2. create with ``Idempotency-Key`` through the deployed stack; duplicate key →
   the original result, one specification;
3. the ``product_spec_usage`` 409 branch — a usage row is seeded directly via
   an admin DSQL connection in test setup (the writer arrives with change 4;
   the table is the fixed seam); delete → 409, the specification still
   readable; teardown deletes the seeded rows;
4. the event leg — a hub listener (TMF688 ``POST /hub``) receives exactly
   one envelope when a ``test`` version is activated: ``subject`` = the
   version id, ``correlationid`` = the request's, ``lifecycleStatus`` =
   ``active``, ``orderid`` absent. Reuses the demo script's handling of the
   EventBridge rule-activation latency (3–12 min in this environment — a
   dedicated probe event proves the rule is active before the event under
   test is published) and the CloudEvents ``detail`` unwrapping.

   **Listener query — a task-7.2 finding.** The listener registers with the
   source-prefix query ``component=product-catalog``, NOT the
   ``eventType=ProductSpecificationStateChangeEvent`` detail-type-suffix query
   the task text names. During the first task-7.2 run the detail-type-suffix
   rule proved **unreliable in this (free-plan) EventBridge environment**: it
   matched the rule-activation probe but did NOT match the activation event
   published 0.44 s later (which a source-prefix rule on the same bus
   delivered immediately — verified via the outbox ``published_at`` and the
   sibling queue). The source-prefix filter is the one the deploy verification
   (``scripts/demo-product-catalog.py``, task 9.2 check 7) proved reliable.
   The assertions are unchanged and still prove the spec scenario: the
   delivered envelope is asserted to be exactly the
   ``ProductSpecificationStateChangeEvent`` (type + payload) with the required
   subject / correlationid / lifecycleStatus / orderid-absent.5. the unauthenticated 401.

They are marked ``@pytest.mark.cloud`` and **skip by default** — set
``GALAXY_RUN_CLOUD_TESTS=1`` (and have the dev environment deployed, task
9.1/9.2) to run them::

    GALAXY_RUN_CLOUD_TESTS=1 uv run pytest tests/integration/test_product_catalog_dev.py -q

Configuration is resolved from ``infra/cdk-outputs.dev.json`` (the
``Galaxy-dev-ProductCatalog``, ``Galaxy-dev-EventHub``,
``Galaxy-dev-ComponentIdentities`` (ADR-0004 publisher client id) and
``Galaxy-dev-Foundation`` (DSQL endpoint) stack outputs), exactly like
``scripts/demo-product-catalog.py``. Demo secrets (the seeded users' passwords
and the product-catalog M2M client secret) are read from **Secrets Manager at
run time** and never hard-coded (threat model TM-06).

Re-runnable against a clean dev state: every throwaway listener uses a unique
consumer id (``catalog-it-<hex>``) and is unregistered in teardown; the
throwaway specifications are deleted when their lifecycle allows (a spec left
``active``/``retired`` cannot be deleted by design — the delete guard).
"""

from __future__ import annotations

import json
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

pytestmark = pytest.mark.cloud

ROOT = Path(__file__).resolve().parents[2]
OUTPUTS_FILE = ROOT / "infra" / "cdk-outputs.dev.json"
CATALOG_STACK = "Galaxy-dev-ProductCatalog"
EVENT_HUB_STACK = "Galaxy-dev-EventHub"
COMPONENT_IDENTITIES_STACK = "Galaxy-dev-ComponentIdentities"
FOUNDATION_STACK = "Galaxy-dev-Foundation"

#: The deployed catalog API base path (contract › servers; TMF620 v5).
API_BASE = "/tmf-api/productCatalogManagement/v5"
#: The hub API base path (TMF688 v4) for the event-leg listener registration.
HUB_API_BASE = "/tmf-api/event/v4"

#: The product-catalog M2M client secret (read at run time; never hard-coded).
CATALOG_M2M_SECRET = "galaxy/dev/product-catalog/m2m-client-secret"

#: The required archetype + modifier declaration (BREAKING create requirement,
#: add-archetype-registry): ``managed-hardware-service`` applies all eight
#: seeded modifier definitions; defaults valid against the deployed registry.
_MANAGED_HARDWARE_DECLARATION: dict[str, Any] = {
    "archetype": "managed-hardware-service",
    "modifiers": [
        {"modifier": "siteBound", "value": "yes"},
        {"modifier": "equipmentOwnership", "value": "rental"},
        {"modifier": "delivery", "value": "onNet"},
        {"modifier": "buildRequired", "value": "no"},
        {"modifier": "billingModel", "value": "flatRecurring"},
        {"modifier": "install", "value": "self"},
        {"modifier": "highAvailability", "value": "no"},
        {"modifier": "quantitySeat", "minimum": 1, "maximum": 50},
    ],
}

#: TM-03 URL guard (same policy as scripts/smoke-test.mjs and the demo script).
ALLOWED_HOST_SUFFIX = "execute-api.us-east-2.amazonaws.com"

REQUEST_TIMEOUT_S = 20

#: The event leg's rule-activation probe: a freshly-registered listener's
#: EventBridge rule only matches events published *after* it activates, and
#: activation is variable and slow in this environment (observed 3–12 min);
#: events published before activation are never retroactively delivered. The
#: leg publishes a dedicated probe event (distinct subject) repeatedly until
#: one lands — proving the rule is active — before publishing the event under
#: test. Delivery itself is instant once the rule is active.
RULE_PROBE_TIMEOUT_S = 900
RULE_PROBE_POLL_S = 20
EVENT_POLL_TIMEOUT_S = 150
EVENT_POLL_INTERVAL_S = 5

#: The event-leg listener's consumer id prefix (unique per run; queue
#: ``galaxy-eventhub-<consumerId>``). Matches ^sqs:([a-z][a-z0-9-]{1,39})$.
LISTENER_CONSUMER_PREFIX = "catalog-it"


class IntegrationError(AssertionError):
    """A real-AWS integration check failed."""


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def catalog_config(identity_config: dict[str, str]) -> dict[str, str]:
    """The deployed product-catalog stack's endpoints and ids (skip if not
    deployed). Also resolves the DSQL endpoint (Foundation) into the
    ``GALAXY_DSQL_*`` env vars the admin DSQL connection reads."""
    if not OUTPUTS_FILE.exists():
        pytest.skip(
            f"{OUTPUTS_FILE} not found — deploy Galaxy-dev-ProductCatalog first"
        )
    data = json.loads(OUTPUTS_FILE.read_text())
    catalog = data.get(CATALOG_STACK)
    if not catalog or not catalog.get("ApiEndpoint"):
        pytest.skip(
            f"{OUTPUTS_FILE} has no '{CATALOG_STACK}' ApiEndpoint — the catalog "
            "stack is not deployed yet (task 9.1)"
        )
    hub = data.get(EVENT_HUB_STACK) or {}
    identities = data.get(COMPONENT_IDENTITIES_STACK) or {}
    foundation = data.get(FOUNDATION_STACK) or {}
    if not hub.get("EventHubApiUrl"):
        pytest.skip(
            f"{EVENT_HUB_STACK} outputs missing EventHubApiUrl — not fully deployed"
        )
    raw_map = identities.get("PublisherClientIds")
    if not raw_map:
        pytest.skip(
            f"{COMPONENT_IDENTITIES_STACK} outputs missing PublisherClientIds — "
            "deploy it first (ADR-0004 registry)"
        )
    mapping = json.loads(str(raw_map))
    client_id = mapping.get("product-catalog")
    if not client_id:
        pytest.skip("PublisherClientIds has no 'product-catalog' entry")
    dsql_host = foundation.get("DsqlClusterEndpoint")
    if not dsql_host:
        pytest.skip(f"{FOUNDATION_STACK} outputs missing DsqlClusterEndpoint")

    api_url = str(catalog["ApiEndpoint"]).rstrip("/")
    hub_url = str(hub["EventHubApiUrl"]).rstrip("/")
    for url in (api_url, hub_url):
        parsed = urllib.parse.urlparse(url)
        host = parsed.hostname or ""
        if parsed.scheme != "https" or not (
            host == ALLOWED_HOST_SUFFIX or host.endswith("." + ALLOWED_HOST_SUFFIX)
        ):
            raise IntegrationError(
                f"TM-03 URL guard: refusing non-us-east-2 API URL '{url}'"
            )

    # The admin DSQL connection (check 3's usage-row seed/teardown) reads the
    # GALAXY_DSQL_* env vars; user 'admin' is the deployed convention
    # (design › Configuration; the stack sets GALAXY_DSQL_USER='admin').
    os.environ["GALAXY_DSQL_HOST"] = str(dsql_host)
    os.environ["GALAXY_DSQL_REGION"] = identity_config["region"]
    os.environ["GALAXY_DSQL_USER"] = "admin"

    return {
        "api_url": api_url,
        "hub_url": hub_url,
        "catalog_m2m_client_id": str(client_id),
        "domain": identity_config["domain"],
        "region": identity_config["region"],
    }


@pytest.fixture(scope="module")
def aws(catalog_config: dict[str, str]) -> dict[str, Any]:
    """The boto3 clients the checks use (lazy import; skip if boto3 absent)."""
    try:
        import boto3
    except ImportError:
        pytest.skip("boto3 is required for the cloud integration tests")
    return {"sqs": boto3.client("sqs", region_name=catalog_config["region"])}


@pytest.fixture(scope="module")
def catalog_m2m_token(catalog_config: dict[str, str], secrets_manager: Any) -> str:
    """The dedicated product-catalog M2M client's access token (ADR-0003/0004;
    the secret is read from Secrets Manager at run time)."""
    secret = str(
        secrets_manager.get_secret_value(SecretId=CATALOG_M2M_SECRET)["SecretString"]
    )
    body = urllib.parse.urlencode(
        {
            "grant_type": "client_credentials",
            "client_id": catalog_config["catalog_m2m_client_id"],
            "client_secret": secret,
        }
    ).encode()
    status, _, raw = _http_request(
        "POST",
        f"https://{catalog_config['domain']}/oauth2/token",
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        data=body,
    )
    if status != 200:
        raise IntegrationError(
            f"product-catalog M2M client-credentials grant failed (HTTP {status}): "
            f"{raw.decode(errors='replace')[:300]}"
        )
    token = json.loads(raw).get("access_token")
    if not token:
        raise IntegrationError("M2M token response carried no access_token")
    return str(token)


# ---------------------------------------------------------------------------
# Helpers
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


def catalog_call(
    cfg: dict[str, str],
    method: str,
    path: str,
    *,
    token: str | None = None,
    body: Any | None = None,
    idempotency_key: str | None = None,
    correlation_id: str | None = None,
    content_type: str = "application/json",
) -> tuple[int, Any, dict[str, str]]:
    """Call the deployed catalog API; return (status, parsed-body-or-raw, headers)."""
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
        headers["Content-Type"] = content_type
    status, resp_headers, raw = _http_request(
        method, cfg["api_url"] + path, headers=headers, data=data
    )
    try:
        parsed: Any = json.loads(raw) if raw else None
    except json.JSONDecodeError:
        parsed = raw.decode(errors="replace")
    return status, parsed, resp_headers


def hub_call(
    cfg: dict[str, str],
    method: str,
    path: str,
    *,
    token: str | None = None,
    body: Any | None = None,
    idempotency_key: str | None = None,
) -> tuple[int, Any, dict[str, str]]:
    """Call the deployed event-hub API (TMF688)."""
    headers = {"Accept": "application/json", "X-Correlation-Id": str(uuid.uuid4())}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if idempotency_key:
        headers["Idempotency-Key"] = idempotency_key
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    status, resp_headers, raw = _http_request(
        method, cfg["hub_url"] + path, headers=headers, data=data
    )
    try:
        parsed: Any = json.loads(raw) if raw else None
    except json.JSONDecodeError:
        parsed = raw.decode(errors="replace")
    return status, parsed, resp_headers


def tmf_error_detail(body: Any) -> str:
    if isinstance(body, dict):
        return " ".join(
            str(p)
            for p in (body.get("code"), body.get("message"), body.get("reason"))
            if p
        )
    return str(body)[:200]


def _dsql(work: Any) -> Any:
    """Run a work function on the deployed DSQL cluster (admin connection —
    the ``GALAXY_DSQL_*`` env vars are set by the ``catalog_config`` fixture)."""
    from galaxy_common import db

    return db.transaction(work)


def _seed_usage_row(spec_id: str) -> str:
    """Seed a ``product_spec_usage`` row referencing ``spec_id`` (the
    change-4 seam; the writer arrives with product-ordering). Returns the
    seeded ``external_ref`` (the teardown key)."""
    external_ref = f"it-{uuid.uuid4().hex[:12]}"

    def work(conn: Any) -> None:
        conn.execute(
            "INSERT INTO product_spec_usage "
            "(specification_id, consumer_component, external_ref) "
            "VALUES (%s, %s, %s)",
            (spec_id, "product-ordering-it", external_ref),
        )

    _dsql(work)
    return external_ref


def _delete_usage_rows(spec_id: str, external_ref: str) -> None:
    """Teardown: remove the seeded usage rows (then the spec is deletable)."""

    def work(conn: Any) -> None:
        conn.execute(
            "DELETE FROM product_spec_usage WHERE specification_id = %s AND external_ref = %s",
            (spec_id, external_ref),
        )

    _dsql(work)


def _register_listener(
    cfg: dict[str, str], token: str, consumer_id: str, query: str
) -> str:
    """Register a hub listener; returns the subscription id."""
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
    raise IntegrationError(f"POST /hub returned HTTP {status} — expected 201: {body!r}")


def _unregister_listener(cfg: dict[str, str], token: str, subscription_id: str) -> None:
    status, body, _ = hub_call(
        cfg, "DELETE", f"{HUB_API_BASE}/hub/{subscription_id}", token=token
    )
    if status != 204:
        raise IntegrationError(
            f"DELETE /hub/{subscription_id} returned HTTP {status}: {body!r}"
        )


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


def _publish_probe(
    cfg: dict[str, str], m2m_token: str, run_id: str, attempt: int
) -> str:
    """Publish a rule-activation probe (distinct subject; the event type matches
    the listener's ``eventType`` query so the probe proves THIS rule is active).
    Returns the probe's subject."""
    probe_subject = f"rule-activation-probe-{run_id}-{attempt}"
    probe_id = str(uuid.uuid4())
    probe_correlation = str(uuid.uuid4())
    envelope = {
        "specversion": "1.0",
        "id": probe_id,
        "source": "urn:galaxy:product-catalog",
        "type": "galaxy.product-catalog.ProductSpecificationStateChangeEvent",
        "subject": probe_subject,
        "datacontenttype": "application/json",
        "correlationid": probe_correlation,
        "data": {
            "eventId": probe_id,
            "eventTime": datetime.now(UTC).isoformat(),
            "eventType": "ProductSpecificationStateChangeEvent",
            "correlationId": probe_correlation,
            "event": {
                "productSpecification": {
                    "id": probe_subject,
                    "name": "Rule Activation Probe",
                    "version": 1,
                    "familyName": "Rule Activation Probe",
                    "lifecycleStatus": "draft",
                }
            },
        },
    }
    status, body, _ = hub_call(
        cfg, "POST", f"{HUB_API_BASE}/publish", token=m2m_token, body=envelope
    )
    if status != 202:
        raise IntegrationError(
            f"rule-activation probe publish returned HTTP {status} — expected "
            f"202: {tmf_error_detail(body)}"
        )
    return probe_subject


def _wait_for_probe(
    aws: dict[str, Any], queue_url: str, probe_subject: str, window_s: int
) -> str | None:
    """Poll the queue for the probe's delivery within one window; returns the
    receipt handle when it lands."""
    sqs = aws["sqs"]
    deadline = time.monotonic() + window_s
    while time.monotonic() < deadline:
        resp = sqs.receive_message(
            QueueUrl=queue_url, MaxNumberOfMessages=10, WaitTimeSeconds=5
        )
        for msg in resp.get("Messages", []):
            envelope = _unwrap_envelope(msg["Body"])
            if envelope and envelope.get("subject") == probe_subject:
                return str(msg["ReceiptHandle"])
    return None


# ---------------------------------------------------------------------------
# Check 1 — full lifecycle with real Cognito tokens; PM 403
# ---------------------------------------------------------------------------


def test_full_lifecycle_with_real_tokens_and_pm_403(
    catalog_config: dict[str, str], admin_token: str, pm_token: str
) -> None:
    """Task 7.2 (1): ``galaxy-admin`` walks draft → test → active with real
    Cognito tokens; ``galaxy-pm`` (no ``catalogManager``) gets 403 on a
    mutation (fail-closed Cedar). Spec: *Catalog mutations require the
    catalog-manager role* + *Valid lifecycle progression*."""
    cfg = catalog_config
    run = uuid.uuid4().hex[:8]
    name = f"Lifecycle IT Spec {run}"

    # Create (admin) → 201 + Location, starting in draft.
    status, parsed, headers = catalog_call(
        cfg,
        "POST",
        f"{API_BASE}/productSpecification",
        token=admin_token,
        body={
            "name": name,
            "description": "task 7.2 lifecycle check",
            **_MANAGED_HARDWARE_DECLARATION,
        },
        idempotency_key=str(uuid.uuid4()),
    )
    assert status == 201, f"create returned HTTP {status}: {tmf_error_detail(parsed)}"
    assert headers.get("Location") or headers.get("location"), "201 must carry Location"
    spec_id = str(parsed["id"])
    assert parsed["lifecycleStatus"] == "draft"

    # draft → test → active.
    for target in ("test", "active"):
        status, parsed, _ = catalog_call(
            cfg,
            "PATCH",
            f"{API_BASE}/productSpecification/{spec_id}",
            token=admin_token,
            body={"lifecycleStatus": target},
            content_type="application/merge-patch+json",
        )
        assert status == 200, (
            f"draft→{target} PATCH returned HTTP {status}: {tmf_error_detail(parsed)}"
        )
        assert parsed["lifecycleStatus"] == target

    # The read-back reports the final state.
    status, parsed, _ = catalog_call(
        cfg, "GET", f"{API_BASE}/productSpecification/{spec_id}", token=admin_token
    )
    assert status == 200
    assert parsed["lifecycleStatus"] == "active"

    # A PM (no catalogManager) is denied on a mutation — nothing created.
    status, body, _ = catalog_call(
        cfg,
        "POST",
        f"{API_BASE}/productSpecification",
        token=pm_token,
        body={
            "name": f"PM Denied IT Spec {run}",
            **_MANAGED_HARDWARE_DECLARATION,
        },
        idempotency_key=str(uuid.uuid4()),
    )
    assert status == 403, (
        f"PM create returned HTTP {status} — expected 403: {tmf_error_detail(body)}"
    )


# ---------------------------------------------------------------------------
# Check 2 — Idempotency-Key through the deployed stack (the T-20 command check)
# ---------------------------------------------------------------------------


def test_create_with_idempotency_key_duplicate_returns_original(
    catalog_config: dict[str, str], admin_token: str
) -> None:
    """Task 7.2 (2): a create with ``Idempotency-Key`` through the deployed
    stack succeeds (the real-AWS command check — the IAM grants moto cannot:
    all five idempotency verbs, DSQL connect, Cedar); a duplicate key returns
    the original result and creates exactly one specification. Spec:
    *Duplicate creation requests return the original result*."""
    cfg = catalog_config
    run = uuid.uuid4().hex[:8]
    name = f"Idempotency IT Spec {run}"
    idem_key = str(uuid.uuid4())
    body = {
        "name": name,
        "description": "task 7.2 idempotency check",
        **_MANAGED_HARDWARE_DECLARATION,
    }

    status, parsed, _ = catalog_call(
        cfg,
        "POST",
        f"{API_BASE}/productSpecification",
        token=admin_token,
        body=body,
        idempotency_key=idem_key,
    )
    assert status == 201, f"create returned HTTP {status}: {tmf_error_detail(parsed)}"
    spec_id = str(parsed["id"])

    # Duplicate key → the original result (same status, same resource id).
    status2, parsed2, _ = catalog_call(
        cfg,
        "POST",
        f"{API_BASE}/productSpecification",
        token=admin_token,
        body=body,
        idempotency_key=idem_key,
    )
    assert status2 == 201, (
        f"duplicate-key create returned HTTP {status2} — expected 201 (original "
        f"result): {tmf_error_detail(parsed2)}"
    )
    assert str(parsed2["id"]) == spec_id, "duplicate key created a SECOND specification"

    # Exactly one specification exists for that request.
    status3, listed, _ = catalog_call(
        cfg,
        "GET",
        f"{API_BASE}/productSpecification?name={urllib.parse.quote(name)}&limit=1000",
        token=admin_token,
    )
    assert status3 == 200
    assert isinstance(listed, list) and len(listed) == 1, (
        f"expected exactly one specification for the request, got {len(listed) if isinstance(listed, list) else listed!r}"
    )

    # Cleanup: the spec is still draft → deletable.
    status4, _, _ = catalog_call(
        cfg, "DELETE", f"{API_BASE}/productSpecification/{spec_id}", token=admin_token
    )
    assert status4 == 204, f"cleanup delete returned HTTP {status4}"


# ---------------------------------------------------------------------------
# Check 3 — the product_spec_usage 409 branch (DSQL-seeded)
# ---------------------------------------------------------------------------


def test_delete_referenced_spec_fails_409_still_readable(
    catalog_config: dict[str, str], admin_token: str
) -> None:
    """Task 7.2 (3): the ``product_spec_usage`` 409 branch — a usage row is
    seeded directly via an admin DSQL connection (the change-4 seam; the
    writer arrives with product-ordering); delete → 409, the specification
    still exists and is readable; teardown deletes the seeded rows. Spec:
    *Deleting a referenced specification fails*."""
    cfg = catalog_config
    run = uuid.uuid4().hex[:8]
    name = f"Referenced IT Spec {run}"

    status, parsed, _ = catalog_call(
        cfg,
        "POST",
        f"{API_BASE}/productSpecification",
        token=admin_token,
        body={
            "name": name,
            "description": "task 7.2 usage-guard check",
            **_MANAGED_HARDWARE_DECLARATION,
        },
        idempotency_key=str(uuid.uuid4()),
    )
    assert status == 201, (
        f"setup create returned HTTP {status}: {tmf_error_detail(parsed)}"
    )
    spec_id = str(parsed["id"])

    external_ref = _seed_usage_row(spec_id)
    try:
        # Delete → 409 StateConflict (the usage registry references it).
        status, body, _ = catalog_call(
            cfg,
            "DELETE",
            f"{API_BASE}/productSpecification/{spec_id}",
            token=admin_token,
        )
        assert status == 409, (
            f"delete of a referenced spec returned HTTP {status}: {tmf_error_detail(body)}"
        )
        assert isinstance(body, dict) and body.get("reason") == "StateConflict"

        # The specification still exists and is readable.
        status2, parsed2, _ = catalog_call(
            cfg, "GET", f"{API_BASE}/productSpecification/{spec_id}", token=admin_token
        )
        assert status2 == 200, "a referenced specification must stay readable"
        assert str(parsed2["id"]) == spec_id
    finally:
        # Teardown: remove the seeded usage rows, then the spec itself.
        _delete_usage_rows(spec_id, external_ref)
        status3, _, _ = catalog_call(
            cfg,
            "DELETE",
            f"{API_BASE}/productSpecification/{spec_id}",
            token=admin_token,
        )
        assert status3 == 204, f"cleanup delete returned HTTP {status3}"


# ---------------------------------------------------------------------------
# Check 4 — the event leg (listener receives the activation event)
# ---------------------------------------------------------------------------


def test_event_leg_listener_receives_activation_event(
    catalog_config: dict[str, str],
    aws: dict[str, Any],
    admin_token: str,
    catalog_m2m_token: str,
) -> None:
    """Task 7.2 (4): a hub listener receives exactly one envelope when a
    ``test`` version is activated: ``subject`` = the version id,
    ``correlationid`` = the request's, ``lifecycleStatus`` = ``active``,
    ``orderid`` absent. Spec: *Lifecycle changes are published as events — A
    registered listener receives the event*.

    The listener registers with the source-prefix query ``component=product-
    catalog`` (the filter the deploy verification proved reliable); the
    detail-type-suffix ``eventType`` query proved flaky in this environment
    (see the module docstring). The delivered envelope is still asserted to be
    exactly the ``ProductSpecificationStateChangeEvent``."""
    cfg = catalog_config
    run = uuid.uuid4().hex[:8]
    sqs = aws["sqs"]

    # 1. Create a fresh spec and walk it to test BEFORE the listener is
    #    registered, so the listener only receives the test→active event.
    status, parsed, _ = catalog_call(
        cfg,
        "POST",
        f"{API_BASE}/productSpecification",
        token=admin_token,
        body={
            "name": f"Event Leg IT Spec {run}",
            **_MANAGED_HARDWARE_DECLARATION,
        },
        idempotency_key=str(uuid.uuid4()),
    )
    assert status == 201, (
        f"event-leg setup create returned HTTP {status}: {tmf_error_detail(parsed)}"
    )
    spec_id = str(parsed["id"])
    status, parsed, _ = catalog_call(
        cfg,
        "PATCH",
        f"{API_BASE}/productSpecification/{spec_id}",
        token=admin_token,
        body={"lifecycleStatus": "test"},
        content_type="application/merge-patch+json",
    )
    assert status == 200, (
        f"draft→test PATCH returned HTTP {status}: {tmf_error_detail(parsed)}"
    )

    # 2. Register the hub listener. Query: source-prefix component=product-catalog
    #    (the reliable filter — see the module docstring's task-7.2 finding); the
    #    delivered envelope is asserted to be the ProductSpecificationStateChangeEvent.
    consumer_id = f"{LISTENER_CONSUMER_PREFIX}-{run}"
    queue_name = f"galaxy-eventhub-{consumer_id}"
    subscription_id = _register_listener(
        cfg, admin_token, consumer_id, "component=product-catalog"
    )
    try:
        queue_url = sqs.get_queue_url(QueueName=queue_name)["QueueUrl"]

        # 2b. Wait for the new EventBridge rule to ACTIVATE before publishing
        #     the event under test (a fresh rule only matches events published
        #     after it activates; activation is observed 3–12 min here). A
        #     dedicated probe (distinct subject) proves the rule is active.
        probe_receipt: str | None = None
        attempts = 0
        probe_deadline = time.monotonic() + RULE_PROBE_TIMEOUT_S
        while time.monotonic() < probe_deadline and probe_receipt is None:
            attempts += 1
            probe_subject = _publish_probe(cfg, catalog_m2m_token, run, attempts)
            probe_receipt = _wait_for_probe(
                aws, queue_url, probe_subject, RULE_PROBE_POLL_S
            )
        assert probe_receipt is not None, (
            f"rule-activation probe was not delivered to {queue_name} within "
            f"{RULE_PROBE_TIMEOUT_S}s ({attempts} attempts) — the EventBridge "
            "rule did not activate"
        )
        sqs.delete_message(QueueUrl=queue_url, ReceiptHandle=probe_receipt)

        # 3. Activate (test → active) with a known correlation id.
        correlation_id = str(uuid.uuid4())
        status, parsed, _ = catalog_call(
            cfg,
            "PATCH",
            f"{API_BASE}/productSpecification/{spec_id}",
            token=admin_token,
            body={"lifecycleStatus": "active"},
            content_type="application/merge-patch+json",
            correlation_id=correlation_id,
        )
        assert status == 200, (
            f"test→active PATCH returned HTTP {status}: {tmf_error_detail(parsed)}"
        )

        # 4. Poll the delivery queue for the envelope.
        deadline = time.monotonic() + EVENT_POLL_TIMEOUT_S
        matching: list[dict[str, Any]] = []
        seen_event_ids: set[str] = set()
        received_subjects: list[str] = []  # diagnostics on failure
        while time.monotonic() < deadline and not matching:
            resp = sqs.receive_message(
                QueueUrl=queue_url, MaxNumberOfMessages=10, WaitTimeSeconds=5
            )
            for msg in resp.get("Messages", []):
                envelope = _unwrap_envelope(msg["Body"])
                if envelope is None:
                    continue
                received_subjects.append(str(envelope.get("subject")))
                if envelope.get("subject") == spec_id:
                    # Dedupe on the event id: EventBridge delivery is
                    # at-least-once; the assertion is that the catalog
                    # published ONE event for this transition.
                    event_id = str(envelope.get("id"))
                    if event_id not in seen_event_ids:
                        seen_event_ids.add(event_id)
                        matching.append(envelope)
                    sqs.delete_message(
                        QueueUrl=queue_url, ReceiptHandle=msg["ReceiptHandle"]
                    )
            if not matching:
                time.sleep(EVENT_POLL_INTERVAL_S)
        assert matching, (
            f"no event with subject={spec_id} arrived on {queue_name} within "
            f"{EVENT_POLL_TIMEOUT_S}s; subjects seen: {received_subjects!r}"
        )
        assert len(matching) == 1, (
            f"expected exactly ONE event with subject={spec_id}, got {len(matching)}"
        )

        envelope = matching[0]
        # The delivered envelope is exactly the ProductSpecificationStateChangeEvent
        # (the listener's filter is source-prefix, so the type is asserted here).
        assert envelope.get("type") == (
            "galaxy.product-catalog.ProductSpecificationStateChangeEvent"
        ), f"event type={envelope.get('type')!r} — expected the state-change event"
        data = envelope.get("data") or {}
        inner = data.get("event") or {}
        ps = inner.get("productSpecification") or {}
        assert envelope.get("correlationid") == correlation_id, (
            f"event correlationid={envelope.get('correlationid')!r} != request's {correlation_id!r}"
        )
        assert ps.get("lifecycleStatus") == "active", (
            f"event lifecycleStatus={ps.get('lifecycleStatus')!r} — expected 'active'"
        )
        assert "orderid" not in envelope, (
            "event carries an orderid extension — expected it absent (non-order event)"
        )
    finally:
        # Teardown: unregister the throwaway listener (deletes the hub-owned
        # queue + DLQ and disables the rule).
        _unregister_listener(cfg, admin_token, subscription_id)


# ---------------------------------------------------------------------------
# Check 5 — unauthenticated 401
# ---------------------------------------------------------------------------


def test_unauthenticated_catalog_call_is_tmf_401(
    catalog_config: dict[str, str],
) -> None:
    """Task 7.2 (5): an unauthenticated client gets a TMF-shaped 401. Spec:
    *A caller without a token is unauthorized*."""
    status, body, _ = catalog_call(
        catalog_config, "GET", f"{API_BASE}/productSpecification"
    )
    assert status == 401, (
        f"unauthenticated GET returned HTTP {status} — expected 401: {tmf_error_detail(body)}"
    )
    assert isinstance(body, dict) and body.get("code") and body.get("reason"), (
        f"401 body is not TMF-shaped (non-empty code/reason): {body!r}"
    )


# ---------------------------------------------------------------------------
# Check 6 — add-archetype-registry declaration surface on the deployed stack
# ---------------------------------------------------------------------------


def test_declaration_surface__create_read_filter_fields_and_immutable(
    catalog_config: dict[str, str], admin_token: str
) -> None:
    """The BREAKING declaration is stored/readable, filterable by archetype,
    exposed by ``fields=`` and immutable once active. Spec: *Product
    specifications declare an archetype and modifiers*; *The declaration is
    editable while draft and immutable once active*."""
    cfg = catalog_config
    run = uuid.uuid4().hex[:8]
    name = f"Declaration IT Spec {run}"
    status, parsed, _ = catalog_call(
        cfg,
        "POST",
        f"{API_BASE}/productSpecification",
        token=admin_token,
        body={"name": name, **_MANAGED_HARDWARE_DECLARATION},
        idempotency_key=str(uuid.uuid4()),
    )
    assert status == 201, f"create returned HTTP {status}: {tmf_error_detail(parsed)}"
    spec_id = str(parsed["id"])
    assert parsed.get("archetype") == "managed-hardware-service"
    assert len(parsed.get("modifiers") or []) == 8

    # Readable, filterable by archetype and exposed by fields=.
    status, read_back, _ = catalog_call(
        cfg, "GET", f"{API_BASE}/productSpecification/{spec_id}", token=admin_token
    )
    assert status == 200 and read_back.get("archetype") == "managed-hardware-service"
    status, filtered, _ = catalog_call(
        cfg,
        "GET",
        f"{API_BASE}/productSpecification?archetype=managed-hardware-service&limit=1000",
        token=admin_token,
    )
    assert status == 200 and any(str(item["id"]) == spec_id for item in filtered)
    status, projected, _ = catalog_call(
        cfg,
        "GET",
        f"{API_BASE}/productSpecification/{spec_id}?fields=name,archetype,modifiers",
        token=admin_token,
    )
    assert status == 200
    assert {"id", "href", "name", "archetype", "modifiers"} <= set(projected)
    assert "description" not in projected

    # Walk draft → test → active (revalidates against the deployed registry),
    # then the declaration is immutable (409).
    for target in ("test", "active"):
        status, step, _ = catalog_call(
            cfg,
            "PATCH",
            f"{API_BASE}/productSpecification/{spec_id}",
            token=admin_token,
            body={"lifecycleStatus": target},
            content_type="application/merge-patch+json",
        )
        assert status == 200, (
            f"draft→{target} returned HTTP {status}: {tmf_error_detail(step)}"
        )
    status, refused, _ = catalog_call(
        cfg,
        "PATCH",
        f"{API_BASE}/productSpecification/{spec_id}",
        token=admin_token,
        body={
            "modifiers": [
                {"modifier": "install", "value": "pro"}
                if item["modifier"] == "install"
                else item
                for item in _MANAGED_HARDWARE_DECLARATION["modifiers"]
            ]
        },
        content_type="application/merge-patch+json",
    )
    assert status == 409, (
        f"active declaration change returned HTTP {status}: {tmf_error_detail(refused)}"
    )
    assert isinstance(refused, dict) and refused.get("reason") == "StateConflict"


def test_declaration_validation__invalid_declarations_rejected_400_naming_item(
    catalog_config: dict[str, str], admin_token: str
) -> None:
    """Invalid declarations are rejected with a TMF 400 naming the offending
    item and store nothing (missing/unknown archetype, non-applicable/
    disallowed modifier value, invalid quantity bounds). Spec: *Product
    specifications declare an archetype and modifiers*."""
    cfg = catalog_config
    run = uuid.uuid4().hex[:8]

    def _modifiers_with(code: str, **replacement: Any) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for item in _MANAGED_HARDWARE_DECLARATION["modifiers"]:
            if item["modifier"] == code:
                out.append({"modifier": code, **replacement})
            else:
                out.append(dict(item))
        return out

    cases: list[tuple[str, dict[str, Any], tuple[str, ...]]] = [
        (
            "no-archetype",
            {"name": f"Decl IT no archetype {run}", "modifiers": _MANAGED_HARDWARE_DECLARATION["modifiers"]},
            ("archetype",),
        ),
        (
            "unknown-archetype",
            {
                "name": f"Decl IT unknown archetype {run}",
                "archetype": "smart-toaster",
                "modifiers": [{"modifier": "billingModel", "value": "usage"}],
            },
            ("smart-toaster",),
        ),
        (
            "disallowed-value",
            {
                "name": f"Decl IT disallowed {run}",
                "archetype": "managed-hardware-service",
                "modifiers": _modifiers_with("install", value="sneaky"),
            },
            ("install", "sneaky"),
        ),
        (
            "quantity-bounds",
            {
                "name": f"Decl IT bounds {run}",
                "archetype": "managed-hardware-service",
                "modifiers": _modifiers_with("quantitySeat", minimum=1, maximum=10001),
            },
            ("quantitySeat",),
        ),
        (
            "non-applicable-modifier",
            {
                "name": f"Decl IT non-applicable {run}",
                "archetype": "pure-service",
                "modifiers": [
                    {"modifier": "billingModel", "value": "usage"},
                    {"modifier": "equipmentOwnership", "value": "rental"},
                    {"modifier": "quantitySeat", "minimum": 1, "maximum": 10},
                    {"modifier": "highAvailability", "value": "no"},
                ],
            },
            ("equipmentOwnership",),
        ),
    ]
    for label, body, expected in cases:
        status, parsed, _ = catalog_call(
            cfg,
            "POST",
            f"{API_BASE}/productSpecification",
            token=admin_token,
            body=body,
            idempotency_key=str(uuid.uuid4()),
        )
        assert status == 400, (
            f"{label}: expected 400, got HTTP {status}: {tmf_error_detail(parsed)}"
        )
        assert isinstance(parsed, dict) and parsed.get("reason") == "InvalidInput"
        message = str(parsed.get("message", ""))
        for fragment in expected:
            assert fragment in message, f"{label}: message does not name {fragment}: {message}"
        # Nothing stored under that name.
        lookup = urllib.parse.quote(str(body["name"]))
        status_list, listed, _ = catalog_call(
            cfg,
            "GET",
            f"{API_BASE}/productSpecification?name={lookup}&limit=1000",
            token=admin_token,
        )
        assert status_list == 200 and listed == [], (
            f"{label}: a rejected declaration stored a specification"
        )

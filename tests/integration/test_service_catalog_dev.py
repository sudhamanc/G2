"""Real-AWS integration checks against the deployed dev environment (task 7.7).

The service-catalog change (add-service-catalog) is delivered as plain Lambdas
behind an API Gateway HTTP API with handler-side Cedar authorization, a DSQL
backing store, an outbox-driven event publish through the event-hub boundary
and a dedicated M2M publisher client. Moto-mocked tests validated the request/
response shapes and the domain logic, but never exercised real IAM, real
Cedar, real Cognito groups, real hub listener delivery or the real publish
binding — the m-0015 lesson (identity-access) and the threat model
(E1/S2/T-IAM) require at least one **real-AWS** run before "done".

The seven checks (task 7.7):

1. **Full designer flow** — a ``serviceDesigner`` user creates a CFS and an RFS
   service specification, authors a fulfillment pattern (fan-out included),
   dry-runs it against a **3-site** sample order item, publishes it, activates
   the CFS and attaches the pattern (``fulfillable`` true).
2. **Fail-closed authorization** — a ``catalogManager``-only user and
   ``galaxy-pm`` (``customerProjectManager``) get **403 on every mutation**
   (service specifications, decomposition rules, fulfillment patterns, dry
   run, pattern attach/detach); reads stay allowed (200).
3. **Idempotent create through the deployed stack** — ``Idempotency-Key``
   through the real DynamoDB idempotency store: a duplicate key returns the
   original result (same id) and creates exactly one resource (spec and
   pattern).
4. **Rule create/activate against the real product-catalog dev API** — a
   product specification with a declared ``bandwidthMbps`` characteristic is
   created through the deployed product-catalog API; a decomposition rule
   targeting active CFS/RFS specs is created (201 draft), activated (200),
   then superseded by version 2 (version 1 retired), and the deterministic
   evaluation expands a 3-site sample per site.
5. **Event leg** — a hub listener registered with the source-prefix query
   ``component=service-catalog`` receives **exactly one envelope per
   transition**: the service-specification ``draft → test`` transition and the
   rule activation that retires its predecessor (two events, one per rule
   version). Each envelope is asserted on ``subject``, ``correlationid`` and
   ``orderid`` absence. Reuses the demo script's handling of the
   EventBridge rule-activation latency (3–12 min in this environment — a
   dedicated probe event proves the rule is active before the events under
   test are published) and the CloudEvents ``detail`` unwrapping.
6. **Unauthenticated 401** — a tokenless request (read and rule creation)
   gets a TMF-shaped 401.
7. **Publish binding (threat-model E1/S2)** — the dedicated service-catalog
   M2M client claiming **another** component's source (``urn:galaxy:
   product-catalog``) at the hub ``/publish`` boundary is rejected **403**
   (real Verified Permissions, not moto); the positive control (its own
   source) is accepted 202.

They are marked ``@pytest.mark.cloud`` and **skip by default** — set
``GALAXY_RUN_CLOUD_TESTS=1`` (and have the dev environment deployed, tasks
9.1/9.2) to run them::

    GALAXY_RUN_CLOUD_TESTS=1 uv run pytest tests/integration/test_service_catalog_dev.py -q

Configuration is resolved from ``infra/cdk-outputs.dev.json`` (the
``Galaxy-dev-ServiceCatalog``, ``Galaxy-dev-EventHub``,
``Galaxy-dev-ProductCatalog``, ``Galaxy-dev-ComponentIdentities`` (ADR-0004
publisher client id) and ``Galaxy-dev-Identity`` stack outputs), exactly like
``tests/integration/test_product_catalog_dev.py``. Secrets (the seeded users'
passwords and the service-catalog M2M client secret) are read from **Secrets
Manager at run time** and never hard-coded (threat model TM-06).

**Throwaway users.** No seeded demo user carries the ``serviceDesigner`` or
``catalogManager`` group, so the suite creates two throwaway Cognito users
(``galaxy-sd-it-<run>`` / ``galaxy-cm-it-<run>``, unique per run) through the
Cognito admin API at run time, signs them in with ``USER_PASSWORD_AUTH`` and
deletes them in teardown. This needs the runner's AWS credentials to hold
``cognito-idp`` admin grants; without them the module skips with a clear
message. (The deploy verification used the same approach with its dedicated
``galaxy-sd-verify`` / ``galaxy-cm-verify`` users.)

Re-runnable against a clean dev state: every throwaway listener uses a unique
consumer id (``scatalog-it-<hex>``) and is unregistered in teardown; the
throwaway users are deleted; throwaway drafts are deleted when their lifecycle
allows. Resources left behind by design (an ``active``/``published``/
``retired`` spec, pattern or rule cannot be deleted — the delete guards; a
``test`` product spec likewise) accumulate in dev exactly as the product-
catalog suite's do.
"""

from __future__ import annotations

import json
import secrets
import string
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
SERVICE_CATALOG_STACK = "Galaxy-dev-ServiceCatalog"
EVENT_HUB_STACK = "Galaxy-dev-EventHub"
PRODUCT_CATALOG_STACK = "Galaxy-dev-ProductCatalog"
COMPONENT_IDENTITIES_STACK = "Galaxy-dev-ComponentIdentities"
IDENTITY_STACK = "Galaxy-dev-Identity"

#: The deployed service-catalog API base path (contract › servers; TMF633 v5).
API_BASE = "/tmf-api/serviceCatalogManagement/v5"
#: The deployed product-catalog API base path (TMF620 v5) — check 4's upstream.
PRODUCT_API_BASE = "/tmf-api/productCatalogManagement/v5"
#: The hub API base path (TMF688 v4) for the event-leg listener registration.
HUB_API_BASE = "/tmf-api/event/v4"

#: The service-catalog M2M client secret (read at run time; never hard-coded).
SERVICE_CATALOG_M2M_SECRET = "galaxy/dev/service-catalog/m2m-client-secret"

#: The required archetype/modifier declaration (add-archetype-registry): the
#: product-catalog create payload now requires ``archetype`` + ``modifiers``.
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

#: The API answers within 30 s; a listener registration alone may take over 20 s.
REQUEST_TIMEOUT_S = 35

#: The event leg's rule-activation probe: a freshly-registered listener's
#: EventBridge rule only matches events published *after* it activates, and
#: activation is variable and slow in this environment (observed 3–12 min);
#: events published before activation are never retroactively delivered. The
#: leg publishes a dedicated probe event (distinct subject) repeatedly until
#: one lands — proving the rule is active — before publishing the events under
#: test. Delivery itself is instant once the rule is active.
RULE_PROBE_TIMEOUT_S = 900
RULE_PROBE_POLL_S = 20
EVENT_POLL_TIMEOUT_S = 150
EVENT_POLL_INTERVAL_S = 5

#: The event-leg listener's consumer id prefix (unique per run; queue
#: ``galaxy-eventhub-<consumerId>``). Matches ^sqs:([a-z][a-z0-9-]{1,39})$.
LISTENER_CONSUMER_PREFIX = "scatalog-it"

#: The throwaway Cognito users' name prefixes (unique per run).
SD_USER_PREFIX = "galaxy-sd-it"
CM_USER_PREFIX = "galaxy-cm-it"


class IntegrationError(AssertionError):
    """A real-AWS integration check failed."""


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def sc_config(identity_config: dict[str, str]) -> dict[str, str]:
    """The deployed service-catalog stack's endpoints and ids (skip if not
    deployed). Resolves the hub, product-catalog and Cognito-pool endpoints
    the checks need alongside the service-catalog API."""
    if not OUTPUTS_FILE.exists():
        pytest.skip(
            f"{OUTPUTS_FILE} not found — deploy Galaxy-dev-ServiceCatalog first"
        )
    data = json.loads(OUTPUTS_FILE.read_text())
    catalog = data.get(SERVICE_CATALOG_STACK)
    if not catalog or not catalog.get("ApiEndpoint"):
        pytest.skip(
            f"{OUTPUTS_FILE} has no '{SERVICE_CATALOG_STACK}' ApiEndpoint — the "
            "service-catalog stack is not deployed yet (task 9.1)"
        )
    hub = data.get(EVENT_HUB_STACK) or {}
    product = data.get(PRODUCT_CATALOG_STACK) or {}
    identities = data.get(COMPONENT_IDENTITIES_STACK) or {}
    identity = data.get(IDENTITY_STACK) or {}
    if not hub.get("EventHubApiUrl"):
        pytest.skip(
            f"{EVENT_HUB_STACK} outputs missing EventHubApiUrl — not fully deployed"
        )
    if not product.get("ApiEndpoint"):
        pytest.skip(
            f"{PRODUCT_CATALOG_STACK} outputs missing ApiEndpoint — check 4's "
            "upstream is not deployed"
        )
    if not identity.get("UserPoolId"):
        pytest.skip(
            f"{IDENTITY_STACK} outputs missing UserPoolId — the throwaway-user "
            "fixture cannot run"
        )
    raw_map = identities.get("PublisherClientIds")
    if not raw_map:
        pytest.skip(
            f"{COMPONENT_IDENTITIES_STACK} outputs missing PublisherClientIds — "
            "deploy it first (ADR-0004 registry)"
        )
    mapping = json.loads(str(raw_map))
    client_id = mapping.get("service-catalog")
    if not client_id:
        pytest.skip("PublisherClientIds has no 'service-catalog' entry")

    api_url = str(catalog["ApiEndpoint"]).rstrip("/")
    hub_url = str(hub["EventHubApiUrl"]).rstrip("/")
    product_url = str(product["ApiEndpoint"]).rstrip("/")
    for url in (api_url, hub_url, product_url):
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
        "hub_url": hub_url,
        "product_api_url": product_url,
        "service_catalog_m2m_client_id": str(client_id),
        "pool_id": str(identity["UserPoolId"]),
        "domain": identity_config["domain"],
        "region": identity_config["region"],
        "web_client_id": identity_config["client_id"],
    }


@pytest.fixture(scope="module")
def aws(sc_config: dict[str, str]) -> dict[str, Any]:
    """The boto3 clients the checks use (lazy import; skip if boto3 absent)."""
    try:
        import boto3
    except ImportError:
        pytest.skip("boto3 is required for the cloud integration tests")
    return {
        "sqs": boto3.client("sqs", region_name=sc_config["region"]),
        "cognito": boto3.client("cognito-idp", region_name=sc_config["region"]),
    }


@pytest.fixture(scope="module")
def sc_m2m_token(sc_config: dict[str, str], secrets_manager: Any) -> str:
    """The dedicated service-catalog M2M client's access token (ADR-0003/0004;
    the secret is read from Secrets Manager at run time)."""
    secret = str(
        secrets_manager.get_secret_value(SecretId=SERVICE_CATALOG_M2M_SECRET)[
            "SecretString"
        ]
    )
    body = urllib.parse.urlencode(
        {
            "grant_type": "client_credentials",
            "client_id": sc_config["service_catalog_m2m_client_id"],
            "client_secret": secret,
        }
    ).encode()
    status, _, raw = _http_request(
        "POST",
        f"https://{sc_config['domain']}/oauth2/token",
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        data=body,
    )
    if status != 200:
        raise IntegrationError(
            f"service-catalog M2M client-credentials grant failed (HTTP {status}): "
            f"{raw.decode(errors='replace')[:300]}"
        )
    token = json.loads(raw).get("access_token")
    if not token:
        raise IntegrationError("M2M token response carried no access_token")
    return str(token)


def _strong_password() -> str:
    """A generated password satisfying the pool's policy (upper, lower, digit,
    symbol; 20 chars). Never hard-coded; never logged."""
    alphabet = string.ascii_letters + string.digits + "!@#$%&*"
    while True:
        candidate = "".join(secrets.choice(alphabet) for _ in range(20))
        if (
            any(c.islower() for c in candidate)
            and any(c.isupper() for c in candidate)
            and any(c.isdigit() for c in candidate)
            and any(c in "!@#$%&*" for c in candidate)
        ):
            return candidate


def _ensure_test_user(cognito: Any, pool_id: str, username: str, group: str) -> str:
    """Create (or reuse) a throwaway Cognito user in ``group`` with a generated
    password; return the password for the sign-in. Skips the module when the
    runner's credentials lack the admin grants or the group is missing."""
    from botocore.exceptions import ClientError

    password = _strong_password()
    try:
        cognito.admin_create_user(
            UserPoolId=pool_id,
            Username=username,
            TemporaryPassword=password,
            UserAttributes=[
                {"Name": "email", "Value": f"{username}@galaxy-dev.example"}
            ],
        )
    except ClientError as exc:
        code = exc.response.get("Error", {}).get("Code", "")
        if code == "UsernameExistsException":
            pass  # Re-run collision on a unique-per-run name: reuse it.
        elif code in (
            "AccessDenied",
            "UnauthorizedOperation",
            "InvalidActivationException",
        ):
            pytest.skip(
                f"cannot create the throwaway Cognito user ({code}) — the runner's "
                "AWS credentials need cognito-idp admin grants (AdminCreateUser)"
            )
        else:
            raise IntegrationError(f"admin_create_user failed ({code}): {exc}") from exc
    try:
        cognito.admin_set_user_password(
            UserPoolId=pool_id, Username=username, Password=password, Permanent=True
        )
        cognito.admin_add_user_to_group(
            UserPoolId=pool_id, Username=username, GroupName=group
        )
    except ClientError as exc:
        code = exc.response.get("Error", {}).get("Code", "")
        if code in ("ResourceNotFoundException", "GroupDoesNotExistException"):
            pytest.skip(
                f"Cognito group {group!r} not found in the pool — deploy the "
                "component stack that owns it first"
            )
        raise IntegrationError(f"user setup failed ({code}): {exc}") from exc
    return password


def _delete_test_user(cognito: Any, pool_id: str, username: str) -> None:
    """Teardown: delete the throwaway user (best effort — a leaked user is
    disabled, password-only and group-scoped, but clean anyway)."""
    from botocore.exceptions import ClientError

    try:
        cognito.admin_delete_user(UserPoolId=pool_id, Username=username)
    except ClientError:
        pass


def _sign_in(sc_config: dict[str, str], username: str, password: str) -> str:
    from cognito_auth import SignInError, sign_in

    try:
        result = sign_in(
            username, password, sc_config["web_client_id"], sc_config["region"]
        )
    except SignInError as exc:
        raise IntegrationError(f"sign-in as {username} failed: {exc}") from exc
    token = result.get("AccessToken")
    if not token:
        raise IntegrationError(f"sign-in as {username} returned no access token")
    return str(token)


@pytest.fixture(scope="module")
def sd_token(sc_config: dict[str, str], aws: dict[str, Any]) -> Any:
    """A throwaway ``serviceDesigner`` user's access token (created at run
    time; deleted in teardown)."""
    run = uuid.uuid4().hex[:8]
    username = f"{SD_USER_PREFIX}-{run}"
    password = _ensure_test_user(
        aws["cognito"], sc_config["pool_id"], username, "serviceDesigner"
    )
    token = _sign_in(sc_config, username, password)
    yield token
    _delete_test_user(aws["cognito"], sc_config["pool_id"], username)


@pytest.fixture(scope="module")
def cm_token(sc_config: dict[str, str], aws: dict[str, Any]) -> Any:
    """A throwaway ``catalogManager``-only user's access token (created at run
    time; deleted in teardown)."""
    run = uuid.uuid4().hex[:8]
    username = f"{CM_USER_PREFIX}-{run}"
    password = _ensure_test_user(
        aws["cognito"], sc_config["pool_id"], username, "catalogManager"
    )
    token = _sign_in(sc_config, username, password)
    yield token
    _delete_test_user(aws["cognito"], sc_config["pool_id"], username)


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


def _call(
    base_url: str,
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
        method, base_url + path, headers=headers, data=data
    )
    try:
        parsed: Any = json.loads(raw) if raw else None
    except json.JSONDecodeError:
        parsed = raw.decode(errors="replace")
    return status, parsed, resp_headers


def sc_call(
    cfg: dict[str, str],
    method: str,
    path: str,
    **kwargs: Any,
) -> tuple[int, Any, dict[str, str]]:
    """Call the deployed service-catalog API."""
    return _call(cfg["api_url"], method, path, **kwargs)


def product_call(
    cfg: dict[str, str],
    method: str,
    path: str,
    **kwargs: Any,
) -> tuple[int, Any, dict[str, str]]:
    """Call the deployed product-catalog API (check 4's upstream)."""
    return _call(cfg["product_api_url"], method, path, **kwargs)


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
    return _call(
        cfg["hub_url"],
        method,
        path,
        token=token,
        body=body,
        idempotency_key=idempotency_key,
    )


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
    """Publish a rule-activation probe from the service-catalog source (the
    listener's filter is the source prefix ``component=service-catalog``).
    Returns the probe's subject."""
    probe_subject = f"sc-it-probe-{run_id}-{attempt}"
    probe_id = str(uuid.uuid4())
    probe_correlation = str(uuid.uuid4())
    envelope = {
        "specversion": "1.0",
        "id": probe_id,
        "source": "urn:galaxy:service-catalog",
        "type": "galaxy.service-catalog.RuleActivationProbeEvent",
        "subject": probe_subject,
        "datacontenttype": "application/json",
        "correlationid": probe_correlation,
        "data": {
            "eventId": probe_id,
            "eventTime": datetime.now(UTC).isoformat(),
            "eventType": "RuleActivationProbeEvent",
            "correlationId": probe_correlation,
            "event": {"probe": True},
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


def _retry(attempts: int, initial: str, coeff: float, maximum: str) -> dict[str, Any]:
    return {
        "maxAttempts": attempts,
        "initialInterval": initial,
        "backoffCoefficient": coeff,
        "maxInterval": maximum,
    }


_ONCE = _retry(1, "PT1S", 1, "PT1S")


#: The check-1 pattern: design (OSO) → fan-out secure-sites (per site) →
#: notify. Modeled on the seeded Act-1 pattern (a known-valid document).
def _it_pattern_steps() -> list[dict[str, Any]]:
    return [
        {
            "id": "design",
            "kind": "callSystem",
            "system": "oso",
            "operation": "createDesign",
            "completionMode": "callback",
            "dependsOn": [],
            "retryPolicy": _retry(3, "PT5S", 2, "PT1M"),
            "timeout": "P2D",
            "jeopardyAfter": "P1D",
            "ponr": False,
        },
        {
            "id": "secure-sites",
            "kind": "fanOut",
            "repeats": ["secure-site"],
            "dependsOn": ["design"],
            "retryPolicy": _ONCE,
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
            "retryPolicy": _retry(3, "PT10S", 2, "PT2M"),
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
            "retryPolicy": _ONCE,
            "timeout": "P3D",
            "ponr": False,
        },
    ]


_BANDWIDTH_CHARACTERISTIC: dict[str, Any] = {
    "name": "bandwidthMbps",
    "valueType": "integer",
    "required": True,
    "constraints": {"minValue": 10, "maxValue": 1000},
}


def _create_spec(
    cfg: dict[str, str],
    token: str,
    name: str,
    role: str,
    *,
    with_bandwidth: bool = False,
) -> str:
    """Create a service specification (draft) and return its id."""
    body: dict[str, Any] = {
        "name": name,
        "description": "task 7.7 real-AWS integration check",
        "serviceRole": role,
    }
    if with_bandwidth:
        body["characteristics"] = [_BANDWIDTH_CHARACTERISTIC]
    status, parsed, _ = sc_call(
        cfg,
        "POST",
        f"{API_BASE}/serviceSpecification",
        token=token,
        body=body,
        idempotency_key=str(uuid.uuid4()),
    )
    assert status == 201, (
        f"setup create of {role} spec returned HTTP {status}: {tmf_error_detail(parsed)}"
    )
    return str(parsed["id"])


def _transition_spec(
    cfg: dict[str, str],
    token: str,
    spec_id: str,
    target: str,
    *,
    correlation_id: str | None = None,
) -> None:
    status, parsed, _ = sc_call(
        cfg,
        "PATCH",
        f"{API_BASE}/serviceSpecification/{spec_id}",
        token=token,
        body={"lifecycleStatus": target},
        content_type="application/merge-patch+json",
        correlation_id=correlation_id,
    )
    assert status == 200, (
        f"spec transition to {target} returned HTTP {status}: {tmf_error_detail(parsed)}"
    )


def _activate_spec(cfg: dict[str, str], token: str, spec_id: str) -> None:
    """Walk a fresh spec draft → test → active."""
    _transition_spec(cfg, token, spec_id, "test")
    _transition_spec(cfg, token, spec_id, "active")


def _create_product_spec(cfg: dict[str, str], token: str, name: str) -> str:
    """Create a product specification (declares ``bandwidthMbps``) through the
    deployed product-catalog API and move it to ``test`` (rule activation
    requires the product spec version to be ``test`` or ``active``)."""
    status, parsed, _ = product_call(
        cfg,
        "POST",
        f"{PRODUCT_API_BASE}/productSpecification",
        token=token,
        body={
            "name": name,
            "description": "task 7.7 rule-check upstream",
            "characteristics": [_BANDWIDTH_CHARACTERISTIC],
            **_MANAGED_HARDWARE_DECLARATION,
        },
        idempotency_key=str(uuid.uuid4()),
    )
    assert status == 201, (
        f"product-spec create returned HTTP {status}: {tmf_error_detail(parsed)}"
    )
    spec_id = str(parsed["id"])
    status2, parsed2, _ = product_call(
        cfg,
        "PATCH",
        f"{PRODUCT_API_BASE}/productSpecification/{spec_id}",
        token=token,
        body={"lifecycleStatus": "test"},
        content_type="application/merge-patch+json",
    )
    assert status2 == 200, (
        f"product-spec draft→test returned HTTP {status2}: {tmf_error_detail(parsed2)}"
    )
    return spec_id


def _rule_body(product_spec_id: str, cfs_id: str, rfs_id: str) -> dict[str, Any]:
    return {
        "productSpecificationVersionId": product_spec_id,
        "condition": [
            {
                "characteristic": "bandwidthMbps",
                "op": "between",
                "value": {"min": 100, "max": 1000},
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


def _create_rule(
    cfg: dict[str, str], token: str, product_spec_id: str, cfs_id: str, rfs_id: str
) -> dict[str, Any]:
    status, parsed, _ = sc_call(
        cfg,
        "POST",
        f"{API_BASE}/decompositionRule",
        token=token,
        body=_rule_body(product_spec_id, cfs_id, rfs_id),
        idempotency_key=str(uuid.uuid4()),
    )
    assert status == 201, (
        f"rule create returned HTTP {status}: {tmf_error_detail(parsed)}"
    )
    return parsed


def _activate_rule(
    cfg: dict[str, str],
    token: str,
    rule_id: str,
    *,
    correlation_id: str | None = None,
) -> dict[str, Any]:
    status, parsed, _ = sc_call(
        cfg,
        "PATCH",
        f"{API_BASE}/decompositionRule/{rule_id}",
        token=token,
        body={"lifecycleStatus": "active"},
        content_type="application/merge-patch+json",
        correlation_id=correlation_id,
    )
    assert status == 200, (
        f"rule activation returned HTTP {status}: {tmf_error_detail(parsed)}"
    )
    return parsed


def _setup_rule_chain(
    cfg: dict[str, str], sd: str, admin: str, run: str, *, versions: int
) -> dict[str, str]:
    """Set up the shared state the rule checks need: a product spec (test),
    active CFS/RFS specs and ``versions`` activated rule versions (each
    retiring its predecessor). Returns the ids."""
    product_spec_id = _create_product_spec(cfg, admin, f"IT Rule Product {run}")
    cfs_id = _create_spec(cfg, sd, f"IT Rule CFS {run}", "CFS", with_bandwidth=True)
    rfs_id = _create_spec(cfg, sd, f"IT Rule RFS {run}", "RFS")
    _activate_spec(cfg, sd, cfs_id)
    _activate_spec(cfg, sd, rfs_id)
    rule_ids: list[str] = []
    for _ in range(versions):
        rule = _create_rule(cfg, sd, product_spec_id, cfs_id, rfs_id)
        _activate_rule(cfg, sd, str(rule["id"]))
        rule_ids.append(str(rule["id"]))
    return {
        "product_spec_id": product_spec_id,
        "cfs_id": cfs_id,
        "rfs_id": rfs_id,
        "rule_ids": ",".join(rule_ids),
    }


# ---------------------------------------------------------------------------
# Check 6 — unauthenticated 401
# ---------------------------------------------------------------------------


def test_unauthenticated_call_is_tmf_401(sc_config: dict[str, str]) -> None:
    """Task 7.7 (6): a tokenless request gets a TMF-shaped 401 — on a read and
    on a decomposition-rule creation (the spec's *Unauthenticated caller*
    scenario). Spec: *Catalog mutations require the service-designer role*."""
    status, body, _ = sc_call(sc_config, "GET", f"{API_BASE}/serviceSpecification")
    _assert_tmf_error(status, body, 401, "unauthenticated GET /serviceSpecification")

    status, body, _ = sc_call(
        sc_config,
        "POST",
        f"{API_BASE}/decompositionRule",
        body=_rule_body(str(uuid.uuid4()), str(uuid.uuid4()), str(uuid.uuid4())),
        idempotency_key=str(uuid.uuid4()),
    )
    _assert_tmf_error(status, body, 401, "unauthenticated POST /decompositionRule")


# ---------------------------------------------------------------------------
# Check 1 — the full designer flow (CFS + RFS, pattern, dry run 3 sites,
# publish, activate, attach)
# ---------------------------------------------------------------------------


def test_service_designer_full_flow__cfs_rfs_pattern_dryrun_publish_activate_attach(
    sc_config: dict[str, str], sd_token: str
) -> None:
    """Task 7.7 (1): a ``serviceDesigner`` creates a CFS and an RFS service
    specification, authors a fulfillment pattern, dry-runs it against a 3-site
    sample, publishes it, activates the CFS and attaches the pattern. Spec:
    *Create a customer-facing service specification*, *Valid lifecycle
    progression*, *Compose and store a pattern*, *Dry run expands fan-out per
    site*, *Valid progression to published*, *Attaching a published pattern
    makes the specification fulfillable*, *Service designer is authorized*."""
    cfg = sc_config
    run = uuid.uuid4().hex[:8]

    # 1. Create the CFS (with the constrained characteristic) → 201 + Location.
    cfs_body: dict[str, Any] = {
        "name": f"IT SD-WAN CFS {run}",
        "description": "task 7.7 full-flow CFS",
        "serviceRole": "CFS",
        "characteristics": [_BANDWIDTH_CHARACTERISTIC],
    }
    status, parsed, headers = sc_call(
        cfg,
        "POST",
        f"{API_BASE}/serviceSpecification",
        token=sd_token,
        body=cfs_body,
        idempotency_key=str(uuid.uuid4()),
    )
    assert status == 201, (
        f"CFS create returned HTTP {status}: {tmf_error_detail(parsed)}"
    )
    assert headers.get("Location") or headers.get("location"), "201 must carry Location"
    cfs_id = str(parsed["id"])
    assert parsed.get("@type") == "ServiceSpecification"
    assert parsed.get("href"), "the resource must carry href"
    assert parsed.get("serviceRole") == "CFS"
    assert parsed.get("version") == 1
    assert parsed.get("lifecycleStatus") == "draft"
    assert parsed.get("fulfillable") is False, "a fresh spec is not fulfillable"

    # 2. Create the RFS → 201 draft.
    rfs_id = _create_spec(cfg, sd_token, f"IT Edge Activation {run}", "RFS")

    # 3. Lifecycle: both draft → test → active.
    _activate_spec(cfg, sd_token, cfs_id)
    _activate_spec(cfg, sd_token, rfs_id)
    status, parsed, _ = sc_call(
        cfg, "GET", f"{API_BASE}/serviceSpecification/{cfs_id}", token=sd_token
    )
    assert status == 200 and parsed.get("lifecycleStatus") == "active"

    # 4. Author the pattern (fan-out included) → 201 draft version 1.
    status, parsed, _ = sc_call(
        cfg,
        "POST",
        f"{API_BASE}/fulfillmentPattern",
        token=sd_token,
        body={
            "name": f"IT SD-WAN fulfillment {run}",
            "serviceSpecification": {"id": cfs_id},
            "dslVersion": "1.0",
            "steps": _it_pattern_steps(),
        },
        idempotency_key=str(uuid.uuid4()),
    )
    assert status == 201, (
        f"pattern create returned HTTP {status}: {tmf_error_detail(parsed)}"
    )
    pattern_id = str(parsed["id"])
    assert parsed.get("version") == 1
    assert parsed.get("lifecycleStatus") == "draft"
    assert parsed.get("stepCount") == 4
    assert parsed.get("dryRunValidated") is False

    # 5. draft → test.
    status, parsed, _ = sc_call(
        cfg,
        "PATCH",
        f"{API_BASE}/fulfillmentPattern/{pattern_id}",
        token=sd_token,
        body={"lifecycleStatus": "test"},
        content_type="application/merge-patch+json",
    )
    assert status == 200, (
        f"pattern draft→test returned HTTP {status}: {tmf_error_detail(parsed)}"
    )
    assert parsed.get("lifecycleStatus") == "test"

    # 6. Dry run against a 3-site sample → 200; the fan-out expands per site.
    status, preview, _ = sc_call(
        cfg,
        "POST",
        f"{API_BASE}/fulfillmentPattern/{pattern_id}/dryRun",
        token=sd_token,
        body={
            "sampleOrderItem": {
                "productSpecificationVersionId": str(uuid.uuid4()),
                "characteristics": {"bandwidthMbps": 500},
                "sites": [{"id": "site-A"}, {"id": "site-B"}, {"id": "site-C"}],
            }
        },
    )
    assert status == 200, f"dry run returned HTTP {status}: {tmf_error_detail(preview)}"
    items = preview.get("items") or []
    assert preview.get("itemCount") == len(items) == 6, (
        f"expected 6 preview items (design + join + 3× secure-site + notify), "
        f"got {preview.get('itemCount')}: {items!r}"
    )
    per_site = [i for i in items if i.get("stepId") == "secure-site"]
    assert {i.get("siteId") for i in per_site} == {"site-A", "site-B", "site-C"}, (
        f"the fan-out step must expand once per site: {per_site!r}"
    )
    join = next((i for i in items if i.get("stepId") == "secure-sites"), None)
    assert join is not None and join.get("siteId") is None, (
        "the fan-out join item must be present with a null siteId"
    )
    design = next((i for i in items if i.get("stepId") == "design"), None)
    assert design is not None and design.get("ponr") is False
    assert design.get("jeopardyAfter") == "P1D"

    # 7. test → published (the dry run satisfied the publication gate).
    status, parsed, _ = sc_call(
        cfg,
        "PATCH",
        f"{API_BASE}/fulfillmentPattern/{pattern_id}",
        token=sd_token,
        body={"lifecycleStatus": "published"},
        content_type="application/merge-patch+json",
    )
    assert status == 200, (
        f"pattern test→published returned HTTP {status}: {tmf_error_detail(parsed)}"
    )
    assert parsed.get("lifecycleStatus") == "published"

    # 8. Attach the published pattern to the active CFS → fulfillable true.
    status, parsed, _ = sc_call(
        cfg,
        "PUT",
        f"{API_BASE}/serviceSpecification/{cfs_id}/fulfillmentPatternRef",
        token=sd_token,
        body={"id": pattern_id},
    )
    assert status == 200, (
        f"pattern attach returned HTTP {status}: {tmf_error_detail(parsed)}"
    )
    assert parsed.get("fulfillable") is True
    ref = parsed.get("fulfillmentPatternRef") or {}
    assert str(ref.get("id")) == pattern_id

    # 9. The read-back reports the reference and fulfillable true.
    status, parsed, _ = sc_call(
        cfg, "GET", f"{API_BASE}/serviceSpecification/{cfs_id}", token=sd_token
    )
    assert status == 200
    assert parsed.get("fulfillable") is True
    assert str((parsed.get("fulfillmentPatternRef") or {}).get("id")) == pattern_id

    # No cleanup: an active spec and a published pattern are not deletable by
    # design (the delete guards); they remain as dev-environment demo content
    # alongside the seeded ones.


# ---------------------------------------------------------------------------
# Check 2 — catalogManager-only and galaxy-pm get 403 on every mutation
# ---------------------------------------------------------------------------


def test_catalog_manager_only_and_pm_get_403_on_every_mutation(
    sc_config: dict[str, str], sd_token: str, cm_token: str, pm_token: str
) -> None:
    """Task 7.7 (2): a ``catalogManager``-only user and ``galaxy-pm`` get 403
    on **every** mutation (service specifications, decomposition rules,
    fulfillment patterns, dry run, pattern attach/detach); reads stay allowed.
    Spec: *Caller without the role is forbidden*, *Any authenticated caller
    can read*."""
    cfg = sc_config
    run = uuid.uuid4().hex[:8]

    # Setup (serviceDesigner): a draft spec to mutate/delete against.
    spec_id = _create_spec(cfg, sd_token, f"IT Denied Spec {run}", "CFS")

    missing_uuid = str(uuid.uuid4())
    mutations: list[tuple[str, str, Any, str | None, str | None]] = [
        # (method, path, body, content_type, idempotency_key_required)
        (
            "POST",
            f"{API_BASE}/serviceSpecification",
            {"name": f"IT Denied Create {run}", "serviceRole": "CFS"},
            "application/json",
            True,
        ),
        (
            "PATCH",
            f"{API_BASE}/serviceSpecification/{spec_id}",
            {"lifecycleStatus": "test"},
            "application/merge-patch+json",
            None,
        ),
        ("DELETE", f"{API_BASE}/serviceSpecification/{spec_id}", None, None, None),
        (
            "POST",
            f"{API_BASE}/decompositionRule",
            _rule_body(missing_uuid, missing_uuid, missing_uuid),
            "application/json",
            True,
        ),
        (
            "PATCH",
            f"{API_BASE}/decompositionRule/{missing_uuid}",
            {"lifecycleStatus": "active"},
            "application/merge-patch+json",
            None,
        ),
        ("DELETE", f"{API_BASE}/decompositionRule/{missing_uuid}", None, None, None),
        (
            "POST",
            f"{API_BASE}/fulfillmentPattern",
            {
                "name": f"IT Denied Pattern {run}",
                "serviceSpecification": {"id": spec_id},
                "dslVersion": "1.0",
                "steps": [
                    {
                        "id": "notify",
                        "kind": "manualTask",
                        "assigneeRole": "orderOperations",
                        "taskType": "notifyCustomer",
                        "dependsOn": [],
                        "retryPolicy": _ONCE,
                        "timeout": "P3D",
                        "ponr": False,
                    }
                ],
            },
            "application/json",
            True,
        ),
        (
            "PATCH",
            f"{API_BASE}/fulfillmentPattern/{missing_uuid}",
            {"lifecycleStatus": "test"},
            "application/merge-patch+json",
            None,
        ),
        ("DELETE", f"{API_BASE}/fulfillmentPattern/{missing_uuid}", None, None, None),
        (
            "POST",
            f"{API_BASE}/fulfillmentPattern/{missing_uuid}/dryRun",
            {
                "sampleOrderItem": {
                    "productSpecificationVersionId": missing_uuid,
                    "characteristics": {},
                    "sites": [],
                }
            },
            "application/json",
            None,
        ),
        (
            "PUT",
            f"{API_BASE}/serviceSpecification/{spec_id}/fulfillmentPatternRef",
            {"id": missing_uuid},
            "application/json",
            None,
        ),
        (
            "DELETE",
            f"{API_BASE}/serviceSpecification/{spec_id}/fulfillmentPatternRef",
            None,
            None,
            None,
        ),
    ]

    for label, token in (("catalogManager-only", cm_token), ("galaxy-pm", pm_token)):
        for method, path, body, content_type, needs_idem in mutations:
            kwargs: dict[str, Any] = {"token": token}
            if body is not None:
                kwargs["body"] = body
                kwargs["content_type"] = content_type or "application/json"
            if needs_idem:
                kwargs["idempotency_key"] = str(uuid.uuid4())
            status, parsed, _ = sc_call(cfg, method, path, **kwargs)
            _assert_tmf_error(status, parsed, 403, f"{label} {method} {path}")

    # Reads stay allowed for both callers (authentication only).
    for label, token in (("catalogManager-only", cm_token), ("galaxy-pm", pm_token)):
        status, _, _ = sc_call(
            cfg, "GET", f"{API_BASE}/serviceSpecification", token=token
        )
        assert status == 200, f"{label} read returned HTTP {status} — expected 200"

    # Nothing changed: the draft spec still exists and is still draft.
    status, parsed, _ = sc_call(
        cfg, "GET", f"{API_BASE}/serviceSpecification/{spec_id}", token=sd_token
    )
    assert status == 200, "the denied mutations must not have deleted the spec"
    assert parsed.get("lifecycleStatus") == "draft", (
        "the denied mutations must not have transitioned the spec"
    )

    # Cleanup: the draft spec is deletable.
    status, _, _ = sc_call(
        cfg, "DELETE", f"{API_BASE}/serviceSpecification/{spec_id}", token=sd_token
    )
    assert status == 204, f"cleanup delete returned HTTP {status}"


# ---------------------------------------------------------------------------
# Check 3 — idempotent create through the deployed stack
# ---------------------------------------------------------------------------


def test_idempotent_create_through_deployed_stack(
    sc_config: dict[str, str], sd_token: str
) -> None:
    """Task 7.7 (3): creation with ``Idempotency-Key`` through the deployed
    stack (the real DynamoDB idempotency store — the IAM grants moto cannot):
    a duplicate key returns the original result and creates exactly one
    resource, for both service specifications and patterns. Spec:
    *Re-submission with the same key*."""
    cfg = sc_config
    run = uuid.uuid4().hex[:8]
    name = f"IT Idempotency Spec {run}"
    idem_key = str(uuid.uuid4())
    body = {
        "name": name,
        "description": "task 7.7 idempotency check",
        "serviceRole": "CFS",
    }

    status, parsed, _ = sc_call(
        cfg,
        "POST",
        f"{API_BASE}/serviceSpecification",
        token=sd_token,
        body=body,
        idempotency_key=idem_key,
    )
    assert status == 201, f"create returned HTTP {status}: {tmf_error_detail(parsed)}"
    spec_id = str(parsed["id"])

    # Duplicate key → the original result (same status, same resource id).
    status2, parsed2, _ = sc_call(
        cfg,
        "POST",
        f"{API_BASE}/serviceSpecification",
        token=sd_token,
        body=body,
        idempotency_key=idem_key,
    )
    assert status2 == 201, (
        f"duplicate-key create returned HTTP {status2} — expected 201 (original "
        f"result): {tmf_error_detail(parsed2)}"
    )
    assert str(parsed2["id"]) == spec_id, "duplicate key created a SECOND specification"

    # Exactly one specification exists for that request.
    status3, listed, _ = sc_call(
        cfg,
        "GET",
        f"{API_BASE}/serviceSpecification?name={urllib.parse.quote(name)}&limit=1000",
        token=sd_token,
    )
    assert status3 == 200
    assert isinstance(listed, list) and len(listed) == 1, (
        f"expected exactly one specification for the request, got "
        f"{len(listed) if isinstance(listed, list) else listed!r}"
    )

    # The same holds for pattern creation (the FP requirement).
    pattern_key = str(uuid.uuid4())
    pattern_body = {
        "name": f"IT Idempotency Pattern {run}",
        "serviceSpecification": {"id": spec_id},
        "dslVersion": "1.0",
        "steps": [
            {
                "id": "notify",
                "kind": "manualTask",
                "assigneeRole": "orderOperations",
                "taskType": "notifyCustomer",
                "dependsOn": [],
                "retryPolicy": _ONCE,
                "timeout": "P3D",
                "ponr": False,
            }
        ],
    }
    status4, pattern, _ = sc_call(
        cfg,
        "POST",
        f"{API_BASE}/fulfillmentPattern",
        token=sd_token,
        body=pattern_body,
        idempotency_key=pattern_key,
    )
    assert status4 == 201, (
        f"pattern create returned HTTP {status4}: {tmf_error_detail(pattern)}"
    )
    pattern_id = str(pattern["id"])
    status5, pattern2, _ = sc_call(
        cfg,
        "POST",
        f"{API_BASE}/fulfillmentPattern",
        token=sd_token,
        body=pattern_body,
        idempotency_key=pattern_key,
    )
    assert status5 == 201, (
        f"duplicate-key pattern create returned HTTP {status5}: "
        f"{tmf_error_detail(pattern2)}"
    )
    assert str(pattern2["id"]) == pattern_id, "duplicate key created a SECOND pattern"
    status6, patterns, _ = sc_call(
        cfg,
        "GET",
        f"{API_BASE}/fulfillmentPattern?serviceSpecificationId={spec_id}&limit=1000",
        token=sd_token,
    )
    assert status6 == 200
    assert isinstance(patterns, list) and len(patterns) == 1, (
        f"expected exactly one pattern version for the spec, got "
        f"{len(patterns) if isinstance(patterns, list) else patterns!r}"
    )

    # Cleanup: both are still draft → deletable (pattern first: the spec is
    # referenced by it).
    status7, _, _ = sc_call(
        cfg, "DELETE", f"{API_BASE}/fulfillmentPattern/{pattern_id}", token=sd_token
    )
    assert status7 == 204, f"cleanup pattern delete returned HTTP {status7}"
    status8, _, _ = sc_call(
        cfg, "DELETE", f"{API_BASE}/serviceSpecification/{spec_id}", token=sd_token
    )
    assert status8 == 204, f"cleanup spec delete returned HTTP {status8}"


# ---------------------------------------------------------------------------
# Check 4 — rule create/activate against the real product-catalog dev API
# ---------------------------------------------------------------------------


def test_rule_create_and_activate_against_real_product_catalog(
    sc_config: dict[str, str], sd_token: str, admin_token: str
) -> None:
    """Task 7.7 (4): a decomposition rule is created and activated against the
    **real** product-catalog dev API (the cross-component read with the
    caller's forwarded bearer — ADR-0005): a product specification declaring
    ``bandwidthMbps`` is created through the deployed product-catalog API; the
    rule targeting active CFS/RFS specs is stored (201 draft), activated
    (200), then superseded by version 2 (version 1 retired — exactly one
    active), and the deterministic evaluation expands a 3-site sample per site.
    Spec: *Save a valid decomposition rule*, *Activating a new version retires
    the previous one*, *Same input decomposes identically*, *Per-site target
    expands per site*."""
    cfg = sc_config
    run = uuid.uuid4().hex[:8]

    state = _setup_rule_chain(cfg, sd_token, admin_token, run, versions=2)
    product_spec_id = state["product_spec_id"]
    cfs_id, rfs_id = state["cfs_id"], state["rfs_id"]
    rule_ids = state["rule_ids"].split(",")
    v1_id, v2_id = rule_ids[0], rule_ids[1]

    # Version 1 is retired by version 2's activation; exactly one active.
    status, v1, _ = sc_call(
        cfg, "GET", f"{API_BASE}/decompositionRule/{v1_id}", token=sd_token
    )
    assert status == 200 and v1.get("lifecycleStatus") == "retired", (
        f"rule v1 must be retired after v2's activation: {v1!r}"
    )
    status, v2, _ = sc_call(
        cfg, "GET", f"{API_BASE}/decompositionRule/{v2_id}", token=sd_token
    )
    assert status == 200 and v2.get("lifecycleStatus") == "active"
    assert v2.get("versionNumber") == 2

    status, active_rules, _ = sc_call(
        cfg,
        "GET",
        f"{API_BASE}/decompositionRule?productSpecificationVersionId={product_spec_id}"
        f"&lifecycleStatus=active&limit=1000",
        token=sd_token,
    )
    assert (
        status == 200 and isinstance(active_rules, list) and len(active_rules) == 1
    ), (
        f"exactly one active rule version must exist, got "
        f"{len(active_rules) if isinstance(active_rules, list) else active_rules!r}"
    )

    # The deterministic evaluation: 3 sites, bandwidthMbps 500 → MATCHED with
    # the CFS expanded per site (3) and the RFS once per item.
    evaluation_body = {
        "productSpecificationVersionId": product_spec_id,
        "characteristics": {"bandwidthMbps": 500},
        "sites": [{"id": "site-A"}, {"id": "site-B"}, {"id": "site-C"}],
    }
    status, first, _ = sc_call(
        cfg,
        "POST",
        f"{API_BASE}/decompositionEvaluation",
        token=sd_token,
        body=evaluation_body,
    )
    assert status == 200, (
        f"evaluation returned HTTP {status}: {tmf_error_detail(first)}"
    )
    assert first.get("outcome") == "MATCHED"
    assert str(first.get("ruleVersionId")) == v2_id
    assert first.get("ruleVersionNumber") == 2
    results = first.get("results") or []
    cfs_results = [r for r in results if r.get("serviceSpecificationId") == cfs_id]
    rfs_results = [r for r in results if r.get("serviceSpecificationId") == rfs_id]
    assert {r.get("siteId") for r in cfs_results} == {"site-A", "site-B", "site-C"}, (
        f"the per-site CFS target must expand once per site: {cfs_results!r}"
    )
    assert len(rfs_results) == 1 and rfs_results[0].get("siteId") is None, (
        f"the per-item RFS target must appear exactly once: {rfs_results!r}"
    )

    # Same input decomposes identically (determinism on real AWS).
    status, second, _ = sc_call(
        cfg,
        "POST",
        f"{API_BASE}/decompositionEvaluation",
        token=sd_token,
        body=evaluation_body,
    )
    assert status == 200 and second == first, (
        "the same input must decompose identically"
    )

    # No cleanup: active/retired rules, active specs and the test-state product
    # spec are not deletable by design; they remain as dev demo content.


# ---------------------------------------------------------------------------
# Check 5 — the event leg (exactly one envelope per transition)
# ---------------------------------------------------------------------------


def test_event_leg_listener_receives_one_envelope_per_transition(
    sc_config: dict[str, str],
    aws: dict[str, Any],
    sd_token: str,
    admin_token: str,
    sc_m2m_token: str,
) -> None:
    """Task 7.7 (5): a hub listener registered with the source-prefix query
    ``component=service-catalog`` receives **exactly one envelope per
    transition** — the service-specification ``draft → test`` transition and
    the rule activation that retires its predecessor (two events, one per rule
    version) — each with the version id as ``subject``, the request's
    ``correlationid`` and **no** ``orderid``. Spec: *A registered listener
    receives the event*, *Service specification activation publishes an
    event*, *Activation that retires a predecessor publishes both events*.

    The listener registers with the source-prefix query ``component=service-
    catalog`` (the filter the deploy verification proved reliable in this
    EventBridge environment — see the task-7.2 finding in
    ``test_product_catalog_dev.py``); the delivered envelopes are asserted to
    be exactly the contracted event types."""
    cfg = sc_config
    run = uuid.uuid4().hex[:8]
    sqs = aws["sqs"]

    # 1. Setup BEFORE the listener is registered (its events are not captured):
    #    product spec, active CFS/RFS and rule v1 activated. The predecessor
    #    retirement (v1 → retired when v2 activates) is deliberately done
    #    AFTER the listener is live (step 4) so both of its events are
    #    delivered to this listener.
    state = _setup_rule_chain(cfg, sd_token, admin_token, run, versions=1)
    product_spec_id = state["product_spec_id"]
    v1_id = state["rule_ids"].split(",")[0]

    # A fresh spec (draft) whose draft→test transition is the event under test.
    watched_spec_id = _create_spec(cfg, sd_token, f"IT Event Leg Spec {run}", "CFS")

    # 2. Register the hub listener (source-prefix query).
    #    EventBridge sometimes takes longer than the hub waits to activate a
    #    rule. SQS blocks a deleted queue name for 60 s, so each attempt needs
    #    a new consumer name.
    for attempt in range(4):
        consumer_id = f"{LISTENER_CONSUMER_PREFIX}-{run}-{attempt}"
        try:
            subscription_id = _register_listener(
                cfg, admin_token, consumer_id, "component=service-catalog"
            )
            break
        except IntegrationError:
            if attempt == 3:
                raise
    queue_name = f"galaxy-eventhub-{consumer_id}"
    try:
        queue_url = sqs.get_queue_url(QueueName=queue_name)["QueueUrl"]

        # 2b. Wait for the new EventBridge rule to ACTIVATE before publishing
        #     the events under test (a fresh rule only matches events published
        #     after it activates; activation is observed 3–12 min here). A
        #     dedicated probe (distinct subject, published with the
        #     service-catalog M2M token — the publish binding requires it)
        #     proves the rule is active.
        probe_receipt: str | None = None
        attempts = 0
        probe_deadline = time.monotonic() + RULE_PROBE_TIMEOUT_S
        while time.monotonic() < probe_deadline and probe_receipt is None:
            attempts += 1
            probe_subject = _publish_probe(cfg, sc_m2m_token, run, attempts)
            probe_receipt = _wait_for_probe(
                aws, queue_url, probe_subject, RULE_PROBE_POLL_S
            )
        assert probe_receipt is not None, (
            f"rule-activation probe was not delivered to {queue_name} within "
            f"{RULE_PROBE_TIMEOUT_S}s ({attempts} attempts) — the EventBridge "
            "rule did not activate"
        )
        sqs.delete_message(QueueUrl=queue_url, ReceiptHandle=probe_receipt)

        # 3. Transition 1: the watched spec draft → test with a known
        #    correlation id → exactly one ServiceSpecificationStateChangeEvent.
        spec_correlation = str(uuid.uuid4())
        _transition_spec(
            cfg, sd_token, watched_spec_id, "test", correlation_id=spec_correlation
        )

        # 4. Transition 2: rule v2 created and activated with a known
        #    correlation id → exactly two DecompositionRuleStateChangeEvents
        #    (v2 active, v1 retired), both carrying the request's correlation
        #    id.
        rule_v2 = _create_rule(
            cfg, sd_token, product_spec_id, state["cfs_id"], state["rfs_id"]
        )
        v2_id = str(rule_v2["id"])
        rule_correlation = str(uuid.uuid4())
        _activate_rule(cfg, sd_token, v2_id, correlation_id=rule_correlation)

        # 5. Poll the delivery queue until every expected envelope has landed.
        expected: dict[str, int] = {watched_spec_id: 1, v2_id: 1, v1_id: 1}
        matching: dict[str, list[dict[str, Any]]] = {s: [] for s in expected}
        seen_event_ids: set[str] = set()
        received_subjects: list[str] = []  # diagnostics on failure
        deadline = time.monotonic() + EVENT_POLL_TIMEOUT_S
        while time.monotonic() < deadline and not all(
            len(v) >= n for v, n in ((matching[s], expected[s]) for s in expected)
        ):
            resp = sqs.receive_message(
                QueueUrl=queue_url, MaxNumberOfMessages=10, WaitTimeSeconds=5
            )
            for msg in resp.get("Messages", []):
                envelope = _unwrap_envelope(msg["Body"])
                if envelope is None:
                    continue
                subject = str(envelope.get("subject"))
                received_subjects.append(subject)
                if subject in expected:
                    # Dedupe on the event id: EventBridge delivery is
                    # at-least-once; the assertion is that the catalog
                    # published ONE event per transition.
                    event_id = str(envelope.get("id"))
                    if event_id not in seen_event_ids:
                        seen_event_ids.add(event_id)
                        matching[subject].append(envelope)
                    sqs.delete_message(
                        QueueUrl=queue_url, ReceiptHandle=msg["ReceiptHandle"]
                    )
            if not all(
                len(v) >= n for v, n in ((matching[s], expected[s]) for s in expected)
            ):
                time.sleep(EVENT_POLL_INTERVAL_S)

        missing = [s for s, n in expected.items() if len(matching[s]) < n]
        assert not missing, (
            f"no event arrived for subjects {missing!r} on {queue_name} within "
            f"{EVENT_POLL_TIMEOUT_S}s; subjects seen: {received_subjects!r}"
        )
        for subject, envelopes in matching.items():
            assert len(envelopes) == expected[subject], (
                f"expected exactly {expected[subject]} event(s) with "
                f"subject={subject}, got {len(envelopes)}"
            )

        # 6. Assert the spec-transition envelope.
        spec_event = matching[watched_spec_id][0]
        assert spec_event.get("type") == (
            "galaxy.service-catalog.ServiceSpecificationStateChangeEvent"
        ), f"event type={spec_event.get('type')!r} — expected the state-change event"
        assert spec_event.get("source") == "urn:galaxy:service-catalog"
        assert spec_event.get("correlationid") == spec_correlation, (
            f"event correlationid={spec_event.get('correlationid')!r} != request's "
            f"{spec_correlation!r}"
        )
        spec_payload = ((spec_event.get("data") or {}).get("event") or {}).get(
            "serviceSpecification"
        ) or {}
        assert str(spec_payload.get("id")) == watched_spec_id
        assert spec_payload.get("lifecycleStatus") == "test", (
            f"event lifecycleStatus={spec_payload.get('lifecycleStatus')!r} — "
            "expected 'test'"
        )
        assert "orderid" not in spec_event, (
            "event carries an orderid extension — expected it absent (non-order event)"
        )

        # 7. Assert the rule-transition envelopes (v2 active, v1 retired).
        for subject, state_name, version_number in (
            (v2_id, "active", 2),
            (v1_id, "retired", 1),
        ):
            rule_event = matching[subject][0]
            assert rule_event.get("type") == (
                "galaxy.service-catalog.DecompositionRuleStateChangeEvent"
            ), (
                f"event type={rule_event.get('type')!r} — expected the rule state-change event"
            )
            assert rule_event.get("source") == "urn:galaxy:service-catalog"
            assert rule_event.get("correlationid") == rule_correlation, (
                f"rule event correlationid={rule_event.get('correlationid')!r} != "
                f"request's {rule_correlation!r}"
            )
            rule_payload = ((rule_event.get("data") or {}).get("event") or {}).get(
                "decompositionRule"
            ) or {}
            assert str(rule_payload.get("id")) == subject
            assert str(rule_payload.get("productSpecificationVersionId")) == (
                product_spec_id
            )
            assert rule_payload.get("versionNumber") == version_number
            assert rule_payload.get("lifecycleStatus") == state_name
            assert "orderid" not in rule_event, (
                "rule event carries an orderid extension — expected it absent"
            )
    finally:
        # Teardown: unregister the throwaway listener (deletes the hub-owned
        # queue + DLQ and disables the rule).
        _unregister_listener(cfg, admin_token, subscription_id)


# ---------------------------------------------------------------------------
# Check 7 — the publish binding (threat-model E1/S2)
# ---------------------------------------------------------------------------


def test_publish_binding_service_catalog_client_claiming_other_source_is_403(
    sc_config: dict[str, str], sc_m2m_token: str
) -> None:
    """Task 7.7 (7): the dedicated service-catalog M2M client claiming
    **another** component's source at the hub ``/publish`` boundary is
    rejected 403 on real Verified Permissions (the Cedar
    ``serviceCatalogPublishBinding`` policy permits
    ``Client::<m2mClientId>`` only when ``context.sourceComponent ==
    "service-catalog"``); the positive control (its own source) is accepted
    202. Threat model E1/S2; design › Security and IAM."""
    cfg = sc_config
    run = uuid.uuid4().hex[:8]
    correlation_id = str(uuid.uuid4())

    # Negative: the SAME client claims the product-catalog source → 403.
    impersonating = {
        "specversion": "1.0",
        "id": str(uuid.uuid4()),
        "source": "urn:galaxy:product-catalog",
        "type": "galaxy.product-catalog.ProductSpecificationStateChangeEvent",
        "subject": f"publish-binding-403-{run}",
        "datacontenttype": "application/json",
        "correlationid": correlation_id,
        "data": {"correlationId": correlation_id, "state": "VERIFY"},
    }
    status, body, _ = hub_call(
        cfg,
        "POST",
        f"{HUB_API_BASE}/publish",
        token=sc_m2m_token,
        body=impersonating,
    )
    _assert_tmf_error(
        status, body, 403, "service-catalog client publishing as product-catalog"
    )

    # Positive control: the client publishing as its own bound source → 202.
    control_event_id = str(uuid.uuid4())
    own_source = {
        "specversion": "1.0",
        "id": control_event_id,
        "source": "urn:galaxy:service-catalog",
        "type": "galaxy.service-catalog.ServiceSpecificationStateChangeEvent",
        "subject": f"publish-binding-control-{run}",
        "datacontenttype": "application/json",
        "correlationid": correlation_id,
        "data": {
            "eventId": control_event_id,
            "eventTime": datetime.now(UTC).isoformat(),
            "eventType": "ServiceSpecificationStateChangeEvent",
            "correlationId": correlation_id,
            "event": {
                "serviceSpecification": {
                    "id": f"publish-binding-control-{run}",
                    "lifecycleStatus": "active",
                }
            },
        },
    }
    status2, body2, _ = hub_call(
        cfg,
        "POST",
        f"{HUB_API_BASE}/publish",
        token=sc_m2m_token,
        body=own_source,
    )
    assert status2 == 202, (
        f"service-catalog client publishing as its own source returned HTTP "
        f"{status2} — expected 202 (the 403 above must be the binding, not a "
        f"general rejection): {tmf_error_detail(body2)}"
    )


# ---------------------------------------------------------------------------
# Check 6 — add-archetype-registry surface on the deployed stack
# ---------------------------------------------------------------------------


def test_archetype_registry_surface__seeded_lists_resolution_roles_and_routes(
    sc_config: dict[str, str],
    sd_token: str,
    cm_token: str,
    pm_token: str,
    admin_token: str,
    sc_m2m_token: str,
) -> None:
    """The deployed registry surface: six archetypes/eight modifiers seeded and
    readable by any valid token; resolution of a declared product specification
    version; the mutation role matrix (serviceDesigner authorized, every other
    caller 403, unauthenticated 401); no DELETE/PUT route (404). Specs:
    *The registry is seeded with the six fulfillment archetypes*; *…eight
    modifier definitions*; *Archetype resolution is a read-only query*;
    *Archetype and modifier mutations require the service-designer role*."""
    cfg = sc_config
    run = uuid.uuid4().hex[:8]

    # --- reads (any valid token) -----------------------------------------
    status, archetypes, _ = sc_call(
        cfg,
        "GET",
        f"{API_BASE}/archetype?status=active&limit=100",
        token=sd_token,
    )
    assert status == 200, f"list archetypes returned HTTP {status}: {tmf_error_detail(archetypes)}"
    codes = {str(item["code"]): item for item in archetypes}
    assert set(codes) == {
        "shared-connectivity",
        "dedicated-connectivity",
        "managed-hardware-service",
        "unified-communications",
        "pure-service",
        "professional-services",
    }
    managed = codes["managed-hardware-service"]
    assert len(managed.get("applicableModifiers") or []) == 8
    variants = managed.get("patternVariants") or []
    assert len(variants) == 1
    assert variants[0]["condition"] == [{"modifier": "buildRequired", "value": "yes"}]
    assert variants[0].get("ponrMilestone") == "Construction complete"

    status, modifiers, _ = sc_call(
        cfg, "GET", f"{API_BASE}/modifier?status=active&limit=100", token=sd_token
    )
    assert status == 200, f"list modifiers returned HTTP {status}: {tmf_error_detail(modifiers)}"
    mods = {str(item["code"]): item for item in modifiers}
    assert set(mods) == {
        "siteBound",
        "equipmentOwnership",
        "delivery",
        "buildRequired",
        "billingModel",
        "install",
        "highAvailability",
        "quantitySeat",
    }
    assert mods["delivery"]["allowedValues"] == ["onNet", "offNet", "partner", "external"]
    assert mods["quantitySeat"]["valueType"] == "integer"
    assert mods["quantitySeat"]["minimum"] == 1
    assert mods["quantitySeat"]["maximum"] == 10000
    assert "allowedValues" not in mods["quantitySeat"]

    for label, token in (("pm", pm_token), ("m2m", sc_m2m_token)):
        status, _body, _ = sc_call(
            cfg, "GET", f"{API_BASE}/archetype?status=active&limit=100", token=token
        )
        assert status == 200, f"{label} read of archetypes returned HTTP {status} — expected 200"

    # --- unauthenticated 401 ---------------------------------------------
    status, body, _ = sc_call(cfg, "GET", f"{API_BASE}/archetype")
    _assert_tmf_error(status, body, 401, "unauthenticated GET /archetype")
    status, body, _ = sc_call(
        cfg,
        "POST",
        f"{API_BASE}/archetype",
        body={
            "code": f"it-unauth-{run}",
            "name": "Unauth",
            "pattern": {"id": codes["managed-hardware-service"]["pattern"]["id"]},
            "ponrMilestone": "Service activated",
            "applicableModifiers": ["billingModel"],
        },
        idempotency_key=str(uuid.uuid4()),
    )
    _assert_tmf_error(status, body, 401, "unauthenticated POST /archetype")

    # --- mutation role matrix ---------------------------------------------
    # The seeded managed pattern is reserved: a serviceDesigner is authorized
    # and reaches the 400 reservation check (never 403); every other caller is
    # rejected 403 before any work.
    attempt_body = {
        "code": f"it-role-check-{run}",
        "name": "Role check",
        "pattern": {"id": codes["managed-hardware-service"]["pattern"]["id"]},
        "ponrMilestone": "Service activated",
        "applicableModifiers": ["billingModel"],
    }
    status, body, _ = sc_call(
        cfg,
        "POST",
        f"{API_BASE}/archetype",
        token=sd_token,
        body=attempt_body,
        idempotency_key=str(uuid.uuid4()),
    )
    assert status == 400, (
        f"serviceDesigner archetype create returned HTTP {status} — expected "
        f"the authorized 400 reservation check: {tmf_error_detail(body)}"
    )
    assert isinstance(body, dict) and body.get("reason") == "InvalidInput"
    for label, token in (
        ("catalogManager", cm_token),
        ("customer-project-manager", pm_token),
        ("M2M client", sc_m2m_token),
    ):
        status, body, _ = sc_call(
            cfg,
            "POST",
            f"{API_BASE}/archetype",
            token=token,
            body=attempt_body,
            idempotency_key=str(uuid.uuid4()),
        )
        _assert_tmf_error(status, body, 403, f"{label} POST /archetype")

    # --- no DELETE/PUT route (404) ----------------------------------------
    pure_id = str(codes["pure-service"]["id"])
    for method, path in (
        ("DELETE", f"{API_BASE}/archetype/{pure_id}"),
        ("PUT", f"{API_BASE}/archetype/{pure_id}"),
        ("DELETE", f"{API_BASE}/modifier/{mods['install']['id']}"),
        ("PUT", f"{API_BASE}/modifier/{mods['install']['id']}"),
    ):
        status, body, _ = sc_call(cfg, method, path, token=sd_token)
        _assert_tmf_error(status, body, 404, f"{method} {path}")

    # --- resolution of a declared product specification version -----------
    spec_name = f"Registry Resolution IT Spec {run}"
    status, spec, _ = product_call(
        cfg,
        "POST",
        f"{PRODUCT_API_BASE}/productSpecification",
        token=admin_token,
        body={
            "name": spec_name,
            "description": "task 8.3 registry resolution check",
            **_MANAGED_HARDWARE_DECLARATION,
        },
        idempotency_key=str(uuid.uuid4()),
    )
    assert status == 201, (
        f"declared product-spec create returned HTTP {status}: {tmf_error_detail(spec)}"
    )
    spec_id = str(spec["id"])
    assert spec.get("archetype") == "managed-hardware-service"
    assert len(spec.get("modifiers") or []) == 8

    try:
        status, resolved, _ = sc_call(
            cfg,
            "GET",
            f"{API_BASE}/archetypeResolution?productSpecificationVersionId={spec_id}",
            token=sd_token,
        )
        assert status == 200, (
            f"resolution returned HTTP {status}: {tmf_error_detail(resolved)}"
        )
        assert (resolved.get("archetype") or {}).get("code") == "managed-hardware-service"
        assert resolved.get("matchedVariant") is None
        resolved_pattern = resolved.get("resolvedPattern") or {}
        assert resolved_pattern.get("lifecycleStatus") == "published"
        assert resolved_pattern.get("id")
        assert resolved.get("ponrMilestone") == {
            "name": "Service activated",
            "stepId": "service-activated",
        }
        assert len(resolved.get("modifiers") or []) == 8
    finally:
        # Cleanup: the draft specification is unreferenced and deletable.
        status_del, _, _ = product_call(
            cfg,
            "DELETE",
            f"{PRODUCT_API_BASE}/productSpecification/{spec_id}",
            token=admin_token,
        )
        assert status_del == 204, f"cleanup delete returned HTTP {status_del}"

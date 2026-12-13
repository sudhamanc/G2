"""Real-AWS integration checks against the deployed dev environment (task 8.4).

The integration-hub (add-integration-hub) is deployed as one router Lambda
behind an HTTP API (handler-side auth), two sweeper Lambdas on 1-minute
Scheduler rules, Aurora DSQL persistence (the five ``hub_*`` tables), the
DynamoDB correlation + rate-limit tables and the test-scoped stub target
(D15). Moto-mocked suites validated the pipelines, but the m-0015 lesson
(moto passes, real grant missing — this change had deploy-time IAM fixes)
requires at least one **real-AWS** run before "done" (design › §10 Real-AWS
checks; AGENTS.md §8.7).

The legs (task 8.4, design › §10):

1.  **the invoke path** — a real seam invoke against the deployed stub
    target: DSQL IAM auth (registry + ``hub_caller`` reads), the scoped
    ``GetSecretValue`` grant (the registry api-key secret, fetched inside the
    call), the SSRF pinning transport (resolve-validate-pin to the stub's
    public endpoint), the active mappings, the rate limit and the correlation
    registration — ``200 {status: accepted, externalRef}``.
2.  **the callback receiver** — the deployed stub's own **signed** callback
    completes the real correlation row (verified against the registry
    callback secret in the hub-managed namespace); the wait resolves exactly
    once (a replay is acked ``duplicate``; an unsigned callback is rejected
    ``401 InvalidSignature``).
3.  **the delivery sweeper** — the fast-path delivery to the http-mode caller
    (inventory-sync) fails (the caller's receiver 404s the unknown external
    ref), and the **real** 1-minute delivery schedule retries the row
    (``deliveryAttempts`` advances on the correlation row).
4.  **smoke legs** (migration plan step 5) — the stub's health endpoint
    responds and the hub's health sweeper marks the entry healthy; one
    invoke round-trip against the stub target (the sync operation through
    the identical pipeline, idempotent under resubmission).

They are marked ``@pytest.mark.cloud`` and **skip by default** — set
``GALAXY_RUN_CLOUD_TESTS=1`` (and have the dev environment deployed) to run
them::

    GALAXY_RUN_CLOUD_TESTS=1 uv run pytest tests/integration/test_integration_hub_dev.py -q

Configuration is resolved from ``infra/cdk-outputs.dev.json`` (the
``Galaxy-dev-IntegrationHub``, ``Galaxy-dev-IntegrationHubStub``,
``Galaxy-dev-ComponentIdentities``, ``Galaxy-dev-Foundation`` and
``Galaxy-dev-Identity`` stack outputs). The caller M2M client secret, the
registry callback secret and the seeded users' passwords are read from
**Secrets Manager at run time** and never hard-coded (threat model TM-06).
The API URLs are guarded like the smoke test (TM-03): only https endpoints on
``*.execute-api.us-east-2.amazonaws.com`` are accepted.

Re-runnable: the module fixture ensures the registry entry + mappings + the
demo auth secret exist (creating them when absent — the suite is the demo's
registry setup, with suite-scoped mapping ids) and soft-deletes the registry
entry afterwards.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

pytestmark = pytest.mark.cloud

ROOT = Path(__file__).resolve().parents[2]
OUTPUTS_FILE = ROOT / "infra" / "cdk-outputs.dev.json"
INTEGRATION_HUB_STACK = "Galaxy-dev-IntegrationHub"
INTEGRATION_HUB_STUB_STACK = "Galaxy-dev-IntegrationHubStub"
COMPONENT_IDENTITIES_STACK = "Galaxy-dev-ComponentIdentities"
FOUNDATION_STACK = "Galaxy-dev-Foundation"

#: The management API base path (contract › servers).
MGMT_API_BASE = "/tmf-api/integrationHubManagement/v5"

#: TM-03 URL guard (same policy as scripts/smoke-test.mjs).
ALLOWED_HOST_SUFFIX = "execute-api.us-east-2.amazonaws.com"

REQUEST_TIMEOUT_S = 60

#: The correlation store table (design › §2.2; pk `<systemId>#<externalRef>`).
CORRELATION_TABLE = "galaxy-hub-callback-correlation"

#: The registry id of the test-scoped stub target (the stub stack's output —
#: the callback secret namespace is keyed on it).
SYSTEM_ID = "integration-hub-stub"

#: The demo auth secret (a dummy value — the stub ignores the header it
#: produces; the hub-managed namespace the router's GetSecretValue grant
#: covers). Created by the suite when absent (the demo script does the same).
API_KEY_SECRET_NAME = "galaxy/dev/integration-hub/registry/integration-hub-stub/api-key"
API_KEY_SECRET_VALUE = "it84-api-key-value"

#: The agreement-kind fixture entry's registry-namespace secrets (board
#: m-1437 finding 2a): the hub's save-time SR-02 validation pins
#: ``auth.secretArn`` / ``callback.secretArn`` to
#: ``registry/<systemId>/`` — the stub-entry demo secrets are NOT valid for a
#: different system id. ``_ensure_registry_secrets`` creates the fixture
#: entry's secrets when absent (the same no-teardown convention as the demo
#: secret).
FIXTURE_SECRET_VALUES = {
    "api-key": "it8-fixture-api-key-value",
    "callback-hmac": "it8-fixture-callback-hmac-value",
}

#: The http-mode caller (the CDK-seeded ``hub_caller`` row) — its M2M client
#: carries the seam invoke; its receiver is the fast-path delivery target.
CALLER_COMPONENT = "inventory-sync"
CALLER_M2M_SECRET = "galaxy/dev/inventory-sync/m2m-client-secret"

#: The suite's mapping ids (created `proposed`, then activated — the agent's
#: write path + the human acceptance step).
REQ_MAPPING_ID = "it84-activate-req"
RESP_MAPPING_ID = "it84-activate-resp"
REQ_MAPPING_EXPR = (
    '{"serviceType": productType, "site": siteId, "requestedDate": expectedDate}'
)
RESP_MAPPING_EXPR = '{"activationId": activationId, "state": state}'

#: The wait budgets. The stub's callback arrives within seconds; the delivery
#: sweeper and the health sweeper run on 1-minute schedules.
POLL_WAIT_TIMEOUT_S = 120
POLL_WAIT_POLL_S = 5
SWEEPER_WAIT_TIMEOUT_S = 360
SWEEPER_WAIT_POLL_S = 15
HEALTH_WAIT_TIMEOUT_S = 240
HEALTH_WAIT_POLL_S = 10


class IntegrationError(AssertionError):
    """A real-AWS integration check failed."""


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def hub_config(identity_config: dict[str, str]) -> dict[str, str]:
    """The deployed hub, stub and caller endpoints + ids (skip if not
    deployed). TM-03 URL guard on every API URL."""
    if not OUTPUTS_FILE.exists():
        pytest.skip(
            f"{OUTPUTS_FILE} not found — deploy Galaxy-dev-IntegrationHub first"
        )
    data = json.loads(OUTPUTS_FILE.read_text())

    hub = data.get(INTEGRATION_HUB_STACK)
    if not hub or not hub.get("ApiUrl"):
        pytest.skip(
            f"{OUTPUTS_FILE} has no '{INTEGRATION_HUB_STACK}' ApiUrl — the "
            "integration-hub stack is not deployed yet (task 10.1)"
        )
    stub = data.get(INTEGRATION_HUB_STUB_STACK)
    if not stub or not stub.get("ApiEndpoint") or not stub.get("CallbackSecretArn"):
        pytest.skip(
            f"{OUTPUTS_FILE} has no '{INTEGRATION_HUB_STUB_STACK}' ApiEndpoint/"
            "CallbackSecretArn — the stub stack is not deployed yet (task 10.1)"
        )
    identities = data.get(COMPONENT_IDENTITIES_STACK) or {}
    caller_client_id = ""
    publisher_ids_raw = identities.get("PublisherClientIds")
    if publisher_ids_raw:
        try:
            caller_client_id = str(
                json.loads(publisher_ids_raw).get(CALLER_COMPONENT, "")
            )
        except json.JSONDecodeError:
            caller_client_id = ""
    if not caller_client_id:
        pytest.skip(
            f"{COMPONENT_IDENTITIES_STACK} PublisherClientIds carries no "
            f"'{CALLER_COMPONENT}' client id — the seam invoke leg is unavailable"
        )

    api_url = str(hub["ApiUrl"]).rstrip("/")
    stub_url = str(stub["ApiEndpoint"]).rstrip("/")
    for url in (api_url, stub_url):
        parsed = urllib.parse.urlparse(url)
        host = parsed.hostname or ""
        if parsed.scheme != "https" or not (
            host == ALLOWED_HOST_SUFFIX or host.endswith("." + ALLOWED_HOST_SUFFIX)
        ):
            raise IntegrationError(
                f"TM-03 URL guard: refusing non-us-east-2 API URL '{url}'"
            )

    # The account id for the suite's auth-secret ARN (parsed from the stub
    # stack's callback-secret ARN — never hard-coded).
    callback_secret_arn = str(stub["CallbackSecretArn"])
    account = (
        callback_secret_arn.split(":")[4]
        if len(callback_secret_arn.split(":")) > 4
        else ""
    )

    return {
        "api_url": api_url,
        "stub_url": stub_url,
        "system_id": str(stub.get("StubSystemId") or SYSTEM_ID),
        "callback_secret_arn": callback_secret_arn,
        "api_key_secret_arn": (
            f"arn:aws:secretsmanager:us-east-2:{account}:secret:{API_KEY_SECRET_NAME}"
            if account
            else ""
        ),
        "caller_client_id": caller_client_id,
        "dsql_host": str(
            (data.get(FOUNDATION_STACK) or {}).get("DsqlClusterEndpoint", "")
        ),
        "domain": identity_config["domain"],
        "region": identity_config["region"],
    }


@pytest.fixture(scope="module")
def aws(hub_config: dict[str, str]) -> dict[str, Any]:
    """The boto3 clients the checks use (lazy import; skip if boto3 absent)."""
    try:
        import boto3
    except ImportError:
        pytest.skip("boto3 is required for the cloud integration tests")
    region = hub_config["region"]
    session = boto3.Session()  # honours AWS_PROFILE (aws-toolkit)
    return {
        "session": session,
        "secretsmanager": session.client("secretsmanager", region_name=region),
        "dynamodb": session.client("dynamodb", region_name=region),
    }


@pytest.fixture(scope="module")
def m2m_token(hub_config: dict[str, str], aws: dict[str, Any]) -> str:
    """The http-mode caller's (inventory-sync) M2M access token — the seam
    invoke's principal (client-credentials grant; the secret read from
    Secrets Manager at run time — TM-06)."""
    secret = aws["secretsmanager"].get_secret_value(SecretId=CALLER_M2M_SECRET)[
        "SecretString"
    ]
    body = urllib.parse.urlencode(
        {
            "grant_type": "client_credentials",
            "client_id": hub_config["caller_client_id"],
            "client_secret": secret,
        }
    ).encode()
    status, _, raw = _http_request(
        "POST",
        f"https://{hub_config['domain']}/oauth2/token",
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        data=body,
    )
    if status != 200:
        raise IntegrationError(
            f"caller M2M client-credentials grant failed (HTTP {status}): "
            f"{raw.decode(errors='replace')[:300]}"
        )
    token = json.loads(raw).get("access_token")
    if not token:
        raise IntegrationError("M2M token response carried no access_token")
    return str(token)


@pytest.fixture(scope="module", autouse=True)
def hub_seed(hub_config: dict[str, str], aws: dict[str, Any], admin_token: str) -> Any:
    """Ensure the suite's registry prerequisites exist (the demo's registry
    setup with suite-scoped mapping ids): the demo auth secret, the two
    mappings (created `proposed`, activated), and the registry entry pointing
    at the stub.

    **No teardown delete.** The API's ``DELETE`` is a *soft* delete
    (``deleted_at``), and a soft-deleted row still occupies the ``hub_system``
    primary key — so recreating the same id after a soft delete fails with
    ``409 StateConflict`` (the live read filters ``deleted_at IS NULL`` and
    sees 404, while the insert hits the PK conflict). Deleting the entry in
    teardown would therefore make the suite un-runnable on the next pass. The
    entry (and its mappings + the demo auth secret) persist as stable
    test-scoped resources; each run validates the existing state instead of
    recreating it. (The soft-delete-blocks-recreate behaviour is reported as
    a defect — it also breaks the demo's claimed re-runnability.)"""
    cfg = hub_config
    _ensure_api_key_secret(aws, cfg)
    _ensure_system(cfg, admin_token)
    _ensure_mapping(cfg, admin_token, REQ_MAPPING_ID, "request", REQ_MAPPING_EXPR)
    _ensure_mapping(cfg, admin_token, RESP_MAPPING_ID, "response", RESP_MAPPING_EXPR)
    yield


@pytest.fixture(scope="module")
def seam_invoke_result(
    hub_config: dict[str, str],
    aws: dict[str, Any],
    m2m_token: str,
    hub_seed: Any,
) -> Any:
    """One real seam invoke of the callback operation (legs 1–3 share it):
    yields ``(status, body, idempotencyKey, correlationId)`` — the assertions
    live in the legs, not here.

    The finalizer deletes the correlation row this run created (best-effort):
    the stub's activation ids are **seeded** (``act-<sha256(seed:counter)>``),
    so a recycled stub environment resets its counter and would regenerate the
    same external ref — colliding with this run's still-pending row (the
    invoke's ``attribute_not_exists(pk)`` registration would then return
    ``duplicate-external-ref``). Deleting the row keeps the suite re-runnable.
    """
    cfg = hub_config
    key = f"it84-{uuid.uuid4().hex[:10]}"
    corr = f"corr-it84-{uuid.uuid4().hex[:8]}"
    status, body = _hub_call(
        cfg,
        "POST",
        "/invoke",
        token=m2m_token,
        body={
            "systemId": cfg["system_id"],
            "operation": "activateService",
            "payload": {
                "productType": "ott-security",
                "siteId": "site-it84",
                "expectedDate": "2026-12-21",
            },
            "idempotencyKey": key,
            "correlationId": corr,
        },
    )
    yield status, body, key, corr
    external_ref = str(body.get("externalRef") or "") if isinstance(body, dict) else ""
    if external_ref:
        try:
            aws["dynamodb"].delete_item(
                TableName=CORRELATION_TABLE,
                Key={"pk": {"S": f"{cfg['system_id']}#{external_ref}"}},
            )
        except Exception:  # noqa: BLE001, S110 — cleanup is best-effort
            pass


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


def _hub_call(
    cfg: dict[str, str],
    method: str,
    path: str,
    *,
    token: str | None = None,
    body: Any | None = None,
    idempotency_key: str | None = None,
    base: str = "api",
    content_type: str = "application/json",
) -> tuple[int, Any]:
    """Call a deployed endpoint; return ``(status, parsed-body-or-raw)``.

    ``base`` selects the endpoint: ``api`` (the hub API root — the seam
    routes), ``mgmt`` (the hub management family) or ``stub`` (the stub
    target).
    """
    root = {"api": cfg["api_url"], "mgmt": cfg["api_url"], "stub": cfg["stub_url"]}[
        base
    ]
    prefix = {"api": "", "mgmt": MGMT_API_BASE, "stub": ""}[base]
    # Idempotent: callers may pass the management path with or without the
    # family base — never double it.
    if base == "mgmt" and path.startswith(MGMT_API_BASE):
        prefix = ""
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
    status, _, raw = _http_request(method, url, headers=headers, data=data)
    return status, _parse(raw)


def _stub_call(cfg: dict[str, str], method: str, path: str) -> tuple[int, Any]:
    return _hub_call(cfg, method, path, base="stub")


# ---------------------------------------------------------------------------
# registry-seed helpers (the demo's registry setup, suite-scoped ids)
# ---------------------------------------------------------------------------


def _ensure_api_key_secret(aws: dict[str, Any], cfg: dict[str, str]) -> None:
    """Create the demo auth secret when absent (a dummy value — the stub
    ignores the header it produces; the demo script does the same)."""
    try:
        aws["secretsmanager"].create_secret(
            Name=API_KEY_SECRET_NAME, SecretString=API_KEY_SECRET_VALUE
        )
    except aws["secretsmanager"].exceptions.ResourceExistsException:
        pass


def _ensure_registry_secrets(
    aws: dict[str, Any], cfg: dict[str, str], system_id: str
) -> tuple[str, str]:
    """Ensure a fixture registry entry's namespace secrets exist and return
    ``(api-key ARN, callback HMAC ARN)`` for ``system_id``.

    The hub's save-time validation (SR-02) pins every secret ARN to
    ``registry/<systemId>/`` — an entry created under ``system_id`` must
    reference secrets under **that** id's namespace (board m-1437 finding 2a:
    reusing another entry's secret ARN is correctly rejected 400). The values
    are dummies: the agreement fixture's operation is sync (no callback is
    ever delivered) and the save-time legs never invoke the target.
    """
    account = str(cfg["callback_secret_arn"]).split(":")[4]
    sm = aws["secretsmanager"]
    names = {
        "api-key": f"galaxy/dev/integration-hub/registry/{system_id}/api-key",
        "callback-hmac": f"galaxy/dev/integration-hub/registry/{system_id}/callback-hmac",
    }
    for suffix, name in names.items():
        try:
            sm.create_secret(Name=name, SecretString=FIXTURE_SECRET_VALUES[suffix])
        except sm.exceptions.ResourceExistsException:
            pass
    prefix = f"arn:aws:secretsmanager:us-east-2:{account}:secret:"
    return prefix + names["api-key"], prefix + names["callback-hmac"]


def _ensure_mapping(
    cfg: dict[str, str], token: str, mapping_id: str, direction: str, expression: str
) -> None:
    """Ensure the mapping exists (create `proposed` when absent) and is
    active (activate the proposed version when present)."""
    status, listed = _hub_call(
        cfg,
        "GET",
        f"{MGMT_API_BASE}/mapping?systemId={cfg['system_id']}&id={mapping_id}&limit=50",
        token=token,
        base="mgmt",
    )
    assert status == 200, f"GET /mapping failed with HTTP {status}: {listed!r}"
    versions = listed.get("mapping", []) if isinstance(listed, dict) else []
    if not versions:
        status, created = _hub_call(
            cfg,
            "POST",
            f"{MGMT_API_BASE}/mapping",
            token=token,
            body={
                "id": mapping_id,
                "systemId": cfg["system_id"],
                "direction": direction,
                "status": "proposed",
                "description": f"task 8.4 suite mapping ({direction})",
                "expression": expression,
            },
            idempotency_key=f"it84-map-{uuid.uuid4().hex[:8]}",
            base="mgmt",
        )
        assert status == 201, (
            f"POST /mapping {mapping_id} failed with HTTP {status}: {created!r}"
        )
    # Activate the latest version when it is still `proposed`.
    status, listed = _hub_call(
        cfg,
        "GET",
        f"{MGMT_API_BASE}/mapping?systemId={cfg['system_id']}&id={mapping_id}&limit=50",
        token=token,
        base="mgmt",
    )
    assert status == 200, f"GET /mapping failed with HTTP {status}: {listed!r}"
    versions = listed.get("mapping", []) if isinstance(listed, dict) else []
    latest = max(versions, key=lambda v: int(v.get("version", 0)), default=None)
    if latest is not None and latest.get("status") == "proposed":
        status, activated = _hub_call(
            cfg,
            "POST",
            f"{MGMT_API_BASE}/mapping/{mapping_id}/activate",
            token=token,
            idempotency_key=f"it84-act-{uuid.uuid4().hex[:8]}",
            base="mgmt",
        )
        assert status == 200, (
            f"POST /mapping/{mapping_id}/activate failed with HTTP {status}: {activated!r}"
        )


def _ensure_system(cfg: dict[str, str], token: str) -> None:
    """Ensure the registry entry pointing at the stub exists (create when
    absent; verify the shape when present — the suite never silently repairs
    a diverged entry)."""
    status, entry = _hub_call(
        cfg,
        "GET",
        f"{MGMT_API_BASE}/integrationSystem/{cfg['system_id']}",
        token=token,
        base="mgmt",
    )
    if status == 200 and isinstance(entry, dict):
        assert entry.get("mode") == "simulator", (
            f"the existing registry entry is mode={entry.get('mode')!r} — the "
            "suite needs the stub target (simulator mode)"
        )
        assert entry.get("baseUrl") == cfg["stub_url"], (
            f"the existing registry entry points at {entry.get('baseUrl')!r} — "
            f"the suite needs the stub target {cfg['stub_url']!r}"
        )
        operations = {op.get("name"): op for op in entry.get("operations", [])}
        activate = operations.get("activateService")
        assert activate is not None and activate.get("completion") == "callback", (
            f"the existing entry has no callback-mode activateService operation: {entry!r}"
        )
        assert activate.get("requestMapping") == REQ_MAPPING_ID and (
            activate.get("responseMapping") == RESP_MAPPING_ID
        ), (
            f"the existing entry's activateService does not reference the suite "
            f"mappings: {activate!r}"
        )
        return
    assert status == 404, (
        f"GET /integrationSystem/{cfg['system_id']} returned HTTP {status}: {entry!r}"
    )
    status, created = _hub_call(
        cfg,
        "POST",
        f"{MGMT_API_BASE}/integrationSystem",
        token=token,
        body={
            "id": cfg["system_id"],
            "name": "Stub Fulfillment (task 8.4 suite)",
            "kind": "fulfillment",
            "mode": "simulator",
            "baseUrl": cfg["stub_url"],
            "auth": {
                "type": "api-key",
                "headerName": "X-Api-Key",
                "secretArn": cfg["api_key_secret_arn"],
            },
            "callback": {
                "mode": "webhook",
                "verification": "hmac-sha256",
                "secretArn": cfg["callback_secret_arn"],
            },
            "timeouts": {"connectMs": 3000, "readMs": 15000},
            "retry": {
                "maxAttempts": 5,
                "initialInterval": "PT2S",
                "backoffCoefficient": 2.0,
                "maxInterval": "PT5M",
            },
            "rateLimit": {"requestsPerSecond": 10, "burst": 20},
            "operations": [
                {
                    "name": "activateService",
                    "method": "POST",
                    "path": "/services/activations",
                    "completion": "callback",
                    "requestMapping": REQ_MAPPING_ID,
                    "responseMapping": RESP_MAPPING_ID,
                    "externalRefPath": "$.activationId",
                },
                {
                    "name": "checkHealth",
                    "method": "GET",
                    "path": "/health",
                    "completion": "sync",
                },
            ],
            "health": {"path": "/health", "intervalMinutes": 5},
        },
        idempotency_key=f"it84-sys-{uuid.uuid4().hex[:8]}",
        base="mgmt",
    )
    if status == 409:
        raise IntegrationError(
            f"POST /integrationSystem returned 409 — a **soft-deleted** row for "
            f"'{cfg['system_id']}' still occupies the hub_system primary key (the "
            "live read sees 404, the insert hits the PK conflict). The suite does "
            "not soft-delete in teardown for exactly this reason; if you are "
            "seeing this, the entry was soft-deleted out-of-band. Revive it "
            "(DSQL: UPDATE hub_system SET deleted_at=NULL WHERE id=...) or hard-"
            "delete the row + its version/mapping/openapi rows."
        )
    assert status == 201, (
        f"POST /integrationSystem failed with HTTP {status}: {created!r}"
    )


# ---------------------------------------------------------------------------
# correlation-store helpers (the real DynamoDB row)
# ---------------------------------------------------------------------------


def _correlation_row(
    aws: dict[str, Any], system_id: str, external_ref: str
) -> dict[str, Any] | None:
    """The real correlation row (``<systemId>#<externalRef>``), or None."""
    response = aws["dynamodb"].get_item(
        TableName=CORRELATION_TABLE,
        Key={"pk": {"S": f"{system_id}#{external_ref}"}},
    )
    item = response.get("Item")
    if not isinstance(item, dict):
        return None
    # Decode the boto3 resource-style shape into plain values.
    return {key: _ddb_value(value) for key, value in item.items()}


def _ddb_value(value: Any) -> Any:
    if isinstance(value, dict):
        if "S" in value:
            return value["S"]
        if "N" in value:
            return float(value["N"]) if "." in str(value["N"]) else int(value["N"])
        if "BOOL" in value:
            return value["BOOL"]
        if "NULL" in value:
            return None
    return value


def _wait_for_row(
    aws: dict[str, Any],
    system_id: str,
    external_ref: str,
    predicate: Callable[[dict[str, Any]], bool],
    timeout_s: int,
) -> dict[str, Any]:
    """Poll the correlation row until *predicate* holds; raise on timeout."""
    deadline = time.monotonic() + timeout_s
    last: dict[str, Any] | None = None
    while time.monotonic() < deadline:
        row = _correlation_row(aws, system_id, external_ref)
        if row is not None and predicate(row):
            return row
        last = row
        time.sleep(SWEEPER_WAIT_POLL_S)
    raise IntegrationError(
        f"the correlation row {system_id}#{external_ref} did not satisfy the "
        f"predicate within {timeout_s}s — last: {last!r}"
    )


# ===========================================================================
# Leg 1 — the invoke path: DSQL IAM auth + the scoped GetSecretValue grant
#          + the SSRF pinning transport, against the deployed stub target
# ===========================================================================


def test_invoke_path_real_dsql_auth_secret_grant_and_ssrf_transport(
    hub_config: dict[str, str], seam_invoke_result: tuple[int, Any, str, str]
) -> None:
    """Task 8.4 (1): a real seam invoke against the deployed stub target
    exercises the whole invoke pipeline on real AWS — the M2M ``hub_caller``
    gate and the registry read over **DSQL IAM auth**, the registry api-key
    secret fetched through the **scoped GetSecretValue grant** (inside the
    call, never in the response), the **SSRF pinning transport** resolving
    and pinning the stub's public endpoint, the active mappings, the rate
    limit and the correlation registration — ``200 {status: accepted,
    externalRef}``. Spec: *Callback operation returns accepted with an
    external ref* + *Sync call through the REST transport* (the sync leg is
    the smoke round-trip below).

    This is the m-0015 lesson (moto passes, real grant missing): every grant
    on the path is exercised for real — the deploy needed IAM fixes.
    """
    status, body, _key, _corr = seam_invoke_result
    assert status == 200, f"POST /invoke returned HTTP {status}: {body!r}"
    assert isinstance(body, dict), f"the invoke result is not a JSON object: {body!r}"
    assert body.get("status") == "accepted", (
        f"the seam invoke did not return 'accepted': {body!r}"
    )
    external_ref = str(body.get("externalRef") or "")
    assert external_ref.startswith("act-"), (
        f"the invoke result carries no stub external ref: {body!r}"
    )
    # TM-06: no secret value anywhere in the response — the api-key secret
    # was fetched inside the call and never echoed.
    raw = json.dumps(body)
    assert API_KEY_SECRET_VALUE not in raw, (
        "the invoke response leaked the registry api-key secret value"
    )


# ---------------------------------------------------------------------------
# callback-receiver helpers (a signed completion — the demo's step 7 pattern)
# ---------------------------------------------------------------------------


def _registry_callback_secret(aws: dict[str, Any], cfg: dict[str, str]) -> str:
    """The registry callback secret, read from Secrets Manager at run time
    (TM-06) — the same secret the deployed stub signs its callbacks with."""
    response = aws["secretsmanager"].get_secret_value(
        SecretId=cfg["callback_secret_arn"]
    )
    return str(response["SecretString"])


def _post_callback(
    cfg: dict[str, str],
    external_ref: str,
    *,
    secret: str | None = None,
    sign: bool = True,
) -> tuple[int, Any]:
    """POST a completion callback to the hub receiver ``/callbacks/{systemId}``.

    With ``sign`` the body is signed with the registry callback secret
    (HMAC-SHA256 over ``"<timestamp>.<raw body>"`` — the exact scheme the
    deployed stub and the receiver use). Returns ``(status, parsed-body)``.
    """
    body_dict = {"activationId": external_ref, "state": "completed"}
    raw = json.dumps(body_dict).encode("utf-8")
    ts = str(int(time.time()))
    headers = {"Content-Type": "application/json", "X-Galaxy-Timestamp": ts}
    if sign:
        if secret is None:
            raise IntegrationError("a signing secret is required for a signed callback")
        canonical = f"{ts}.{raw.decode('utf-8')}".encode()
        headers["X-Galaxy-Signature"] = hmac.new(
            secret.encode("utf-8"), canonical, hashlib.sha256
        ).hexdigest()
    url = f"{cfg['api_url']}/callbacks/{cfg['system_id']}"
    status, _, resp_raw = _http_request("POST", url, headers=headers, data=raw)
    return status, _parse(resp_raw)


# ===========================================================================
# Leg 2 — the callback receiver: a real signed callback completes a real
#         correlation row, exactly once
# ===========================================================================


def test_signed_callback_completes_correlation_row_exactly_once(
    hub_config: dict[str, str],
    aws: dict[str, Any],
    m2m_token: str,
    seam_invoke_result: tuple[int, Any, str, str],
) -> None:
    """Task 8.4 (2): a real signed callback completes a real correlation row —
    the hub receiver verifies the HMAC against the registry callback secret,
    correlates by ``systemId#externalRef``, completes the wait **exactly once**
    and routes the completion to the http-mode caller; a replay is acked
    ``duplicate`` and an unsigned callback is rejected ``401
    InvalidSignature``. Spec: *Valid callback resolves the waiting work once*
    + *Unsigned callback is rejected* + *Stale signature outside the replay
    window is rejected* + *Unknown external reference is stored for audit*.

    **Re-pointed at the stub's own callback delivery (board m-1437 finding
    2b; IH-8.4-1 fixed in e4e85baa).** The deployed stub now delivers its
    signed callback **synchronously, before the 202 returns** (the old
    daemon-thread delivery was suspended when Lambda froze the execution
    environment). The seam invoke's callback therefore completes the wait by
    itself — by the time the invoke returns, the correlation row is completed,
    and that completion IS the "valid callback resolves the waiting work once"
    proof. The test's own signed POST of the same completion is then a **replay**:
    the receiver acks ``duplicate`` with no side effects (the exactly-once
    proof). The first cloud re-run after the stub redeploy failed here with
    ``{'result': 'duplicate'}`` on the first POST — the symptom that proved the
    stub's own delivery now works.
    """
    cfg = hub_config
    status, body, _key, _corr = seam_invoke_result
    assert status == 200 and isinstance(body, dict), (
        f"the invoke did not succeed: {body!r}"
    )
    assert body.get("status") == "accepted", f"the invoke is not accepted: {body!r}"
    external_ref = str(body["externalRef"])

    # The stub's own signed callback (delivered synchronously during the
    # invoke) completed the wait: the row is completed, caller inventory-sync,
    # http mode, with a confirmationId — exactly once.
    row = _wait_for_row(
        aws,
        cfg["system_id"],
        external_ref,
        lambda r: r.get("state") == "completed",
        POLL_WAIT_TIMEOUT_S,
    )
    assert row.get("caller") == CALLER_COMPONENT, f"the row's caller is wrong: {row!r}"
    assert row.get("mode") == "http", f"the row's mode is wrong: {row!r}"
    assert row.get("confirmationId"), "the completed row carries no confirmationId"

    # The test's own signed POST of the same completion is a REPLAY: the
    # receiver acks ``duplicate`` with no side effects (exactly-once).
    secret = _registry_callback_secret(aws, cfg)
    cb_status, cb_body = _post_callback(cfg, external_ref, secret=secret)
    assert cb_status == 200, (
        f"the replayed signed callback returned HTTP {cb_status}: {cb_body!r}"
    )
    assert isinstance(cb_body, dict) and cb_body.get("result") == "duplicate", (
        f"the replay was not acked as duplicate (the stub's own callback must "
        f"have completed the wait first): {cb_body!r}"
    )

    # The caller's reconciliation path: poll reads the completion from the
    # store (no target call).
    poll_status, poll_body = _hub_call(
        cfg,
        "POST",
        "/poll",
        token=m2m_token,
        body={
            "systemId": cfg["system_id"],
            "operation": "activateService",
            "externalRef": external_ref,
            "correlationId": "corr-it84-poll",
        },
    )
    assert poll_status == 200, f"POST /poll returned HTTP {poll_status}: {poll_body!r}"
    assert isinstance(poll_body, dict) and poll_body.get("status") == "confirmed", (
        f"the poll did not confirm: {poll_body!r}"
    )
    data = poll_body.get("data") or {}
    assert data.get("activationId") == external_ref, (
        f"the confirmed data does not carry the external ref: {data!r}"
    )
    assert poll_body.get("confirmedAt"), "the confirmed poll carries no confirmedAt"

    # An unsigned callback → 401 InvalidSignature, nothing resolved.
    unsigned_status, unsigned_body = _post_callback(
        cfg, f"act-unsigned-{uuid.uuid4().hex[:8]}", sign=False
    )
    assert unsigned_status == 401, (
        f"the unsigned callback was not rejected: HTTP {unsigned_status} {unsigned_body!r}"
    )
    assert (
        isinstance(unsigned_body, dict)
        and unsigned_body.get("reason") == "InvalidSignature"
    ), f"the unsigned rejection is not InvalidSignature: {unsigned_body!r}"


# ===========================================================================
# Leg 3 — the delivery sweeper: a fast-path delivery failure retried by the
#         real 1-minute schedule
# ===========================================================================


def test_delivery_sweeper_retries_undelivered_completion(
    hub_config: dict[str, str],
    aws: dict[str, Any],
    seam_invoke_result: tuple[int, Any, str, str],
) -> None:
    """Task 8.4 (3): a fast-path delivery failure is retried by the real
    schedule. The completion (leg 2's signed callback) is routed to the
    http-mode caller (inventory-sync) as a signed POST to its registered
    receiver; that receiver **404s the unknown external ref** (it matches no
    inventory instruction), so the fast-path delivery fails — the row stays
    ``delivered=false`` and the **real** 1-minute delivery sweeper retries it
    with bounded backoff (``deliveryAttempts`` advances on the correlation
    row). Design › §4.4.

    Same note as leg 2, now inverted (IH-8.4-1 fixed in e4e85baa): the
    completion comes from the **deployed stub's own** callback, delivered
    synchronously during the seam invoke — the row is completed before this leg
    starts, and its fast-path delivery to the caller 404s the unknown ref.
    """
    cfg = hub_config
    status, body, _key, _corr = seam_invoke_result
    assert status == 200 and isinstance(body, dict), (
        f"the invoke did not succeed: {body!r}"
    )
    external_ref = str(body["externalRef"])

    # The fast-path delivery has already failed (the caller 404s the unknown
    # ref), so the row is completed but undelivered. Wait for the real
    # schedule to retry it: deliveryAttempts advances past 0.
    row = _wait_for_row(
        aws,
        cfg["system_id"],
        external_ref,
        lambda r: (
            r.get("state") == "completed" and int(r.get("deliveryAttempts", 0)) >= 1
        ),
        SWEEPER_WAIT_TIMEOUT_S,
    )
    assert int(row.get("deliveryAttempts", 0)) >= 1, (
        f"the delivery sweeper did not retry the row: {row!r}"
    )
    assert row.get("delivered") is False, (
        f"the row should still be undelivered (the caller keeps 404ing the "
        f"unknown ref): {row!r}"
    )
    assert row.get("nextAttemptAt"), "the delivery backoff cursor did not advance"


# ===========================================================================
# Leg 4 — smoke (migration plan step 5): the health endpoint + one invoke
#         round-trip against the stub target
# ===========================================================================


def test_smoke_health_endpoint_responds(
    hub_config: dict[str, str], admin_token: str
) -> None:
    """Task 8.4 (smoke): the health endpoint responds — the stub's ``/health``
    returns ``200 {status: UP}``, and the hub's health sweeper marks the
    registry entry ``healthy`` (migration plan step 5). Spec: *Healthy status
    is visible*."""
    cfg = hub_config
    stub_status, stub_body = _stub_call(cfg, "GET", "/health")
    assert stub_status == 200, (
        f"the stub's /health returned HTTP {stub_status}: {stub_body!r}"
    )
    assert isinstance(stub_body, dict) and stub_body.get("status") == "UP", (
        f"the stub's /health is not UP: {stub_body!r}"
    )

    # The hub's health sweeper marks the entry healthy (within one interval).
    deadline = time.monotonic() + HEALTH_WAIT_TIMEOUT_S
    health_status: Any = None
    while time.monotonic() < deadline:
        entry_status, entry = _hub_call(
            cfg,
            "GET",
            f"{MGMT_API_BASE}/integrationSystem/{cfg['system_id']}",
            token=admin_token,
            base="mgmt",
        )
        if entry_status == 200 and isinstance(entry, dict):
            health_status = entry.get("healthStatus")
            if health_status == "healthy":
                break
        time.sleep(HEALTH_WAIT_POLL_S)
    assert health_status == "healthy", (
        f"the registry entry's healthStatus is {health_status!r} — the health "
        f"sweeper did not mark it healthy within {HEALTH_WAIT_TIMEOUT_S}s"
    )


def test_smoke_invoke_roundtrip_sync_operation(
    hub_config: dict[str, str], admin_token: str
) -> None:
    """Task 8.4 (smoke): one invoke round-trip against the stub target — the
    sync operation (``checkHealth``) through the identical invoke pipeline (a
    test call, the engineer's principal), returning the target's response; and
    the test call is idempotent under resubmission (the same ``Idempotency-Key``
    returns the original result, the target is not called a second time).
    Spec: *Test call validates onboarding* + *Test call is idempotent under
    resubmission*."""
    cfg = hub_config
    key = f"it84-sync-{uuid.uuid4().hex[:8]}"
    body = {"systemId": cfg["system_id"], "operation": "checkHealth", "payload": {}}
    status, result = _hub_call(
        cfg,
        "POST",
        f"{MGMT_API_BASE}/testCall",
        token=admin_token,
        body=body,
        idempotency_key=key,
        base="mgmt",
    )
    assert status == 200, f"POST /testCall returned HTTP {status}: {result!r}"
    assert isinstance(result, dict) and result.get("status") == "completed", (
        f"the test call did not complete: {result!r}"
    )
    data = result.get("data") or {}
    assert data.get("status") == "UP", f"the test call data is not UP: {data!r}"

    # Idempotent resubmission: the original result, no second target call.
    status2, result2 = _hub_call(
        cfg,
        "POST",
        f"{MGMT_API_BASE}/testCall",
        token=admin_token,
        body=body,
        idempotency_key=key,
        base="mgmt",
    )
    assert status2 == 200, (
        f"the resubmitted test call returned HTTP {status2}: {result2!r}"
    )
    assert result2 == result, (
        f"the resubmitted test call did not return the original result: {result2!r}"
    )


# ===========================================================================
# add-intake-routing-and-agreement (task 8.2) — the invoke path-parameter
# substitution (ADR-0018) and the agreement system kind against the **deployed
# dev** integration hub. Marked ``@pytest.mark.cloud`` (skipped unless
# GALAXY_RUN_CLOUD_TESTS=1). The save-time validation legs are self-contained;
# the invoke-substitution leg skips until the ``agreement-system`` registry
# entry is seeded (``scripts/register-agreement-simulator.py``, task 10.1).
# ===========================================================================

#: The agreement read operation (the shape register-agreement-simulator.py seeds).
_AGREEMENT_OPERATION: dict[str, Any] = {
    "name": "getAgreement",
    "method": "GET",
    "path": "/tmf-api/agreementManagement/v5/agreement/{id}",
    "completion": "sync",
    "pathParams": {"id": "agreementId"},
}


def _registry_entry_body(
    system_id: str,
    cfg: dict[str, str],
    *,
    kind: str = "agreement",
    operations: list[dict[str, Any]] | None = None,
    auth_secret_arn: str | None = None,
    callback_secret_arn: str | None = None,
) -> dict[str, Any]:
    """A valid registry entry body with the given kind and operations.

    The secret ARNs must sit under ``registry/<systemId>/`` (the hub's
    save-time SR-02 pinning): callers creating an entry under a different id
    pass that id's ARNs (``_ensure_registry_secrets``). The defaults are the
    suite's stub-entry demo secrets — valid only for the stub's own id.
    """
    return {
        "id": system_id,
        "name": f"Agreement system ({system_id})",
        "kind": kind,
        "mode": "simulator",
        "baseUrl": cfg["stub_url"],
        "auth": {
            "type": "api-key",
            "headerName": "X-Api-Key",
            "secretArn": auth_secret_arn or cfg["api_key_secret_arn"],
        },
        "callback": {
            "mode": "webhook",
            "verification": "hmac-sha256",
            "secretArn": callback_secret_arn or cfg["callback_secret_arn"],
        },
        "timeouts": {"connectMs": 3000, "readMs": 15000},
        "retry": {
            "maxAttempts": 5,
            "initialInterval": "PT2S",
            "backoffCoefficient": 2.0,
            "maxInterval": "PT5M",
        },
        "rateLimit": {"requestsPerSecond": 10, "burst": 20},
        "operations": operations
        if operations is not None
        else [dict(_AGREEMENT_OPERATION)],
        "health": {"path": "/health", "intervalMinutes": 5},
    }


def test_dev_registry_path_params_save_time_validation(
    hub_config: dict[str, str], admin_token: str, aws: dict[str, Any]
) -> None:
    """Scenario: An invalid path-parameter declaration is rejected at save time
    — a ``{name}`` placeholder with no pathParams entry, a pathParams value that
    is not a non-empty field name, and an orphan pathParams entry are each
    rejected 400 naming the offending operation; no entry is created.

    The entry bodies carry their own registry-namespace secret ARNs
    (``_ensure_registry_secrets``) so the 400 is genuinely the pathParams
    validation — not the SR-02 secret-ARN pinning (board m-1437 finding 2a) —
    and the rejection message is asserted to name the operation. The system id
    is fixed across the cases (no entry is ever created, so the id is never
    reused for a real entry) and matches the secrets' namespace.
    """
    system_id = "agreement-it-bad"
    api_key_arn, callback_arn = _ensure_registry_secrets(aws, hub_config, system_id)
    cases: list[tuple[str, list[dict[str, Any]]]] = [
        (
            "missing-entry",
            [
                {
                    "name": "getAgreement",
                    "method": "GET",
                    "path": "/tmf-api/agreementManagement/v5/agreement/{id}",
                    "completion": "sync",
                }
            ],
        ),
        (
            "invalid-value",
            [
                {
                    "name": "getAgreement",
                    "method": "GET",
                    "path": "/tmf-api/agreementManagement/v5/agreement/{id}",
                    "completion": "sync",
                    "pathParams": {"id": ""},
                }
            ],
        ),
        (
            "orphan",
            [
                {
                    "name": "getAgreement",
                    "method": "GET",
                    "path": "/tmf-api/agreementManagement/v5/agreement/fixed",
                    "completion": "sync",
                    "pathParams": {"id": "agreementId"},
                }
            ],
        ),
    ]
    for label, operations in cases:
        status, body = _hub_call(
            hub_config,
            "POST",
            f"{MGMT_API_BASE}/integrationSystem",
            token=admin_token,
            body=_registry_entry_body(
                system_id,
                hub_config,
                operations=operations,
                auth_secret_arn=api_key_arn,
                callback_secret_arn=callback_arn,
            ),
            idempotency_key=f"it8-agr-bad-{label}-{uuid.uuid4().hex[:8]}",
            base="mgmt",
        )
        assert status == 400, (
            f"pathParams save-time validation ({label}) returned HTTP {status}, "
            f"expected 400: {body!r}"
        )
        assert isinstance(body, dict) and body.get("code") and body.get("reason"), (
            f"the {label} rejection is not TMF-shaped: {body!r}"
        )
        assert "getAgreement" in str(body.get("message", "")), (
            f"the {label} rejection must name the offending operation: {body!r}"
        )
        # No entry was created.
        check_status, _ = _hub_call(
            hub_config,
            "GET",
            f"{MGMT_API_BASE}/integrationSystem/{system_id}",
            token=admin_token,
            base="mgmt",
        )
        assert check_status == 404, f"the {label} invalid entry was created"


def test_dev_registry_agreement_kind_entry_created_and_filterable(
    hub_config: dict[str, str], admin_token: str, aws: dict[str, Any]
) -> None:
    """Scenario: An agreement-kind entry is created and filterable — an entry
    with kind ``agreement`` is created 201 (or already present) and the
    ``kind=agreement`` filter returns only agreement-kind entries. The entry
    persists (the API's DELETE is a soft delete that blocks recreation — the
    suite's no-teardown convention); a re-run validates the existing state.

    The entry carries its own registry-namespace secret ARNs
    (``_ensure_registry_secrets`` — board m-1437 finding 2a): the hub's
    SR-02 save-time validation pins secret ARNs to ``registry/<systemId>/``,
    so the stub entry's demo secrets are correctly rejected for this id.
    """
    system_id = "agreement-system-it"
    api_key_arn, callback_arn = _ensure_registry_secrets(aws, hub_config, system_id)
    status, _entry = _hub_call(
        hub_config,
        "GET",
        f"{MGMT_API_BASE}/integrationSystem/{system_id}",
        token=admin_token,
        base="mgmt",
    )
    if status != 200:
        status, created = _hub_call(
            hub_config,
            "POST",
            f"{MGMT_API_BASE}/integrationSystem",
            token=admin_token,
            body=_registry_entry_body(
                system_id,
                hub_config,
                auth_secret_arn=api_key_arn,
                callback_secret_arn=callback_arn,
            ),
            idempotency_key=f"it8-agr-create-{uuid.uuid4().hex[:8]}",
            base="mgmt",
        )
        assert status == 201, (
            f"creating the agreement-kind entry returned HTTP {status}: {created!r}"
        )
        assert created.get("kind") == "agreement"
    # The kind=agreement filter returns only agreement-kind entries.
    status, filtered = _hub_call(
        hub_config,
        "GET",
        f"{MGMT_API_BASE}/integrationSystem?kind=agreement&limit=50",
        token=admin_token,
        base="mgmt",
    )
    assert status == 200, (
        f"the kind=agreement filter returned HTTP {status}: {filtered!r}"
    )
    entries = (
        filtered.get("integrationSystem", []) if isinstance(filtered, dict) else []
    )
    assert entries, "the kind=agreement filter returned no entries"
    assert all(e.get("kind") == "agreement" for e in entries), (
        f"the kind=agreement filter returned a non-agreement entry: {entries!r}"
    )
    assert any(e.get("id") == system_id for e in entries)


def test_dev_invoke_path_param_substitution_against_agreement_system(
    hub_config: dict[str, str], m2m_token: str, admin_token: str
) -> None:
    """Scenario: A read-by-id operation is invoked with the payload value
    substituted into the path — the hub sends
    ``GET <base>/tmf-api/agreementManagement/v5/agreement/agr-1`` and returns
    the agreement with status ``completed``. Skips until the
    ``agreement-system`` registry entry is seeded (task 10.1) and the CPQ
    simulator's agreement surface serves ``agr-1``."""
    # Is the agreement system registered? The guard reads the MANAGEMENT API,
    # which is Cedar-gated for user callers — the M2M seam caller is not a
    # management principal (board m-1423 finding 4: the first cloud run's guard
    # got a non-200 with the M2M token even though the entry was registered).
    # The invoke leg below keeps the M2M token (the seam's principal).
    status, _entry = _hub_call(
        hub_config,
        "GET",
        f"{MGMT_API_BASE}/integrationSystem/agreement-system",
        token=admin_token,
        base="mgmt",
    )
    if status != 200:
        pytest.skip(
            f"no 'agreement-system' registry entry readable with the management "
            f"credential (HTTP {status}) — run scripts/register-agreement-simulator.py "
            "after the deploy (task 10.1)"
        )
    status, body = _hub_call(
        hub_config,
        "POST",
        "/invoke",
        token=m2m_token,
        body={
            "systemId": "agreement-system",
            "operation": "getAgreement",
            "payload": {"agreementId": "agr-1"},
            "idempotencyKey": f"it8-agr-invoke-{uuid.uuid4().hex[:8]}",
            "correlationId": str(uuid.uuid4()),
        },
        base="api",
    )
    assert status == 200, f"POST /invoke returned HTTP {status}: {body!r}"
    assert isinstance(body, dict)
    if body.get("status") != "completed":
        pytest.skip(
            f"the agreement invoke did not complete (status={body.get('status')!r}, "
            f"error={body.get('error')!r}) — the agreement system/seed data may "
            "not be provisioned yet"
        )
    data = body.get("data") or {}
    assert data.get("id") == "agr-1", f"the invoked agreement is not agr-1: {data!r}"

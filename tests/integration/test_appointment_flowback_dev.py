"""Deploy-gated dev integration tests for the appointment-flowback path
(add-appointment-flowback, task 9.3 — the design › Test design hooks legs
that need the deployed infrastructure).

**Deploy-gated — written, not run.** These legs need group 8's deployment
(the notifications route on ``Galaxy-dev-IntegrationHub`` — task 8.3 — and
the flowback queue + consumer + hub registration on
``Galaxy-dev-ProjectManagement`` — task 8.4). They are marked
``@pytest.mark.cloud`` and **skip by default**; run them after the deploy
stage (task 11.1) with::

    GALAXY_RUN_CLOUD_TESTS=1 uv run pytest tests/integration/test_appointment_flowback_dev.py -q

Coverage (the design's smoke list, task 11.1):

- the hub ingress response table against the **deployed** route: signed
  booking → ``200 accepted``, identical re-delivery → ``200 duplicate``,
  unsigned → 401, unknown system → 404, oversized body → 400;
- the end-to-end flowback: a signed booking for a seeded project appears in
  the deployed PM appointment list with source attribution (``ext-sched`` /
  the run's external reference), a re-delivery does not duplicate it, the
  unassigned PM gets 403 with no data, and a native PATCH on the external
  record is refused 409 (D8).

Configuration is resolved from ``infra/cdk-outputs.dev.json``. The registry
callback secret and the demo users' passwords are read from **Secrets
Manager at run time** and never hard-coded (TM-06); the fixture HMAC secret
value below is a suite-local dummy for an entry the suite itself provisions.
The API URLs are guarded like the other dev suites (TM-03): only https
endpoints on ``*.execute-api.us-east-2.amazonaws.com`` are accepted.

Re-runnable: the module fixture ensures the registry entry + the active
notification mapping exist (creating them when absent — **no teardown
delete**: the API's soft delete still occupies the primary key, the hub dev
suite's lesson). Ordering follows the delivered save-time rules: the entry
first (its prefixed inbound declaration is a forward-looking ref accepted
before the mapping exists), then the mapping, then activation — because
``mappings.create_mapping`` requires a live registry entry. The seeded
project is run-scoped and cleaned at teardown.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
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

INTEGRATION_HUB_STACK = "Galaxy-dev-IntegrationHub"
PROJECT_MANAGEMENT_STACK = "Galaxy-dev-ProjectManagement"
COMPONENT_IDENTITIES_STACK = "Galaxy-dev-ComponentIdentities"
FOUNDATION_STACK = "Galaxy-dev-Foundation"

#: API base paths (contract › servers).
HUB_MGMT_API_BASE = "/tmf-api/integrationHubManagement/v5"
PM_API_BASE = "/tmf-api/projectManagement/v5"

#: The suite's registry entry (the contract's externalScheduling example).
SYSTEM_ID = "ext-sched"
MAPPING_ID = "appointment-notification"
CALLBACK_SECRET_NAME = f"galaxy/dev/integration-hub/registry/{SYSTEM_ID}/callback-hmac"
#: The suite-local dummy HMAC secret (the suite provisions the secret and
#: signs with it; never a real credential — TM-06).
CALLBACK_SECRET_VALUE = "flowback-dev-suite-hmac-secret"

#: The vendor payload shape the active mapping consumes (the design's
#: canonical fixture — the same expression the service suite pins).
MAPPING_EXPRESSION = """
{
  "eventKind": changeType,
  "externalRef": appointmentId,
  "notificationId": eventId,
  "projectRef": projectCode,
  "siteRef": siteCode,
  "category": category,
  "validForStart": windowStart,
  "validForEnd": windowEnd,
  "state": status
}
"""

#: The seeded demo customer the PM fixture is assigned to (the delivered
#: PM→customer assignment; the PM dev suite's constant).
SEEDED_CUSTOMER_A = "customer-a"

#: The non-assigned PM demo user (the PM dev suite's constant) for the 403
#: leg. Its password is read from Secrets Manager at run time (TM-06).
UNASSIGNED_PM_USERNAME = "galaxy-pm-unassigned"
UNASSIGNED_PM_PASSWORD_SECRET = "galaxy/dev/identity/pm-unassigned-user-password"

#: TM-03 URL guard (same policy as the other dev integration suites).
ALLOWED_HOST_SUFFIX = "execute-api.us-east-2.amazonaws.com"

REQUEST_TIMEOUT_S = 30

#: The flowback path latency (bus rule → queue → consumer → DSQL → read).
#: The PM dev suite's async-settle precedent.
FLOWBACK_SETTLE_S = 240
FLOWBACK_POLL_INTERVAL_S = 6


class IntegrationError(AssertionError):
    """A real-AWS integration check failed."""


def run_id() -> str:
    """A per-run suffix (the PM dev suite's pattern) — run-scoped external
    references keep re-runs collision-free against the dedupe triple."""
    return os.environ.get("GALAXY_FLOWBACK_RUN_ID") or uuid.uuid4().hex[:8]


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def flowback_config(identity_config: dict[str, str]) -> dict[str, str]:
    """The deployed hub + PM endpoints and the DSQL host (skip if not
    deployed). TM-03 URL guard on every API URL."""
    if not OUTPUTS_FILE.exists():
        pytest.skip(f"{OUTPUTS_FILE} not found — deploy the stacks first")
    data = json.loads(OUTPUTS_FILE.read_text())

    hub = data.get(INTEGRATION_HUB_STACK) or {}
    pm = data.get(PROJECT_MANAGEMENT_STACK) or {}
    foundation = data.get(FOUNDATION_STACK) or {}
    if not hub.get("ApiUrl"):
        pytest.skip(
            f"{OUTPUTS_FILE} has no '{INTEGRATION_HUB_STACK}' ApiUrl — the "
            "integration-hub stack is not deployed yet (task 8.3)"
        )
    if not pm.get("ApiEndpoint"):
        pytest.skip(
            f"{OUTPUTS_FILE} has no '{PROJECT_MANAGEMENT_STACK}' ApiEndpoint — "
            "the project-management stack is not deployed yet (task 8.4)"
        )
    dsql_host = foundation.get("DsqlClusterEndpoint")
    if not dsql_host:
        pytest.skip(f"{FOUNDATION_STACK} outputs missing DsqlClusterEndpoint")

    hub_url = str(hub["ApiUrl"]).rstrip("/")
    pm_url = str(pm["ApiEndpoint"]).rstrip("/")
    for url in (hub_url, pm_url):
        parsed = urllib.parse.urlparse(url)
        host = parsed.hostname or ""
        if parsed.scheme != "https" or not (
            host == ALLOWED_HOST_SUFFIX or host.endswith("." + ALLOWED_HOST_SUFFIX)
        ):
            raise IntegrationError(
                f"TM-03 URL guard: refusing non-us-east-2 API URL '{url}'"
            )

    # The admin DSQL connection (project seeding / teardown) reads these.
    os.environ["GALAXY_DSQL_HOST"] = str(dsql_host)
    os.environ["GALAXY_DSQL_REGION"] = identity_config["region"]
    os.environ["GALAXY_DSQL_USER"] = "admin"

    return {
        "hub_url": hub_url,
        "pm_url": pm_url,
        "region": identity_config["region"],
        "run": run_id(),
    }


@pytest.fixture(scope="module")
def aws(flowback_config: dict[str, str]) -> dict[str, Any]:
    try:
        import boto3
    except ImportError:
        pytest.skip("boto3 is required for the cloud integration tests")
    session = boto3.Session()  # honours AWS_PROFILE (aws-toolkit)
    return {
        "secretsmanager": session.client(
            "secretsmanager", region_name=flowback_config["region"]
        ),
    }


@pytest.fixture(scope="module", autouse=True)
def flowback_seed(
    flowback_config: dict[str, str],
    aws: dict[str, Any],
    admin_token: str,
) -> None:
    """Ensure the suite's registry prerequisites exist: the callback HMAC
    secret, the ``ext-sched`` entry (with the inbound declaration — the
    contract's externalScheduling example) and the **active** notification
    mapping. No teardown delete (the soft-delete-blocks-recreate lesson —
    the hub dev suite's fixture docstring)."""
    cfg = flowback_config
    # 1. The callback secret (dummy value — the suite signs with it).
    try:
        aws["secretsmanager"].create_secret(
            Name=CALLBACK_SECRET_NAME, SecretString=CALLBACK_SECRET_VALUE
        )
    except aws["secretsmanager"].exceptions.ResourceExistsException:
        pass
    account = str(
        aws["secretsmanager"]
        .describe_secret(SecretId=CALLBACK_SECRET_NAME)["ARN"]
        .split(":")[4]
    )
    secret_arn = (
        f"arn:aws:secretsmanager:us-east-2:{account}:secret:{CALLBACK_SECRET_NAME}"
    )

    # 2. The registry entry (the contract's externalScheduling example).
    # Created/ensured BEFORE the mapping: `mappings.create_mapping` requires
    # a live registry entry (400 UnknownReference otherwise). The entry's
    # `inbound.notification.mapping` is the prefixed forward-looking ref
    # `ext-sched/appointment-notification` — accepted before the mapping
    # exists (`registry._check_inbound_mapping` returns when the row is
    # absent).
    status, entry = _call(
        cfg,
        "GET",
        f"{HUB_MGMT_API_BASE}/integrationSystem/{SYSTEM_ID}",
        token=admin_token,
    )
    if status == 200 and isinstance(entry, dict):
        inbound = entry.get("inbound") or {}
        assert (inbound.get("notification") or {}).get("mapping"), (
            f"the existing {SYSTEM_ID} entry declares no inbound notification "
            f"channel: {entry!r}"
        )
    else:
        assert status == 404, (
            f"GET /integrationSystem/{SYSTEM_ID} returned HTTP {status}: {entry!r}"
        )
        status, created = _call(
            cfg,
            "POST",
            f"{HUB_MGMT_API_BASE}/integrationSystem",
            token=admin_token,
            body={
                "id": SYSTEM_ID,
                "name": "External Scheduling (flowback dev suite)",
                "kind": "fulfillment",
                "mode": "simulator",
                "baseUrl": "https://ext-sched-sim.test",
                "auth": {"type": "none"},
                "callback": {
                    "mode": "webhook",
                    "verification": "hmac-sha256",
                    "secretArn": secret_arn,
                },
                "timeouts": {"connectMs": 3000, "readMs": 15000},
                "retry": {
                    "maxAttempts": 5,
                    "initialInterval": "PT2S",
                    "backoffCoefficient": 2.0,
                    "maxInterval": "PT5M",
                },
                "rateLimit": {"requestsPerSecond": 10, "burst": 20},
                # One minimal valid operation: SystemCreate declares
                # operations min_length=1 (the contract's externalScheduling
                # example shape). The notifications route makes no outbound
                # call, so the operation is inert for the flowback path.
                "operations": [
                    {
                        "name": "bookAppointment",
                        "method": "POST",
                        "path": "/appointments",
                        "completion": "sync",
                    }
                ],
                "health": {"path": "/health", "intervalMinutes": 5},
                "inbound": {"notification": {"mapping": f"{SYSTEM_ID}/{MAPPING_ID}"}},
            },
            idempotency_key=f"fb-sys-{uuid.uuid4().hex[:8]}",
        )
        if status == 409:
            raise IntegrationError(
                f"POST /integrationSystem returned 409 — a **soft-deleted** row for "
                f"'{SYSTEM_ID}' still occupies the hub_system primary key (the "
                "hub dev suite's lesson). Revive it (DSQL: UPDATE hub_system SET "
                "deleted_at=NULL WHERE id=...) or hard-delete the row."
            )
        assert status == 201, (
            f"POST /integrationSystem failed with HTTP {status}: {created!r}"
        )

    # 3. The mapping (create `proposed` when absent, then activate). Runs
    # after the entry exists — `create_mapping` requires a live system row.
    status, listed = _call(
        cfg,
        "GET",
        f"{HUB_MGMT_API_BASE}/mapping?systemId={SYSTEM_ID}&id={MAPPING_ID}&limit=50",
        token=admin_token,
    )
    assert status == 200, f"GET /mapping failed with HTTP {status}: {listed!r}"
    versions = listed.get("mapping", []) if isinstance(listed, dict) else []
    if not versions:
        status, created = _call(
            cfg,
            "POST",
            f"{HUB_MGMT_API_BASE}/mapping",
            token=admin_token,
            body={
                "id": MAPPING_ID,
                "systemId": SYSTEM_ID,
                "direction": "notification",
                "status": "proposed",
                "description": "appointment-flowback dev-suite mapping",
                "expression": MAPPING_EXPRESSION,
            },
            idempotency_key=f"fb-map-{uuid.uuid4().hex[:8]}",
        )
        assert status == 201, f"POST /mapping failed with HTTP {status}: {created!r}"
        status, listed = _call(
            cfg,
            "GET",
            f"{HUB_MGMT_API_BASE}/mapping?systemId={SYSTEM_ID}&id={MAPPING_ID}&limit=50",
            token=admin_token,
        )
        assert status == 200
        versions = listed.get("mapping", []) if isinstance(listed, dict) else []
    latest = max(versions, key=lambda v: int(v.get("version", 0)), default=None)
    if latest is not None and latest.get("status") == "proposed":
        status, activated = _call(
            cfg,
            "POST",
            f"{HUB_MGMT_API_BASE}/mapping/{MAPPING_ID}/activate",
            token=admin_token,
            idempotency_key=f"fb-act-{uuid.uuid4().hex[:8]}",
        )
        assert status == 200, (
            f"POST /mapping/{MAPPING_ID}/activate failed with HTTP {status}: "
            f"{activated!r}"
        )


@pytest.fixture(scope="module")
def seeded_project(flowback_config: dict[str, str]) -> dict[str, str]:
    """Seed a project + site for the assigned customer directly in DSQL (the
    PM dev suite's direct-DSQL pattern) and clean the run's rows at
    teardown. Returns ``{"project_id": …, "site_code": …}``."""
    from galaxy_common import db

    project_id = str(uuid.uuid4())
    site_code = "site-a"

    def work(conn: Any) -> None:
        conn.execute(
            "INSERT INTO project_customer_project "
            "(id, customer_external_id, name, description, state, source) "
            "VALUES (%s, %s, %s, %s, 'active', 'manual')",
            (project_id, SEEDED_CUSTOMER_A, "Flowback dev project", None),
        )
        conn.execute(
            "INSERT INTO project_site "
            "(customer_project_id, site_code, site_name, place_ref) "
            "VALUES (%s, %s, %s, %s)",
            (project_id, site_code, "Site A", json.dumps({"code": site_code})),
        )

    db.transaction(work)
    yield {"project_id": project_id, "site_code": site_code}

    def cleanup(conn: Any) -> None:
        conn.execute(
            "DELETE FROM project_appointment WHERE customer_project_id = %s",
            (project_id,),
        )
        conn.execute(
            "DELETE FROM project_flowback_rejection WHERE customer_project_id = %s",
            (project_id,),
        )
        conn.execute(
            "DELETE FROM project_outbox WHERE aggregate_id = %s", (project_id,)
        )
        conn.execute(
            "DELETE FROM project_site WHERE customer_project_id = %s", (project_id,)
        )
        conn.execute(
            "DELETE FROM project_customer_project WHERE id = %s", (project_id,)
        )

    try:
        db.transaction(cleanup)
    except Exception as exc:  # re-raised as an integration failure
        raise IntegrationError(f"project-row cleanup failed: {exc}") from exc


@pytest.fixture(scope="module")
def unassigned_pm_token(identity_config: dict[str, str], secrets_manager: Any) -> str:
    """The **non-assigned** PM access token for the 403 leg (the PM dev
    suite's fixture). Skips when the deploy stage has not created the user."""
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
    base: str = "hub",
) -> tuple[int, Any]:
    """Call a deployed endpoint; return ``(status, parsed-body-or-raw)``.

    ``base`` selects the endpoint: ``hub`` (the hub API root — the
    notification ingress + the management family) or ``pm`` (the
    project-management API).
    """
    root = {"hub": cfg["hub_url"], "pm": cfg["pm_url"]}[base]
    url = root + path
    headers = {"Accept": "application/json", "X-Correlation-Id": str(uuid.uuid4())}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if idempotency_key:
        headers["Idempotency-Key"] = idempotency_key
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    status, _, raw = _http_request(method, url, headers=headers, data=data)
    return status, _parse(raw)


def _sign(body: str, *, timestamp: int | None = None) -> dict[str, str]:
    """The delivered HMAC canonical string: ``<X-Galaxy-Timestamp>.<raw
    body>`` (the contract › receiveNotification)."""
    ts = str(timestamp if timestamp is not None else int(time.time()))
    canonical = f"{ts}.{body}".encode()
    signature = hmac.new(
        CALLBACK_SECRET_VALUE.encode("utf-8"), canonical, hashlib.sha256
    ).hexdigest()
    return {"X-Galaxy-Signature": signature, "X-Galaxy-Timestamp": ts}


def _notification(
    cfg: dict[str, str],
    project_id: str,
    *,
    external_ref: str,
    event_id: str | None = None,
    change_type: str = "create",
    status: str | None = None,
    window_start: str = "2027-02-10T09:00:00Z",
    window_end: str = "2027-02-10T11:00:00Z",
) -> tuple[str, dict[str, str]]:
    """A signed vendor notification delivery (body, headers)."""
    payload: dict[str, Any] = {
        "eventId": event_id or f"notif-{uuid.uuid4().hex[:12]}",
        "appointmentId": external_ref,
        "projectCode": project_id,
        "siteCode": "site-a",
        "category": "siteSurvey",
        "windowStart": window_start,
        "windowEnd": window_end,
        "changeType": change_type,
        "status": status,
    }
    body = json.dumps(payload)
    return body, _sign(body)


def _post_notification(
    cfg: dict[str, str], body: str, headers: dict[str, str]
) -> tuple[int, Any]:
    url = f"{cfg['hub_url']}/notifications/{SYSTEM_ID}"
    full = {**headers, "Content-Type": "application/json", "Accept": "application/json"}
    status, _, raw = _http_request("POST", url, headers=full, data=body.encode())
    return status, _parse(raw)


def _list_appointments(
    cfg: dict[str, str], token: str, project_id: str
) -> tuple[int, list[dict[str, Any]], dict[str, str]]:
    url = f"{cfg['pm_url']}{PM_API_BASE}/appointment?customerProjectId={project_id}&limit=100"
    status, headers, raw = _http_request(
        "GET",
        url,
        headers={"Accept": "application/json", "Authorization": f"Bearer {token}"},
    )
    body = _parse(raw)
    items = body if isinstance(body, list) else []
    return status, items, {k.lower(): v for k, v in headers.items()}


def _wait_for_appointment(
    cfg: dict[str, str], token: str, project_id: str, external_ref: str
) -> dict[str, Any]:
    """Poll the deployed PM list until the flowback lands (the bus → queue →
    consumer path is asynchronous)."""
    deadline = time.monotonic() + FLOWBACK_SETTLE_S
    while time.monotonic() < deadline:
        status, items, _ = _list_appointments(cfg, token, project_id)
        if status == 200:
            for item in items:
                if item.get("sourceExternalRef") == external_ref:
                    return item
        time.sleep(FLOWBACK_POLL_INTERVAL_S)
    raise IntegrationError(
        f"the external appointment {external_ref} did not flow back into the "
        f"PM list within {FLOWBACK_SETTLE_S}s"
    )


# ---------------------------------------------------------------------------
# Leg 1 — the hub ingress response table against the deployed route
# ---------------------------------------------------------------------------


def test_dev_notification__signed_booking_is_accepted_and_redelivery_acks_duplicate(
    flowback_config: dict[str, str], seeded_project: dict[str, str]
) -> None:
    """The spec's accepted leg + the dedupe leg against the deployed route:
    a signed booking → ``200 {result: accepted}``; the identical
    re-delivery → ``200 {result: duplicate}`` (no second event — the
    dedupe triple)."""
    cfg = flowback_config
    external_ref = f"ext-appt-{cfg['run']}-accept"
    body, headers = _notification(
        cfg, seeded_project["project_id"], external_ref=external_ref
    )
    status, result = _post_notification(cfg, body, headers)
    assert status == 200, f"signed booking rejected with HTTP {status}: {result!r}"
    assert result == {"result": "accepted"}, result

    # The identical re-delivery (same body → same signature, same dedupe
    # triple) acks as duplicate.
    status, result = _post_notification(cfg, body, headers)
    assert status == 200, f"re-delivery rejected with HTTP {status}: {result!r}"
    assert result == {"result": "duplicate"}, result


def test_dev_notification__unsigned_notification_is_rejected_401(
    flowback_config: dict[str, str], seeded_project: dict[str, str]
) -> None:
    """The spec's unsigned leg: no signature → 401, nothing mapped, nothing
    published."""
    cfg = flowback_config
    external_ref = f"ext-appt-{cfg['run']}-unsigned"
    body, _ = _notification(
        cfg, seeded_project["project_id"], external_ref=external_ref
    )
    status, result = _post_notification(cfg, body, {})
    assert status == 401, f"unsigned delivery answered HTTP {status}: {result!r}"
    assert isinstance(result, dict) and result.get("reason") in (
        "InvalidSignature",
        "Unauthorized",
    ), result


def test_dev_notification__unknown_system_is_rejected_404(
    flowback_config: dict[str, str],
) -> None:
    """The spec's unregistered leg: an unknown system id → 404 TMF Error,
    nothing published."""
    cfg = flowback_config
    body = json.dumps({"eventId": "evt-x", "appointmentId": "ext-x"})
    url = f"{cfg['hub_url']}/notifications/no-such-system"
    status, _, raw = _http_request(
        "POST",
        url,
        headers={"Content-Type": "application/json", "Accept": "application/json"},
        data=body.encode(),
    )
    assert status == 404, f"unknown system answered HTTP {status}: {raw!r}"
    result = _parse(raw)
    assert isinstance(result, dict) and result.get("reason") == "NotFound", result


def test_dev_notification__oversized_body_is_rejected_400(
    flowback_config: dict[str, str], seeded_project: dict[str, str]
) -> None:
    """The route's 256 KB bound: an oversized body → 400 PayloadTooLarge,
    before any evaluation."""
    cfg = flowback_config
    payload = {
        "eventId": "evt-big",
        "appointmentId": f"ext-appt-{cfg['run']}-big",
        "projectCode": seeded_project["project_id"],
        "siteCode": "site-a",
        "category": "siteSurvey",
        "windowStart": "2027-02-10T09:00:00Z",
        "windowEnd": "2027-02-10T11:00:00Z",
        "changeType": "create",
        "filler": "x" * (256 * 1024 + 1),
    }
    body = json.dumps(payload)
    status, result = _post_notification(cfg, body, _sign(body))
    assert status == 400, f"oversized body answered HTTP {status}: {result!r}"
    assert isinstance(result, dict) and result.get("reason") == "PayloadTooLarge", (
        result
    )


# ---------------------------------------------------------------------------
# Leg 2 — the end-to-end flowback into the deployed PM appointment view
# ---------------------------------------------------------------------------


def test_dev_flowback__external_booking_appears_in_the_pm_list_with_attribution(
    flowback_config: dict[str, str],
    seeded_project: dict[str, str],
    pm_token: str,
) -> None:
    """The spec's flowback leg, end to end: a signed booking for the seeded
    project appears in the deployed PM appointment list with source
    attribution (``ext-sched`` / the run's external reference) and the
    notification's window; a re-delivery does not duplicate it."""
    cfg = flowback_config
    external_ref = f"ext-appt-{cfg['run']}-flow"
    body, headers = _notification(
        cfg, seeded_project["project_id"], external_ref=external_ref
    )
    status, result = _post_notification(cfg, body, headers)
    assert status == 200, f"signed booking rejected with HTTP {status}: {result!r}"

    item = _wait_for_appointment(
        cfg, pm_token, seeded_project["project_id"], external_ref
    )
    assert item["source"] == "external"
    assert item["sourceSystemId"] == SYSTEM_ID
    assert item["sourceExternalRef"] == external_ref
    assert item["validFor"]["start"] == "2027-02-10T09:00:00+00:00"
    assert item["category"] == "siteSurvey"
    # The TMF630 headers count the external appointment with the others.
    status, items, headers = _list_appointments(
        cfg, pm_token, seeded_project["project_id"]
    )
    assert status == 200
    assert headers.get("x-total-count") == str(len(items))
    assert headers.get("x-result-count") == str(len(items))

    # A re-delivery (fresh eventId, same external ref) does not duplicate:
    # the match backstop updates the one record.
    body2, headers2 = _notification(
        cfg, seeded_project["project_id"], external_ref=external_ref
    )
    status, result = _post_notification(cfg, body2, headers2)
    assert status == 200, f"re-delivery rejected with HTTP {status}: {result!r}"
    time.sleep(FLOWBACK_POLL_INTERVAL_S * 2)  # let a (wrong) second ingest land
    status, items, _ = _list_appointments(cfg, pm_token, seeded_project["project_id"])
    assert status == 200
    matches = [i for i in items if i.get("sourceExternalRef") == external_ref]
    assert len(matches) == 1, f"the re-delivery duplicated the appointment: {matches!r}"


def test_dev_flowback__unassigned_pm_cannot_see_external_appointment(
    flowback_config: dict[str, str],
    seeded_project: dict[str, str],
    unassigned_pm_token: str,
) -> None:
    """The spec's scoping leg: the unassigned PM gets 403 with no data —
    the delivered Cedar row-filter, zero new policy (D11)."""
    cfg = flowback_config
    status, body = _call(
        cfg,
        "GET",
        f"{PM_API_BASE}/appointment?customerProjectId={seeded_project['project_id']}",
        token=unassigned_pm_token,
        base="pm",
    )
    assert status == 403, f"unassigned PM answered HTTP {status}: {body!r}"
    assert isinstance(body, dict) and body.get("code") == "403", body
    assert seeded_project["project_id"] not in json.dumps(body)


def test_dev_flowback__native_patch_on_external_record_is_refused_409(
    flowback_config: dict[str, str],
    seeded_project: dict[str, str],
    pm_token: str,
) -> None:
    """The D8 guard against the deployed API: a native PATCH on the external
    record is refused 409 StateConflict (the external system is
    authoritative); the record is unchanged."""
    cfg = flowback_config
    external_ref = f"ext-appt-{cfg['run']}-d8"
    body, headers = _notification(
        cfg, seeded_project["project_id"], external_ref=external_ref
    )
    status, result = _post_notification(cfg, body, headers)
    assert status == 200, f"signed booking rejected with HTTP {status}: {result!r}"
    item = _wait_for_appointment(
        cfg, pm_token, seeded_project["project_id"], external_ref
    )

    status, result = _call(
        cfg,
        "PATCH",
        f"{PM_API_BASE}/appointment/{item['id']}",
        token=pm_token,
        body={"status": "confirmed"},
        idempotency_key=f"fb-d8-{uuid.uuid4().hex[:8]}",
        base="pm",
    )
    assert status == 409, (
        f"native PATCH on the external record answered HTTP {status}: {result!r}"
    )
    assert isinstance(result, dict) and result.get("reason") == "StateConflict", result
    # The record is unchanged (still the ingested state).
    status, items, _ = _list_appointments(cfg, pm_token, seeded_project["project_id"])
    assert status == 200
    after = next(i for i in items if i.get("sourceExternalRef") == external_ref)
    assert after["status"] == item["status"]

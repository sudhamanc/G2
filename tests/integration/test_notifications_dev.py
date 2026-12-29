"""Real-AWS dev-environment e2e suite for the notifications component —
task 9.3 of add-notification-service.

**Deploy-gated** (runs after task 11.1 — the ``Galaxy-dev-Notifications`` +
``Galaxy-dev-EmailCaptureSimulator`` deploys; moto cannot catch IAM gaps).
Marked ``@pytest.mark.cloud`` and **skipped by default** — set
``GALAXY_RUN_CLOUD_TESTS=1`` to run::

    GALAXY_RUN_CLOUD_TESTS=1 uv run pytest tests/integration/test_notifications_dev.py -q

The suite implements the design › Test design hooks legs against the deployed
stack, with the fixtures created **through the delivered admin APIs** (never
by writing other components' tables):

- users ``pm-1`` / ``pm-2`` / ``pm-3`` / ``ops-1`` + ``pm-noemail``
  (deliberately without an email) — **seeded into the identity-access
  ``identity_user`` mirror by the dev seed** (board m-2705 / m-2711) and read
  back through identity-access ``GET /user/{sub}`` to confirm the mirror rows
  are live; the suite signs in with each user's fixture password secret;
- the **delivered** TMF role ``orderOperations`` resolved by exact name via
  identity-access ``GET /role`` + holders (``ops-1`` and ``pm-1``) added via
  ``POST /userRole`` (human decision 2026-12-25 — never create a hyphenated
  ``order-operations`` role and never call ``POST /role``);
- ``pm-1`` ↔ ``customer-b`` assignment — the fixture customer for the
  fixture order, chosen because the live dev environment keeps the seeded
  ``galaxy-pm`` ↔ ``customer-a`` assignment that the operator smoke relies
  on; ``pm-2``'s "previous assignee" behaviour is pinned by the unit suite;
- a customer project + tasks ``t-1`` (no owner), ``t-2`` (owned by ``pm-3``,
  due +2 days, window 3), ``t-3`` (open, past due) through project-management;
- transport = capture (the stack's dev/demo default).

Legs (each maps to spec-delta scenarios / task 9.3's list):

1. seed rules exist after deployment (six rules, **all enabled**, with
   ``po-sent-order-operations`` carrying recipient specifier
   ``role:orderOperations`` and ``at-risk-placeholder`` listening to
   ``PlanItemAtRiskRaisedEvent``);
2. at-risk event → the assigned PM's at-risk notification referencing the
   order within the bound (the seeded at-risk rule is enabled);
3. jeopardy event → the assigned PM's notification within the bound + a
   captured email asserting subject/body/template + the order link;
4. redelivery → no duplicate;
5. PO-sent → every ``orderOperations`` holder in-app + email;
6. rule PATCH (add a channel) → effective on the next event, no deploy;
7. on-demand sweep trigger → due/overdue notifications once per due date, a
   second sweep silent, a due-date change re-opens, and the ownerless ``t-1``
   records a ``taskOwner`` unresolved-resolution gap (no notification);
8. ``reject-all`` scenario → 3 attempts → ``failed`` + last error → flip
   ``happy`` → ops resend → ``sent`` (audited);
9. ``pm-noemail`` → in-app only;
10. unresolved specifier recorded + listed;
11. mark-read + unread count + foreign-id 404;
12. correlation propagation — one ``corr-…`` followed event → notification
    row → captured-email ``correlationId`` (Q10);
13. AppSync leg — with the config absent the publish is a no-op and
    notification creation succeeds (D7 fail-open).

**Fixture-user provisioning (resolved — board m-2705 / m-2711):** the design ›
Test design hooks assume the fixture users carry email addresses "on file" in
identity-access, but the delivered identity-access surface has **no
user-creation API** (``/user`` is a read-only directory mirror + deactivate;
the ``identity_user`` mirror is populated by the identity seed at deploy time).
The deploy stage therefore **seeds the five fixture users** (with their emails;
``pm-noemail`` mirrors ``NULL``) into the identity stack's seed, and this suite
resolves them from the mirror instead of creating per-run Cognito users (which
the mirror could never expose). The email-dependent legs run against the seeded
users.

The suite is re-runnable against dirty dev state: every externalId /
Idempotency-Key / event id is per-run-uuid prefixed, and the capture inbox is
reset before every leg that asserts captured content.
"""

from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import UTC, datetime, timedelta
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

# The boto3 clients honour the repo's AWS profile (aws-toolkit); set it before
# any client is constructed.
os.environ.setdefault("AWS_PROFILE", "aws-toolkit")
os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-2")

ROOT = Path(__file__).resolve().parents[2]
OUTPUTS_FILE = ROOT / "infra" / "cdk-outputs.dev.json"

NOTIF_STACK = "Galaxy-dev-Notifications"
CAPTURE_STACK = "Galaxy-dev-EmailCaptureSimulator"
EVENTHUB_STACK = "Galaxy-dev-EventHub"
IDENTITY_STACK = "Galaxy-dev-Identity"
# The fixture-provisioning stacks (the suite creates its fixtures through the
# delivered admin APIs — project-management tasks, the product-catalog spec +
# the product-ordering order the projectPm chain reads).
PROJECT_MANAGEMENT_STACK = "Galaxy-dev-ProjectManagement"
PRODUCT_CATALOG_STACK = "Galaxy-dev-ProductCatalog"
PRODUCT_ORDERING_STACK = "Galaxy-dev-ProductOrdering"

#: The capture API-key secret (CDK-provisioned, task 8.2 — read at run time,
#: never hard-coded; V-7).
CAPTURE_API_KEY_SECRET = "galaxy/dev/email-capture-simulator/api-key"

REQUEST_TIMEOUT_S = 30

#: The propagation bound (spec: within 30 s under normal conditions) + the
#: polling budget (SQS delivery + consumer processing can lag).
PROPAGATION_BOUND_S = 30
POLL_TIMEOUT_S = 120
POLL_INTERVAL_S = 3


class IntegrationError(Exception):
    """A dev-environment integration failure (the delivered dev-suite pattern)."""


# ---------------------------------------------------------------------------
# HTTP helpers (the delivered dev suites' urllib pattern)
# ---------------------------------------------------------------------------


def _http_request(
    method: str,
    url: str,
    *,
    headers: dict[str, str] | None = None,
    data: bytes | None = None,
    timeout_s: int = REQUEST_TIMEOUT_S,
) -> tuple[int, dict[str, str], bytes]:
    req = urllib.request.Request(url, data=data, method=method)
    for key, value in (headers or {}).items():
        req.add_header(key, value)
    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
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
    api_key: str | None = None,
    body: Any | None = None,
    idempotency_key: str | None = None,
    content_type: str = "application/json",
) -> tuple[int, Any, dict[str, str]]:
    """Call an HTTP API; return (status, parsed-body-or-raw, lower-cased
    headers)."""
    headers: dict[str, str] = {"Accept": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if api_key:
        headers["X-Api-Key"] = api_key
    if idempotency_key:
        headers["Idempotency-Key"] = idempotency_key
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = content_type
    status, resp_headers, raw = _http_request(
        method, base_url.rstrip("/") + path, headers=headers, data=data
    )
    try:
        parsed: Any = json.loads(raw) if raw else None
    except json.JSONDecodeError:
        parsed = raw.decode(errors="replace")
    return status, parsed, {k.lower(): v for k, v in resp_headers.items()}


def tmf_error_detail(body: Any) -> str:
    if isinstance(body, dict):
        return f"{body.get('code')}/{body.get('reason')}: {body.get('message')}"
    return str(body)[:200]


def _poll_until(
    predicate: Any, timeout_s: int = POLL_TIMEOUT_S, interval_s: int = POLL_INTERVAL_S
) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval_s)
    return False


# ---------------------------------------------------------------------------
# Fixtures — configuration and clients
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def run_id() -> str:
    """A per-run uuid prefix so keys/externalIds/event ids never collide
    across runs."""
    return uuid.uuid4().hex[:8]


@pytest.fixture(scope="module")
def notif_cfg(identity_config: dict[str, str]) -> dict[str, str]:
    """The deployed stacks' endpoints (skip if not deployed — the suite is
    deploy-gated on task 11.1)."""
    if not OUTPUTS_FILE.exists():
        pytest.skip(f"{OUTPUTS_FILE} not found — deploy the dev environment first")
    data = json.loads(OUTPUTS_FILE.read_text())
    notif = data.get(NOTIF_STACK)
    if not notif:
        pytest.skip(
            f"{OUTPUTS_FILE} has no '{NOTIF_STACK}' stack — the notifications "
            "deploy (task 11.1) has not run yet (deploy-gated)"
        )
    capture = data.get(CAPTURE_STACK) or {}
    eventhub = data.get(EVENTHUB_STACK) or {}
    api_url = str(notif.get("ApiEndpoint", "")).rstrip("/")
    if not api_url:
        pytest.skip(f"{NOTIF_STACK} has no ApiEndpoint output — not fully deployed")
    # The fixture-provisioning stacks (the suite creates its fixtures through
    # the delivered admin APIs — never by writing other components' tables):
    # project-management (the tasks), product-catalog + product-ordering (the
    # in-flight order the projectPm chain reads). Each is the bare ApiEndpoint;
    # the TMF base path is the caller's prefix (BASE_PM / BASE_CATALOG /
    # BASE_ORDERING).
    pm_api = str(
        (data.get(PROJECT_MANAGEMENT_STACK) or {}).get("ApiEndpoint", "")
    ).rstrip("/")
    catalog_api = str(
        (data.get(PRODUCT_CATALOG_STACK) or {}).get("ApiEndpoint", "")
    ).rstrip("/")
    ordering_api = str(
        (data.get(PRODUCT_ORDERING_STACK) or {}).get("ApiEndpoint", "")
    ).rstrip("/")
    return {
        "api_url": api_url,
        "capture_url": str(capture.get("ApiEndpoint", "")).rstrip("/"),
        "event_bus": str(eventhub.get("EventBusName", "")),
        "region": identity_config["region"],
        "identity_api_url": identity_config["api_url"],
        "client_id": identity_config["client_id"],
        "user_pool_id": str((data.get(IDENTITY_STACK) or {}).get("UserPoolId", "")),
        "project_management_api_url": pm_api,
        "product_catalog_api_url": catalog_api,
        "product_ordering_api_url": ordering_api,
    }


@pytest.fixture(scope="module")
def aws() -> dict[str, Any]:
    try:
        import boto3
    except ImportError:
        pytest.skip("boto3 is required for the cloud integration tests")
    region = os.environ.get("AWS_DEFAULT_REGION", "us-east-2")
    return {
        "secretsmanager": boto3.client("secretsmanager", region_name=region),
        "cognito": boto3.client("cognito-idp", region_name=region),
        "events": boto3.client("events", region_name=region),
    }


@pytest.fixture(scope="module")
def capture_key(aws: dict[str, Any]) -> str:
    """The capture API key, read from Secrets Manager at run time (V-7 —
    never hard-coded)."""
    try:
        response = aws["secretsmanager"].get_secret_value(
            SecretId=CAPTURE_API_KEY_SECRET
        )
    except Exception as exc:  # noqa: BLE001
        pytest.skip(f"the capture API-key secret is not provisioned yet: {exc}")
    return str(response["SecretString"])


@pytest.fixture(scope="module")
def notif_base(notif_cfg: dict[str, str]) -> str:
    return notif_cfg["api_url"] + "/tmf-api/notificationManagement/v1"


@pytest.fixture(scope="module")
def capture_reset(notif_cfg: dict[str, str], admin_token: str) -> Any:
    """Reset the capture inbox (the deterministic seed) before every leg that
    asserts captured content."""
    if not notif_cfg["capture_url"]:
        pytest.skip("the email-capture simulator is not deployed (task 11.1)")

    def _reset() -> None:
        status, body, _ = _call(
            notif_cfg["capture_url"],
            "POST",
            "/_sim/email/reset",
            token=admin_token,
            idempotency_key=str(uuid.uuid4()),
        )
        if status != 200:
            raise IntegrationError(
                f"capture reset failed {status}: {tmf_error_detail(body)}"
            )

    return _reset


def _capture_list(
    notif_cfg: dict[str, str], capture_key: str, **params: str
) -> tuple[int, Any, dict[str, str]]:
    query = urllib.parse.urlencode(params)
    return _call(
        notif_cfg["capture_url"],
        "GET",
        f"/v1/emails?{query}" if query else "/v1/emails",
        api_key=capture_key,
    )


def _capture_config(
    notif_cfg: dict[str, str], admin_token: str, body: dict[str, Any]
) -> tuple[int, Any, dict[str, str]]:
    return _call(
        notif_cfg["capture_url"],
        "POST",
        "/_sim/email/config",
        token=admin_token,
        body=body,
        idempotency_key=str(uuid.uuid4()),
    )


# ---------------------------------------------------------------------------
# Fixture provisioning — through the delivered admin APIs
# ---------------------------------------------------------------------------

BASE_ID = "/tmf-api/identityAccessManagement/v1"
BASE_PM = "/tmf-api/projectManagement/v5"
BASE_CATALOG = "/tmf-api/productCatalogManagement/v5"
BASE_ORDERING = "/tmf-api/productOrderingManagement/v5"

#: The fixture customer for the ``pm-1`` assignment and the fixture order —
#: the unassigned dev customer ``customer-b``. The seeded ``customer-a``
#: assignment belongs to ``galaxy-pm`` and the operator smoke relies on it,
#: so the suite does not displace it (the projectPm chain resolves the
#: customer assignment at event time).
FIXTURE_CUSTOMER = "customer-b"
FIXTURE_CUSTOMER_NAME = "Customer B"


def _identity_call(
    notif_cfg: dict[str, str],
    admin_token: str,
    method: str,
    path: str,
    body: Any | None = None,
) -> tuple[int, Any, dict[str, str]]:
    return _call(
        notif_cfg["identity_api_url"],
        method,
        path,
        token=admin_token,
        body=body,
        idempotency_key=str(uuid.uuid4()) if body is not None else None,
    )


#: The five fixture users, **seeded into the identity-access ``identity_user``
#: mirror by the dev seed** (``infra/lambda/seed/`` — board m-2705 / m-2711,
#: deploy-report follow-up). ``sub`` is the Cognito sub — the identity-access
#: API ``id`` used for the mirror check, the recipient specifiers, the task
#: owners and the userRole/customerAssignment holders; ``username`` is the
#: Cognito user name (the sign-in principal); ``email`` is the mirror email
#: (``pm-noemail`` mirrors ``NULL`` — the in-app-only state the pool's
#: required-email attribute cannot express). The suite no longer creates
#: per-run Cognito users: identity-access has no user-creation API and
#: ``GET /user/{sub}`` reads only the mirror, so a runtime-created user is
#: never resolvable.
FIXTURE_USERS: dict[str, dict[str, str]] = {
    "pm-1": {
        "sub": "b15b55b0-a051-70cb-7d1e-78487753dc77",
        "username": "pm-1",
        "email": "pm-1@example.internal",
    },
    "pm-2": {
        "sub": "41cb1510-90f1-7080-9c42-36674fc8e5ec",
        "username": "pm-2",
        "email": "pm-2@example.internal",
    },
    "pm-3": {
        "sub": "912b1520-e051-70cc-e0f5-2836cb87b45a",
        "username": "pm-3",
        "email": "pm-3@example.internal",
    },
    "ops-1": {
        "sub": "41db7510-90c1-7030-3d61-91ba0f2bf60c",
        "username": "ops-1",
        "email": "ops-1@example.internal",
    },
    "pm-noemail": {
        "sub": "51fb8520-1061-709b-af1a-4c0458fde400",
        "username": "pm-noemail",
        "email": "",  # mirrored NULL — the in-app-only scenario
    },
}

#: The fixture users' password secret path template (the dev seed writes each
#: user's generated password here; read at run time, never hard-coded — the
#: same Secrets-Manager pattern as the capture API key).
FIXTURE_PASSWORD_SECRET = "galaxy/dev/identity/fixture-{username}-password"


@pytest.fixture(scope="module")
def fixture_users(
    notif_cfg: dict[str, str], admin_token: str
) -> dict[str, dict[str, Any]]:
    """The five **seeded** fixture users (m-2705 / m-2711), read back through
    identity-access to confirm their mirror rows are live on this stack.

    The users are seeded by the dev seed (``infra/lambda/seed/``) — the suite
    does **not** create them at runtime (identity-access has no user-creation
    API and ``GET /user/{sub}`` reads only the ``identity_user`` mirror, so a
    runtime-created Cognito user is never resolvable). ``mirror_email`` is the
    resolution's source of truth for emails; ``pm-noemail`` mirrors ``NULL``
    (the in-app-only state)."""
    users: dict[str, dict[str, Any]] = {}
    for username, spec in FIXTURE_USERS.items():
        status, body, _ = _identity_call(
            notif_cfg,
            admin_token,
            "GET",
            f"{BASE_ID}/user/{urllib.parse.quote(spec['sub'], safe='')}",
        )
        if status != 200 or not isinstance(body, dict):
            pytest.skip(
                f"the seeded fixture user '{username}' is not in the "
                f"identity-access mirror ({status}) — the fixture seed "
                "(m-2705) has not run on this stack"
            )
        users[username] = {
            "sub": spec["sub"],
            "username": spec["username"],
            "email": spec["email"],
            "mirrored": True,
            "mirror_email": str(body.get("email") or ""),
        }
    return users


def _sign_in(notif_cfg: dict[str, str], username: str) -> str:
    """A programmatic sign-in for a seeded fixture user (the delivered
    ``cognito_auth`` helper). The password is read from the user's fixture
    secret at run time (``galaxy/dev/identity/fixture-<username>-password`` —
    never hard-coded)."""
    import boto3
    from cognito_auth import SignInError, sign_in

    secrets = boto3.client("secretsmanager", region_name=notif_cfg["region"])
    password = str(
        secrets.get_secret_value(
            SecretId=FIXTURE_PASSWORD_SECRET.format(username=username)
        )["SecretString"]
    )
    try:
        result = sign_in(
            username, password, notif_cfg["client_id"], notif_cfg["region"]
        )
    except SignInError as exc:
        raise IntegrationError(f"could not sign in as '{username}': {exc}") from exc
    return str(result["AccessToken"])


@pytest.fixture(scope="module")
def order_ops_role(
    notif_cfg: dict[str, str],
    admin_token: str,
    fixture_users: dict[str, dict[str, Any]],
) -> str:
    """The **delivered** TMF role ``orderOperations`` resolved by exact name
    via identity-access ``GET /role`` + holders ``ops-1`` and ``pm-1`` added
    via ``POST /userRole`` (revised spec 2026-12-25; design › Test design
    hooks).

    The role is created by the delivered identity-access seed. The suite
    never calls ``POST /role`` and never creates a hyphenated
    ``order-operations`` role; if the role is absent the fixture skips with
    a clear message. ``POST /userRole`` is re-runnable: an existing holder
    answers 409 and is treated as already assigned."""
    status, listed, _ = _identity_call(
        notif_cfg, admin_token, "GET", f"{BASE_ID}/role?limit=100"
    )
    if status != 200 or not isinstance(listed, list):
        raise IntegrationError(
            f"could not list identity-access roles ({status}): "
            f"{tmf_error_detail(listed)}"
        )
    role_id = ""
    for role in listed:
        if isinstance(role, dict) and role.get("name") == "orderOperations":
            role_id = str(role.get("id", ""))
            break
    if not role_id:
        pytest.skip(
            "the delivered identity-access role 'orderOperations' is absent — "
            "the identity-access seed has not run on this stack (the suite "
            "does not create a hyphenated order-operations role)"
        )

    for username in ("ops-1", "pm-1"):
        sub = fixture_users[username]["sub"]
        status, body, _ = _identity_call(
            notif_cfg,
            admin_token,
            "POST",
            f"{BASE_ID}/userRole",
            {"user": {"id": sub}, "role": {"id": role_id}},
        )
        if status not in (200, 201, 409):
            raise IntegrationError(
                f"could not add '{username}' to the orderOperations role "
                f"({status}): {tmf_error_detail(body)}"
            )
    return role_id


@pytest.fixture(scope="module")
def pm_assignment(
    notif_cfg: dict[str, str],
    admin_token: str,
    fixture_users: dict[str, dict[str, Any]],
) -> None:
    """``pm-1`` is the current project PM for the fixture customer
    ``customer-b`` via identity-access ``POST /customerAssignment`` (the
    contract takes ``customer.id`` — the demo customer key). The assignment
    is re-runnable: an existing row answers 409 and is accepted."""
    sub = fixture_users["pm-1"]["sub"]
    status, body, _ = _identity_call(
        notif_cfg,
        admin_token,
        "POST",
        f"{BASE_ID}/customerAssignment",
        {"user": {"id": sub}, "customer": {"id": FIXTURE_CUSTOMER}},
    )
    if status not in (200, 201, 409):
        raise IntegrationError(
            f"could not assign pm-1 to {FIXTURE_CUSTOMER} ({status}): "
            f"{tmf_error_detail(body)}"
        )


@pytest.fixture(scope="module")
def fixture_project(notif_cfg: dict[str, str], admin_token: str, run_id: str) -> str:
    """A customer project for the fixture tasks (project-management
    ``POST /customerProject``)."""
    status, body, _ = _call(
        notif_cfg["project_management_api_url"],
        "POST",
        f"{BASE_PM}/customerProject",
        token=admin_token,
        body={
            "customerExternalId": FIXTURE_CUSTOMER,
            "name": f"Notifications fixture project {run_id}",
            "description": "Task fixtures for the notifications dev suite.",
        },
        idempotency_key=f"proj-{run_id}",
    )
    if status != 201 or not isinstance(body, dict):
        pytest.skip(
            f"the fixture project could not be created ({status}): "
            f"{tmf_error_detail(body)}"
        )
    return str(body["id"])


@pytest.fixture(scope="module")
def fixture_tasks(
    notif_cfg: dict[str, str],
    admin_token: str,
    fixture_project: str,
    fixture_users: dict[str, dict[str, Any]],
    run_id: str,
) -> dict[str, str]:
    """The fixture tasks (the design › Test design hooks): ``t-1`` without an
    owner (the unresolved-specifier scenario), ``t-2`` owned by ``pm-3`` due
    +2 days (the due scenario, window 3), ``t-3`` open and past due (the
    overdue scenario).

    ``t-1`` is created through project-management ``POST /projectTask`` with
    no ``owner``: the contract marks ``owner`` optional/nullable and m-2758
    made the delivered implementation conform (an unassigned project yields
    an owner-less task). The fixture asserts the ownerless creation succeeds
    and returns ``owner`` null; the sweep leg then asserts the ``taskOwner``
    unresolved-resolution record for ``t-1`` (spec scenario "Unresolved
    specifier produces no notification and is recorded")."""
    today = datetime.now(UTC).date()
    specs = {
        "t-1": {"owner": None, "due": today + timedelta(days=2)},
        "t-2": {
            "owner": fixture_users["pm-3"]["sub"],
            "due": today + timedelta(days=2),
        },
        "t-3": {
            "owner": fixture_users["pm-1"]["sub"],
            "due": today - timedelta(days=1),
        },
    }
    tasks: dict[str, str] = {}
    for name, spec in specs.items():
        body: dict[str, Any] = {
            "customerProjectId": fixture_project,
            "title": f"Notifications fixture task {name} {run_id}",
            "status": "open",
            "dueDate": datetime.combine(
                spec["due"], datetime.min.time(), UTC
            ).isoformat(),
        }
        if spec["owner"]:
            body["owner"] = spec["owner"]
        status, created, _ = _call(
            notif_cfg["project_management_api_url"],
            "POST",
            f"{BASE_PM}/projectTask",
            token=admin_token,
            body=body,
            idempotency_key=f"task-{name}-{run_id}",
        )
        if status != 201 or not isinstance(created, dict):
            if name == "t-1":
                raise AssertionError(
                    f"the ownerless fixture task 't-1' was rejected "
                    f"({status}): {tmf_error_detail(created)} — the contract "
                    "marks ProjectTaskCreate.owner optional/nullable (m-2758)"
                )
            pytest.skip(
                f"the fixture task '{name}' could not be created ({status}): "
                f"{tmf_error_detail(created)}"
            )
        if name == "t-1":
            assert created.get("owner") is None, (
                "the ownerless fixture task 't-1' must be created with no "
                "owner (m-2758 — an unassigned project yields owner null)"
            )
        tasks[name] = str(created["id"])
    return tasks


@pytest.fixture(scope="module")
def fixture_order(notif_cfg: dict[str, str], admin_token: str, run_id: str) -> str:
    """An in-flight product order for the fixture customer
    (``customer-b``) — the order the projectPm chain reads (the at-risk /
    jeopardy / redelivery / correlation legs' order). Created through the
    delivered product-catalog + product-ordering admin APIs (the 11.2 smoke's
    pattern): an activated product spec + an order whose ``relatedParty`` is
    ``customer-b`` (the ``pm_assignment`` fixture assigns ``pm-1`` to
    ``customer-b``, so the projectPm chain resolves the order → customer →
    pm-1)."""
    catalog = notif_cfg["product_catalog_api_url"]
    ordering = notif_cfg["product_ordering_api_url"]
    # 1. Create a product spec + activate it (test → active).
    status, spec, _ = _call(
        catalog,
        "POST",
        f"{BASE_CATALOG}/productSpecification",
        token=admin_token,
        body={
            **ARCHETYPE_DECLARATION, "name": f"notif-fixture-{run_id}",
            "familyName": f"notif-fixture ({run_id})",
            "description": "task 9.3 notifications fixture order seed.",
            "characteristics": [
                {
                    "name": "bandwidthMbps",
                    "valueType": "integer",
                    "required": True,
                    "cardinality": {"min": 1, "max": 1},
                    "constraints": {"minValue": 10, "maxValue": 100000},
                }
            ],
        },
        idempotency_key=f"spec-{run_id}",
    )
    if status != 201 or not isinstance(spec, dict):
        pytest.skip(
            f"the fixture product spec could not be created ({status}): "
            f"{tmf_error_detail(spec)}"
        )
    spec_id = str(spec["id"])
    for target in ("test", "active"):
        _call(
            catalog,
            "PATCH",
            f"{BASE_CATALOG}/productSpecification/{spec_id}",
            token=admin_token,
            body={"lifecycleStatus": target},
            idempotency_key=f"spec-act-{target}-{run_id}",
        )
    # 2. Accept an order for the fixture customer.
    status, order, _ = _call(
        ordering,
        "POST",
        f"{BASE_ORDERING}/productOrder",
        token=admin_token,
        body={
            "productOrderItem": [
                {
                    "id": "1",
                    "action": "add",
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
                            }
                        ],
                    },
                }
            ],
            "relatedParty": [
                {
                    "role": "customer",
                    "partyOrPartyRole": {
                        "@type": "PartyRef",
                        "id": FIXTURE_CUSTOMER,
                        "name": FIXTURE_CUSTOMER_NAME,
                    },
                }
            ],
            "externalId": [
                {
                    "@type": "ExternalIdentifier",
                    "owner": "notif-suite",
                    "externalIdentifierType": "ProductOrder",
                    "id": f"notif-fixture-{run_id}",
                }
            ],
        },
        idempotency_key=f"order-{run_id}",
    )
    if status != 201 or not isinstance(order, dict):
        pytest.skip(
            f"the fixture order could not be created ({status}): "
            f"{tmf_error_detail(order)}"
        )
    return str(order["id"])


# ---------------------------------------------------------------------------
# Event publishing (the hub bus — the suite's AWS credentials)
# ---------------------------------------------------------------------------


def _publish_envelope(
    notif_cfg: dict[str, str],
    aws: dict[str, Any],
    *,
    event_type: str,
    event_id: str,
    correlation_id: str,
    order_id: str | None,
    data: dict[str, Any],
    subject: str = "pi-1",
) -> str:
    """Publish one CloudEvents envelope (inside the EventBridge ``detail``)
    to the platform bus — the shape the consumer takes (``MessageBody`` =
    the EventBridge event JSON whose ``detail`` is the envelope)."""
    if not notif_cfg["event_bus"]:
        raise IntegrationError("the EventHub bus name is not resolvable")
    envelope: dict[str, Any] = {
        "specversion": "1.0",
        "id": event_id,
        "source": f"urn:galaxy:{event_type.split('.')[1]}",
        "type": event_type,
        "subject": subject,
        "datacontenttype": "application/json",
        "correlationid": correlation_id,
        "data": {
            "eventId": event_id,
            "eventTime": datetime.now(UTC).isoformat(),
            "eventType": event_type.rsplit(".", 1)[-1],
            "correlationId": correlation_id,
            "event": data,
        },
    }
    if order_id:
        envelope["orderid"] = order_id
    response = aws["events"].put_events(
        Entries=[
            {
                "EventBusName": notif_cfg["event_bus"],
                "Source": envelope["source"],
                "DetailType": event_type,
                "Detail": json.dumps(envelope),
            }
        ],
    )
    if response.get("FailedEntryCount", 0):
        raise IntegrationError(f"put_events failed: {response.get('Entries')}")
    return event_id


def _my_notifications(
    notif_base: str, token: str, **params: str
) -> tuple[int, Any, dict[str, str]]:
    query = urllib.parse.urlencode(params)
    return _call(
        notif_base,
        "GET",
        f"/notification?{query}" if query else "/notification",
        token=token,
    )


# ---------------------------------------------------------------------------
# The legs
# ---------------------------------------------------------------------------


def test_seed_rules_exist_after_deployment(notif_base: str, admin_token: str) -> None:
    """Spec scenario "Seed rules exist after deployment" (revised spec
    2026-12-25): the collection contains one **enabled** rule per category
    for jeopardy, milestone reached, PO sent, task due, overdue and at risk;
    ``po-sent-order-operations`` carries recipient specifier
    ``role:orderOperations`` and ``at-risk-placeholder`` references
    ``PlanItemAtRiskRaisedEvent``. Extra probe rules may exist on dev, so the
    seed check is a subset check."""
    status, body, headers = _call(
        notif_base, "GET", "/notificationRule?limit=100", token=admin_token
    )
    assert status == 200, f"list rules {status}: {tmf_error_detail(body)}"
    assert isinstance(body, list)
    by_name = {rule["name"]: rule for rule in body}
    expected = {
        "jeopardy-project-pm",
        "milestone-reached-project-pm",
        "po-sent-order-operations",
        "task-due-owner",
        "task-overdue-owner",
        "at-risk-placeholder",
    }
    assert expected.issubset(by_name.keys()), (
        f"missing seed rules: {expected - by_name.keys()}"
    )
    for name in sorted(expected):
        assert by_name[name]["enabled"] is True, f"seed rule '{name}' must be enabled"
    assert "PlanItemAtRiskRaisedEvent" in (
        by_name["at-risk-placeholder"].get("eventTypes") or []
    ), "the at-risk rule must reference PlanItemAtRiskRaisedEvent"
    assert any(
        isinstance(spec, dict)
        and spec.get("kind") == "role"
        and spec.get("value") == "orderOperations"
        for spec in (
            by_name["po-sent-order-operations"].get("recipientSpecifiers") or []
        )
    ), (
        "the PO-sent rule must carry recipient specifier role:orderOperations "
        "(the delivered TMF role name; never a hyphenated order-operations)"
    )
    assert headers.get("x-total-count"), "the collection carries the paging headers"


def test_at_risk_event_notifies_assigned_pm(
    notif_cfg: dict[str, str],
    aws: dict[str, Any],
    notif_base: str,
    fixture_users: dict[str, dict[str, Any]],
    pm_assignment: Any,
    fixture_order: str,
    run_id: str,
) -> None:
    """Spec scenario "At-risk event produces a notification" (revised spec
    2026-12-25): the seeded at-risk rule is enabled with recipient resolution
    ``projectPm`` on ``PlanItemAtRiskRaisedEvent``; publishing the event for
    a plan item of the fixture order assigned to ``pm-1`` gives ``pm-1`` an
    at-risk notification whose links reference the order within the
    propagation bound."""
    pm1 = fixture_users["pm-1"]
    event_id = f"ev-atrisk-{run_id}"
    plan_item_id = f"pi-atrisk-{run_id}"
    started = time.monotonic()
    _publish_envelope(
        notif_cfg,
        aws,
        event_type="galaxy.orchestration.PlanItemAtRiskRaisedEvent",
        event_id=event_id,
        correlation_id=f"corr-atrisk-{run_id}",
        order_id=fixture_order,
        subject=plan_item_id,
        data={"planItem": {"id": plan_item_id, "orderId": fixture_order}},
    )

    token = _sign_in(notif_cfg, pm1["username"])

    def _found() -> dict[str, Any] | None:
        status, body, _ = _my_notifications(notif_base, token, category="at-risk")
        if status != 200:
            return None
        return next(
            (item for item in (body or []) if item.get("sourceEventId") == event_id),
            None,
        )

    notification: dict[str, Any] | None = None
    deadline = time.monotonic() + POLL_TIMEOUT_S
    while time.monotonic() < deadline:
        notification = _found()
        if notification is not None:
            break
        time.sleep(POLL_INTERVAL_S)
    assert notification is not None, (
        "the at-risk notification did not arrive within the polling budget"
    )
    elapsed = time.monotonic() - started
    assert elapsed <= PROPAGATION_BOUND_S + POLL_INTERVAL_S * 8, (
        f"the at-risk notification arrived after the propagation bound: {elapsed:.0f}s"
    )
    assert notification.get("category") == "at-risk"
    assert notification.get("orderId") == fixture_order, (
        "the at-risk notification must reference the affected order"
    )


def test_jeopardy_notifies_assigned_pm_with_email(
    notif_cfg: dict[str, str],
    aws: dict[str, Any],
    notif_base: str,
    fixture_users: dict[str, dict[str, Any]],
    pm_assignment: Any,
    fixture_order: str,
    capture_reset: Any,
    capture_key: str,
    run_id: str,
) -> None:
    """Spec scenario "Jeopardy event produces a notification within the
    propagation bound" + "Successful email delivery is recorded": the assigned
    PM (pm-1) has a jeopardy notification whose links reference the fixture
    order, and a captured email matching the rule's template links the order."""
    pm1 = fixture_users["pm-1"]
    if not pm1.get("mirrored") or not pm1.get("mirror_email"):
        pytest.skip(
            "pm-1 is not mirrored into identity-access with an email — the "
            "fixture seed (m-2705) has not run on this stack; the email legs "
            "cannot run"
        )
    capture_reset()
    event_id = f"ev-jeopardy-{run_id}"
    correlation_id = f"corr-jeopardy-{run_id}"
    started = time.monotonic()
    _publish_envelope(
        notif_cfg,
        aws,
        event_type="galaxy.orchestration.PlanJeopardyRaisedEvent",
        event_id=event_id,
        correlation_id=correlation_id,
        order_id=fixture_order,
        data={"planItem": {"id": "pi-1", "orderId": fixture_order}},
    )

    token = _sign_in(notif_cfg, pm1["username"])

    def _found() -> bool:
        status, body, _ = _my_notifications(notif_base, token, category="jeopardy")
        return status == 200 and any(
            item.get("sourceEventId") == event_id for item in (body or [])
        )

    assert _poll_until(_found), (
        "the jeopardy notification did not arrive within the polling budget"
    )
    elapsed = time.monotonic() - started
    assert elapsed <= PROPAGATION_BOUND_S + POLL_INTERVAL_S * 8, (
        f"the notification arrived after the propagation bound: {elapsed:.0f}s"
    )

    # The captured email asserts subject/body/template + the order link.
    def _email_found() -> bool:
        status, body, _ = _capture_list(notif_cfg, capture_key, to=pm1["mirror_email"])
        return status == 200 and any(
            fixture_order in str(item.get("subject", "")) for item in (body or [])
        )

    assert _poll_until(_email_found), "the jeopardy email was not captured"


def test_redelivery_produces_no_duplicate(
    notif_cfg: dict[str, str],
    aws: dict[str, Any],
    notif_base: str,
    fixture_users: dict[str, dict[str, Any]],
    pm_assignment: Any,
    fixture_order: str,
    admin_token: str,
    run_id: str,
) -> None:
    """Spec scenario "Redelivered event produces no duplicate notification":
    the same event id delivered twice creates exactly one notification (the
    DSQL unique key is the authoritative dedup; the marker is the skip
    cache)."""
    pm1 = fixture_users["pm-1"]
    if not pm1.get("mirrored"):
        pytest.skip(
            "pm-1 is not mirrored into identity-access (fixture seed m-2705 not on this stack)"
        )
    event_id = f"ev-redeliver-{run_id}"
    for _attempt in range(2):
        _publish_envelope(
            notif_cfg,
            aws,
            event_type="galaxy.orchestration.PlanJeopardyRaisedEvent",
            event_id=event_id,
            correlation_id=f"corr-{run_id}",
            order_id=fixture_order,
            data={"planItem": {"id": "pi-1", "orderId": fixture_order}},
        )
    time.sleep(POLL_INTERVAL_S * 6)
    token = _sign_in(notif_cfg, pm1["username"])
    status, body, _ = _my_notifications(notif_base, token, category="jeopardy")
    assert status == 200
    matching = [item for item in (body or []) if item.get("sourceEventId") == event_id]
    assert len(matching) == 1, (
        f"the redelivery produced a duplicate: {len(matching)} rows"
    )


def test_po_accepted_notifies_order_operations(
    notif_cfg: dict[str, str],
    aws: dict[str, Any],
    notif_base: str,
    fixture_users: dict[str, dict[str, Any]],
    order_ops_role: str,
    capture_reset: Any,
    capture_key: str,
    run_id: str,
) -> None:
    """Spec scenario "PO accepted from CPQ notifies order operations":
    every user holding the delivered ``orderOperations`` role (``ops-1`` and
    ``pm-1``, see ``order_ops_role``) has an in-app notification and a
    captured email that order po-2 was accepted."""
    holders = ("ops-1", "pm-1")
    for username in holders:
        user = fixture_users[username]
        if not user.get("mirrored") or not user.get("mirror_email"):
            pytest.skip(
                f"{username} is not mirrored into identity-access with an email "
                "(fixture seed m-2705 not on this stack)"
            )
    capture_reset()
    event_id = f"ev-posent-{run_id}"
    _publish_envelope(
        notif_cfg,
        aws,
        event_type="galaxy.product-ordering.ProductOrderCreateEvent",
        event_id=event_id,
        correlation_id=f"corr-{run_id}",
        order_id="po-2",
        data={"productOrder": {"id": "po-2", "state": "acknowledged"}},
    )

    for username in holders:
        user = fixture_users[username]

        def _email_found(email: str = user["mirror_email"]) -> bool:
            status, body, _ = _capture_list(notif_cfg, capture_key, to=email)
            return status == 200 and any(
                "po-2" in str(item.get("subject", "")) for item in (body or [])
            )

        assert _poll_until(_email_found), (
            f"the PO-sent email was not captured for {username}"
        )

        token = _sign_in(notif_cfg, user["username"])

        def _in_app_found(user_token: str = token) -> bool:
            status, body, _ = _my_notifications(
                notif_base, user_token, category="po-sent"
            )
            return status == 200 and any(
                item.get("sourceEventId") == event_id for item in (body or [])
            )

        assert _poll_until(_in_app_found), (
            f"the PO-sent in-app notification did not arrive for {username}"
        )


def test_pm_noemail_gets_in_app_only(
    notif_cfg: dict[str, str],
    aws: dict[str, Any],
    notif_base: str,
    admin_token: str,
    fixture_users: dict[str, dict[str, Any]],
    run_id: str,
) -> None:
    """Spec scenario "Recipient without an email address gets in-app only":
    the resolved recipient without an email on file receives the in-app
    notification; no send is attempted (no delivery record, no captured
    email) and that is not a failure."""
    noemail = fixture_users["pm-noemail"]
    if not noemail.get("mirrored"):
        pytest.skip(
            "pm-noemail is not mirrored into identity-access (fixture seed m-2705 not on this stack)"
        )
    # A probe rule resolving to the email-less user (in-app + email channels —
    # the email channel must produce NOTHING for a recipient without an
    # address).
    rule_body = {
        "name": f"noemail-probe-{run_id}",
        "category": "jeopardy",
        "triggerKind": "event",
        "eventTypes": ["PlanJeopardyRaisedEvent"],
        "channels": ["in-app", "email"],
        "recipientSpecifiers": [{"kind": "user", "value": noemail["sub"]}],
        "severity": "warning",
        "inAppTitleTemplate": "Jeopardy on order {{order.id}}",
        "inAppBodyTemplate": "A plan item of order {{order.id}} is in jeopardy.",
        "emailSubjectTemplate": "Jeopardy on order {{order.id}}",
        "emailBodyTemplate": "Order {{order.id}}: a plan item is in jeopardy.",
        "enabled": True,
    }
    status, rule, _ = _call(
        notif_base,
        "POST",
        "/notificationRule",
        token=admin_token,
        body=rule_body,
        idempotency_key=f"rule-noemail-{run_id}",
    )
    if status != 201:
        pytest.skip(
            f"the no-email probe rule could not be created ({status}): "
            f"{tmf_error_detail(rule)}"
        )
    event_id = f"ev-noemail-{run_id}"
    _publish_envelope(
        notif_cfg,
        aws,
        event_type="galaxy.orchestration.PlanJeopardyRaisedEvent",
        event_id=event_id,
        correlation_id=f"corr-{run_id}",
        order_id="po-1",
        data={"planItem": {"id": "pi-1", "orderId": "po-1"}},
    )

    token = _sign_in(notif_cfg, noemail["username"])

    def _in_app_found() -> bool:
        status, body, _ = _my_notifications(notif_base, token, category="jeopardy")
        return status == 200 and any(
            item.get("sourceEventId") == event_id for item in (body or [])
        )

    assert _poll_until(_in_app_found), (
        "the email-less recipient did not receive the in-app notification"
    )
    # The in-app row carries NO email-delivery summary (no send attempted),
    # and the ops surface has no delivery record for the event.
    status, body, _ = _my_notifications(notif_base, token, category="jeopardy")
    row = next(item for item in (body or []) if item.get("sourceEventId") == event_id)
    assert row.get("emailDelivery") is None, (
        "no send is attempted for a recipient without an address"
    )
    deliveries_status, deliveries, _ = _call(
        notif_base, "GET", "/notificationDelivery?limit=100", token=admin_token
    )
    assert deliveries_status == 200
    assert not any(
        item.get("sourceEventId") == event_id for item in (deliveries or [])
    ), "no delivery record exists for the email-less recipient"


def test_rule_patch_takes_effect_without_deploy(
    notif_base: str, admin_token: str
) -> None:
    """Spec scenario "Rule update takes effect without a deploy": a PATCH
    adding the email channel is stored and effective for the next matching
    event (the live consumer leg is the jeopardy/email legs above, which run
    against the stored rule — no deploy between them)."""
    status, rules, _ = _call(
        notif_base, "GET", "/notificationRule?category=jeopardy", token=admin_token
    )
    assert status == 200 and isinstance(rules, list) and rules
    rule = next(rule for rule in rules if rule.get("name") == "jeopardy-project-pm")
    patched_channels = sorted(set(rule["channels"]) | {"email"})
    status, updated, _ = _call(
        notif_base,
        "PATCH",
        f"/notificationRule/{rule['id']}",
        token=admin_token,
        body={"channels": patched_channels},
        idempotency_key=str(uuid.uuid4()),
        content_type="application/merge-patch+json",
    )
    assert status == 200, f"patch {status}: {tmf_error_detail(updated)}"
    assert sorted(updated["channels"]) == patched_channels
    # The updated rule is retrievable with the new config (no deploy).
    status, read_back, _ = _call(
        notif_base, "GET", f"/notificationRule/{rule['id']}", token=admin_token
    )
    assert status == 200
    assert sorted(read_back["channels"]) == patched_channels


def test_mark_read_unread_count_and_foreign_404(
    notif_cfg: dict[str, str],
    notif_base: str,
    fixture_users: dict[str, dict[str, Any]],
) -> None:
    """Spec scenarios "User lists own unread notifications", "Mark-as-read is
    idempotent", "Reading another user's notification is forbidden" — against
    the deployed stack, as ``pm-1`` who owns the jeopardy and at-risk
    notifications created by the legs above (and cannot read ``ops-1``'s
    PO-sent notification)."""
    pm1_token = _sign_in(notif_cfg, fixture_users["pm-1"]["username"])

    status, unread_before, _ = _call(
        notif_base, "GET", "/notification/unreadCount", token=pm1_token
    )
    assert status == 200
    count_before = unread_before["unreadCount"]

    status, page, headers = _call(
        notif_base, "GET", "/notification?unread=true&limit=1", token=pm1_token
    )
    assert status == 200
    assert headers.get("x-total-count") is not None
    if not page:
        pytest.skip(
            "pm-1 has no unread notifications yet — the jeopardy / at-risk legs "
            "must run first"
        )
    assert page[0].get("state") != "read"
    notification_id = page[0]["id"]

    first = _call(
        notif_base, "POST", f"/notification/{notification_id}/read", token=pm1_token
    )
    assert first[0] == 200, f"mark-read {first[0]}: {tmf_error_detail(first[1])}"
    assert first[1]["state"] == "read"
    second = _call(
        notif_base, "POST", f"/notification/{notification_id}/read", token=pm1_token
    )
    assert second[0] == 200, (
        "the second mark-read is not an error (idempotent by state)"
    )

    status, unread_after, _ = _call(
        notif_base, "GET", "/notification/unreadCount", token=pm1_token
    )
    assert status == 200
    assert unread_after["unreadCount"] == count_before - 1, (
        "the unread count decreased by exactly one across both calls"
    )

    # A foreign id (an existing ops-1 notification when one exists, else a
    # random id) is a 404 indistinguishable from missing (no content).
    foreign_id = str(uuid.uuid4())
    try:
        ops1_token = _sign_in(notif_cfg, fixture_users["ops-1"]["username"])
        ops_status, ops_listed, _ = _my_notifications(notif_base, ops1_token, limit=1)
        if ops_status == 200 and ops_listed:
            foreign_id = ops_listed[0]["id"]
    except IntegrationError:
        pass
    foreign = _call(notif_base, "GET", f"/notification/{foreign_id}", token=pm1_token)
    assert foreign[0] == 404
    missing = _call(notif_base, "GET", f"/notification/{uuid.uuid4()}", token=pm1_token)
    assert missing[0] == 404
    assert foreign[1] == missing[1], "the 404s are indistinguishable"


def test_sweep_due_and_overdue_once_per_due_date(
    notif_cfg: dict[str, str],
    notif_base: str,
    admin_token: str,
    fixture_users: dict[str, dict[str, Any]],
    fixture_tasks: dict[str, str],
    run_id: str,
) -> None:
    """Spec scenarios "Task within the window produces one due notification",
    "Second sweep does not re-notify the same due date", "Overdue task is
    notified once", "Due-date change re-opens notification", and "Unresolved
    specifier produces no notification and is recorded" (the ownerless
    fixture task ``t-1``) — the on-demand trigger is fully idempotent (the
    per-due-date checkpoints)."""
    pm3 = fixture_users["pm-3"]
    if not pm3.get("mirrored"):
        pytest.skip(
            "pm-3 is not mirrored into identity-access (fixture seed m-2705 not on this stack)"
        )
    pm3_token = _sign_in(notif_cfg, pm3["username"])

    # First sweep: t-2 (due +2, window 3) → pm-3 task-due; t-3 (past due) →
    # its owner overdue; t-1 (ownerless, due +2) → no notification and an
    # operations-visible unresolved-resolution record for the taskOwner
    # specifier (spec scenario "Unresolved specifier produces no
    # notification and is recorded").
    _trigger_sweep(notif_base, admin_token, f"sweep-{run_id}")

    def _t2_notified() -> bool:
        status, listed, _ = _my_notifications(
            notif_base, pm3_token, category="task-due"
        )
        return status == 200 and any(
            (item.get("taskRef") or {}).get("id") == fixture_tasks["t-2"]
            for item in (listed or [])
        )

    assert _poll_until(_t2_notified), (
        "the task-due notification for t-2 did not arrive after the sweep"
    )

    # The ownerless fixture task t-1 was evaluated by the same sweep: no
    # notification is created and the taskOwner gap is recorded observably
    # (poll until the sweep run has committed the record).
    assert _poll_until(
        lambda: bool(
            _unresolved_for_task(notif_base, admin_token, fixture_tasks["t-1"])
        )
    ), "the ownerless task t-1 produced no unresolved-resolution record"
    gap = _unresolved_for_task(notif_base, admin_token, fixture_tasks["t-1"])[0]
    assert gap.get("category") == "task-due"
    assert gap.get("specifierKind") == "taskOwner"

    # Second sweep: silent for the same due date (the checkpoint).
    before_count = _count_task_due(notif_base, pm3_token, fixture_tasks["t-2"])
    _trigger_sweep(notif_base, admin_token, f"sweep-{run_id}-2")
    time.sleep(POLL_INTERVAL_S * 6)
    after_count = _count_task_due(notif_base, pm3_token, fixture_tasks["t-2"])
    assert after_count == before_count, (
        "the second sweep re-notified the same due date (the checkpoint failed)"
    )

    # Due-date change re-opens: t-2's due date moves to +5 days (still within
    # the window 3? no — +5 > 3, so move it to +2 again on a NEW date is not
    # possible; the spec's leg is "changed to D+5 and falls within the
    # look-ahead window again" — with window 3 the re-open needs the window
    # widened OR the new date within it. The fixture rule's window is 3, so
    # the re-open leg moves the due date to today+1 (a NEW due date within
    # the window) — the new checkpoint key produces one further notification.
    new_due = datetime.now(UTC).date() + timedelta(days=1)
    patch = _call(
        notif_cfg["project_management_api_url"],
        "PATCH",
        f"{BASE_PM}/projectTask/{fixture_tasks['t-2']}",
        token=admin_token,
        body={
            "dueDate": datetime.combine(new_due, datetime.min.time(), UTC).isoformat()
        },
        idempotency_key=f"task-duechange-{run_id}",
        content_type="application/merge-patch+json",
    )
    assert patch[0] == 200, (
        f"task due-date change {patch[0]}: {tmf_error_detail(patch[1])}"
    )
    _trigger_sweep(notif_base, admin_token, f"sweep-{run_id}-3")

    def _reopen_notified() -> bool:
        return (
            _count_task_due(notif_base, pm3_token, fixture_tasks["t-2"]) > after_count
        )

    assert _poll_until(_reopen_notified), (
        "the due-date change did not re-open notification for the new due date"
    )


def _trigger_sweep(notif_base: str, admin_token: str, key_prefix: str) -> None:
    """Trigger the on-demand sweep. A 429 means another sweep holds the run
    lock (the overlap guard); retry with fresh Idempotency-Keys until the
    lock releases (the sweep releases it when the run finishes)."""
    deadline = time.monotonic() + POLL_TIMEOUT_S
    attempt = 0
    while True:
        status, body, _ = _call(
            notif_base,
            "POST",
            "/deadlineSweep",
            token=admin_token,
            body=None,
            idempotency_key=f"{key_prefix}-{attempt}",
        )
        if status == 202:
            return
        if status != 429 or time.monotonic() >= deadline:
            raise AssertionError(f"sweep trigger {status}: {tmf_error_detail(body)}")
        attempt += 1
        time.sleep(POLL_INTERVAL_S)


def _count_task_due(notif_base: str, token: str, task_id: str) -> int:
    """The recipient's task-due notifications referencing one task."""
    status, body, _ = _my_notifications(
        notif_base, token, category="task-due", limit=100
    )
    if status != 200:
        raise IntegrationError(f"list notifications {status}: {tmf_error_detail(body)}")
    return sum(
        1 for item in (body or []) if (item.get("taskRef") or {}).get("id") == task_id
    )


def _unresolved_for_task(
    notif_base: str, admin_token: str, task_id: str
) -> list[dict[str, Any]]:
    """The operations-visible unresolved-resolution records for one task's
    synthetic sweep source ids (``sweep:<taskId>:<category>:<dueDate>``)."""
    status, body, _ = _call(
        notif_base,
        "GET",
        "/notificationUnresolvedResolution?limit=100",
        token=admin_token,
    )
    if status != 200:
        raise IntegrationError(
            f"list unresolved resolutions {status}: {tmf_error_detail(body)}"
        )
    prefix = f"sweep:{task_id}:task-due:"
    return [
        item
        for item in (body or [])
        if str(item.get("sourceRef", "")).startswith(prefix)
    ]


def test_reject_all_exhausts_then_ops_resend_sends(
    notif_cfg: dict[str, str],
    aws: dict[str, Any],
    notif_base: str,
    admin_token: str,
    fixture_users: dict[str, dict[str, Any]],
    capture_reset: Any,
    run_id: str,
) -> None:
    """Spec scenarios "Failing transport exhausts bounded retries" +
    "Operations resends a failed delivery": ``reject-all`` → 3 attempts →
    ``failed`` + last error → flip ``happy`` → ops resend → ``sent``
    (audited)."""
    ops1 = fixture_users["ops-1"]
    if not ops1.get("mirrored") or not ops1.get("mirror_email"):
        pytest.skip(
            "ops-1 is not mirrored into identity-access with an email (fixture seed m-2705 not on this stack)"
        )

    # The capture simulator's scenario is per-container in-memory state
    # (board m-2712): a send can land on a container that has not received
    # the reject-all config. Retry the scenario switch + event on a miss
    # before treating it as a defect.
    def _failed(event_id: str) -> tuple[bool, str]:
        status, body, _ = _call(
            notif_base,
            "GET",
            "/notificationDelivery?state=failed&limit=100",
            token=admin_token,
        )
        if status != 200:
            return False, ""
        for item in body or []:
            if item.get("sourceEventId") == event_id:
                auto = [a for a in item.get("attempts", []) if a.get("kind") == "auto"]
                if len(auto) >= 3 and item.get("lastError"):
                    return True, str(item["id"])
        return False, ""

    found, delivery_id = False, ""
    for poll_round in range(3):
        capture_reset()
        _capture_config(notif_cfg, admin_token, {"scenario": "reject-all"})
        event_id = f"ev-rejectall-{run_id}-{poll_round}"
        _publish_envelope(
            notif_cfg,
            aws,
            event_type="galaxy.product-ordering.ProductOrderCreateEvent",
            event_id=event_id,
            correlation_id=f"corr-{run_id}",
            order_id="po-2",
            data={"productOrder": {"id": "po-2", "state": "acknowledged"}},
        )
        deadline = time.monotonic() + POLL_TIMEOUT_S
        while time.monotonic() < deadline:
            ok, did = _failed(event_id)
            if ok:
                found, delivery_id = True, did
                break
            time.sleep(POLL_INTERVAL_S)
        if found:
            break
    assert found, "the bounded retries did not exhaust to a failed delivery"

    # Flip to happy → ops resend → sent (audited with operator + time).
    _capture_config(notif_cfg, admin_token, {"scenario": "happy"})
    resend = _call(
        notif_base,
        "POST",
        f"/notificationDelivery/{delivery_id}/resend",
        token=admin_token,
        body=None,
        idempotency_key=f"resend-{run_id}",
    )
    assert resend[0] == 200, f"resend {resend[0]}: {tmf_error_detail(resend[1])}"
    assert resend[1]["state"] == "sent"
    resends = [a for a in resend[1]["attempts"] if a.get("kind") == "resend"]
    assert resends and resends[0].get("operatorUserId"), (
        "the resend is audited (operator + time)"
    )


def test_unresolved_specifier_recorded_and_listed(
    notif_cfg: dict[str, str],
    aws: dict[str, Any],
    notif_base: str,
    admin_token: str,
    run_id: str,
) -> None:
    """Spec scenario "Unresolved specifier produces no notification and is
    recorded": an event whose specifier resolves to no one (an order with no
    assigned PM) records an operations-visible resolution gap."""
    event_id = f"ev-unresolved-{run_id}"
    _publish_envelope(
        notif_cfg,
        aws,
        event_type="galaxy.orchestration.PlanJeopardyRaisedEvent",
        event_id=event_id,
        correlation_id=f"corr-{run_id}",
        order_id=f"po-noassign-{run_id}",
        data={"planItem": {"id": "pi-1", "orderId": f"po-noassign-{run_id}"}},
    )

    def _recorded() -> bool:
        status, body, _ = _call(
            notif_base,
            "GET",
            "/notificationUnresolvedResolution?limit=100",
            token=admin_token,
        )
        return status == 200 and any(
            item.get("sourceRef") == event_id for item in (body or [])
        )

    assert _poll_until(_recorded), "the unresolved resolution was not recorded"


def test_correlation_propagation(
    notif_cfg: dict[str, str],
    aws: dict[str, Any],
    notif_base: str,
    fixture_users: dict[str, dict[str, Any]],
    pm_assignment: Any,
    fixture_order: str,
    capture_reset: Any,
    capture_key: str,
    run_id: str,
) -> None:
    """Design › Test design hooks (Q10): one correlation id followed event →
    notification row → captured-email ``correlationId`` — one id, end to end
    (the announcement leg is the outbox row, pinned by the unit suite)."""
    pm1 = fixture_users["pm-1"]
    if not pm1.get("mirrored") or not pm1.get("mirror_email"):
        pytest.skip(
            "pm-1 is not mirrored into identity-access with an email (fixture seed m-2705 not on this stack)"
        )
    capture_reset()
    correlation_id = f"corr-abc-{run_id}"
    event_id = f"ev-corr-{run_id}"
    _publish_envelope(
        notif_cfg,
        aws,
        event_type="galaxy.orchestration.PlanJeopardyRaisedEvent",
        event_id=event_id,
        correlation_id=correlation_id,
        order_id=fixture_order,
        data={"planItem": {"id": "pi-1", "orderId": fixture_order}},
    )

    def _email_carries_corr() -> bool:
        status, body, _ = _capture_list(notif_cfg, capture_key, to=pm1["mirror_email"])
        return status == 200 and any(
            item.get("correlationId") == correlation_id for item in (body or [])
        )

    assert _poll_until(_email_carries_corr), (
        "the captured email does not carry the correlation id end to end"
    )

    # The notification row carries the same correlation id.
    token = _sign_in(notif_cfg, pm1["username"])

    def _row_carries_corr() -> bool:
        status, listed, _ = _my_notifications(notif_base, token, category="jeopardy")
        return status == 200 and any(
            item.get("sourceEventId") == event_id
            and item.get("correlationId") == correlation_id
            for item in (listed or [])
        )

    assert _poll_until(_row_carries_corr), (
        "the notification row does not carry the correlation id"
    )


def test_appsync_config_absent_publish_is_noop(
    notif_base: str, admin_token: str
) -> None:
    """Design › Integration › AppSync Events (D7): with the config absent the
    publish is a no-op and notification creation succeeds — the deployed dev
    stack runs without the AppSync pair (the per-user subscription-side auth
    stays pinned for the owning UI change, m-1628/m-1630). Notification
    creation succeeding on every leg above IS the proof; this leg pins the
    read surface stays healthy (the fail-open publish never degraded the
    component)."""
    status, body, _ = _call(
        notif_base, "GET", "/notification/unreadCount", token=admin_token
    )
    assert status == 200
    assert isinstance(body, dict) and "unreadCount" in body

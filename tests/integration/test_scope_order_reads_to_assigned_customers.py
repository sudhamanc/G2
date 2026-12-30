"""Cloud-gated dev integration suite: customer-scoped order reads (task 8.4).

Runs against the deployed dev environment **after** the Stage 11 release
(``scripts/release.mjs apply --target=dev`` + ``scripts/smoke_scope_order_reads.py``).
Marked ``@pytest.mark.cloud`` and skipped by default — set
``GALAXY_RUN_CLOUD_TESTS=1`` and have dev deployed::

    GALAXY_RUN_CLOUD_TESTS=1 uv run pytest tests/integration/test_scope_order_reads_to_assigned_customers.py -q

Dev operational rules (design › Test criteria; tasks.md §10): dev Lambda
concurrency is limited to 10 — run one live suite at a time and never during a
release; never run ``tests/integration/test_project_management_dev.py`` against
dev. This suite never deploys or destroys anything.

Coverage: real Verified Permissions (``readProductOrderData`` /
``readServiceOrderData`` and the five permits, assignment-time scope),
real DSQL (``product_order_customer`` projection), PM/admin/orderOperations/
internalReadOnly/machine/catalogManager/pm-ops/pgm-1/pm-empty totals, 403/404
and refusal shapes, transactional revision inheritance, product-order
``PATCH relatedParty`` moving its service orders, service-order-only PATCH not
moving scope, ``productOrderId`` filter refusal, item relationships,
cancellations and decomposition status, unassignment and role change (fresh
token), unchanged ``auditRecord`` authorization, the Portal project-linked
order read, and ``GALAXY_POLICY_FORCE_FAIL`` absent from both ordering Lambdas.

**Live-derived expectations (dev seed drift).** The dev cluster has accumulated
orders from release and smoke activity since the historical 2026-12-29 seed
snapshot (see ``factory/deploy-report.md`` finding D1), so this suite asserts
no fixed seed totals. It pages the unrestricted admin product and service
collections (``limit`` up to 1000) and derives every expectation at runtime:
product orders grouped by their ``relatedParty`` role ``customer`` ids; a
service order scoped by its originating product order's **current** customer
references (via the service order's ``relatedEntity`` product order id);
customer-scoped totals = orders whose customer refs intersect the caller's
assigned customers; program-manager union = orders whose refs intersect the
supervised PMs' customer assignments (read from the identity-access API);
unrestricted totals = all orders; projection own rows = customer-bearing
product orders; inherited rows = revisions without own customer refs whose
supplemented order carries refs (asserted against the ``product_order_customer``
table). The Portal check discovers a ``customer-a`` project and its
milestone-linked order ids from the project-management API, classifies each
linked order from admin product reads, and asserts the spec-correct 200/403/404
behaviour. Dev currently has no ``customer-a`` umbrella/child-classified seed
orders; that fixture scenario stays covered by the unit, contract and security
suites.

Cleanup removes every throwaway order, service order, cancellation,
relationship, projection row and temporary identity fixture via the admin
DSQL connection and the identity-access API; the suite is re-runnable and
restores the seeded assignments/roles it temporarily changes.
"""

from __future__ import annotations

import base64
import contextlib
import json
import os
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import Any

import pytest
from lambda_functions import list_functions

pytestmark = pytest.mark.cloud

os.environ.setdefault("AWS_PROFILE", "aws-toolkit")
os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-2")

ROOT = Path(__file__).resolve().parents[2]
OUTPUTS_FILE = ROOT / "infra" / "cdk-outputs.dev.json"

PO_STACK = "Galaxy-dev-ProductOrdering"
SO_STACK = "Galaxy-dev-ServiceOrdering"
PC_STACK = "Galaxy-dev-ProductCatalog"
SC_STACK = "Galaxy-dev-ServiceCatalog"
IDENTITY_STACK = "Galaxy-dev-Identity"
IDENTITY_ACCESS_STACK = "Galaxy-dev-IdentityAccess"
PROJECT_MANAGEMENT_STACK = "Galaxy-dev-ProjectManagement"
FOUNDATION_STACK = "Galaxy-dev-Foundation"
IDENTITIES_STACK = "Galaxy-dev-ComponentIdentities"

PO_API_BASE = "/tmf-api/productOrderingManagement/v5"
SO_API_BASE = "/tmf-api/serviceOrderingManagement/v5"
PC_API_BASE = "/tmf-api/productCatalogManagement/v5"
SC_API_BASE = "/tmf-api/serviceCatalogManagement/v5"
ID_API_BASE = "/tmf-api/identityAccessManagement/v1"
PM_API_BASE = "/tmf-api/projectManagement/v5"

ALLOWED_HOST_SUFFIX = "execute-api.us-east-2.amazonaws.com"
REQUEST_TIMEOUT_S = 30

SO_M2M_SECRET = "galaxy/dev/service-ordering/m2m-client-secret"
PO_M2M_SECRET = "galaxy/dev/product-ordering/m2m-client-secret"


class IntegrationError(AssertionError):
    """A real-AWS integration check failed."""


# ---------------------------------------------------------------------------
# Configuration and HTTP helpers
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def run_id() -> str:
    """A per-run uuid prefix so temp users/keys never collide across runs."""
    return uuid.uuid4().hex[:8]


@pytest.fixture(scope="module")
def scope_config(identity_config: dict[str, str]) -> dict[str, str]:
    """Deployed endpoints/ids for the ordering, catalog and identity stacks.

    Resolves the Foundation DSQL endpoint into the ``GALAXY_DSQL_*`` env vars
    the admin DSQL connection (cleanup + projection count) reads.
    """
    if not OUTPUTS_FILE.exists():
        pytest.skip(f"{OUTPUTS_FILE} not found — deploy the dev stacks first")
    data = json.loads(OUTPUTS_FILE.read_text())
    po = data.get(PO_STACK) or {}
    so = data.get(SO_STACK) or {}
    pc = data.get(PC_STACK) or {}
    sc = data.get(SC_STACK) or {}
    project_management = data.get(PROJECT_MANAGEMENT_STACK) or {}
    identity = data.get(IDENTITY_STACK) or {}
    access = data.get(IDENTITY_ACCESS_STACK) or {}
    foundation = data.get(FOUNDATION_STACK) or {}
    identities = data.get(IDENTITIES_STACK) or {}
    for label, block in (
        (PO_STACK, po),
        (SO_STACK, so),
        (PC_STACK, pc),
        (SC_STACK, sc),
        (PROJECT_MANAGEMENT_STACK, project_management),
    ):
        if not block.get("ApiEndpoint"):
            pytest.skip(f"{label} ApiEndpoint missing in {OUTPUTS_FILE}")
    if not access.get("IdentityAccessApiUrl"):
        pytest.skip(f"{IDENTITY_ACCESS_STACK} IdentityAccessApiUrl missing")
    if not identity.get("UserPoolId") or not identity.get("UserPoolClientId"):
        pytest.skip(f"{IDENTITY_STACK} UserPoolId/UserPoolClientId missing")
    dsql_host = foundation.get("DsqlClusterEndpoint")
    if not dsql_host:
        pytest.skip(f"{FOUNDATION_STACK} DsqlClusterEndpoint missing")
    publishers = json.loads(str(identities.get("PublisherClientIds") or "{}"))
    so_client_id = publishers.get("service-ordering")
    if not so_client_id:
        pytest.skip("PublisherClientIds lacks the service-ordering M2M client")

    urls = {
        "po_url": str(po["ApiEndpoint"]).rstrip("/"),
        "so_url": str(so["ApiEndpoint"]).rstrip("/"),
        "pc_url": str(pc["ApiEndpoint"]).rstrip("/"),
        "sc_url": str(sc["ApiEndpoint"]).rstrip("/"),
        "pm_url": str(project_management["ApiEndpoint"]).rstrip("/"),
        "identity_api_url": str(access["IdentityAccessApiUrl"]).rstrip("/"),
    }
    for url in urls.values():
        parsed = urllib.parse.urlparse(url)
        host = parsed.hostname or ""
        if parsed.scheme != "https" or not (
            host == ALLOWED_HOST_SUFFIX or host.endswith("." + ALLOWED_HOST_SUFFIX)
        ):
            raise IntegrationError(
                f"TM-03 URL guard: refusing non-us-east-2 API URL '{url}'"
            )
    os.environ["GALAXY_DSQL_HOST"] = str(dsql_host)
    os.environ["GALAXY_DSQL_REGION"] = identity_config["region"]
    os.environ["GALAXY_DSQL_USER"] = "admin"
    domain = str(identity["UserPoolDomain"])
    region = identity_config["region"]
    if ".amazoncognito.com" not in domain:
        domain = f"{domain}.auth.{region}.amazoncognito.com"
    return {
        **urls,
        "domain": domain,
        "region": region,
        "client_id": str(identity["UserPoolClientId"]),
        "user_pool_id": str(identity["UserPoolId"]),
        "so_m2m_client_id": str(so_client_id),
    }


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


def po_call(cfg: dict[str, str], method: str, path: str, **kw: Any):
    return _call(cfg["po_url"] + PO_API_BASE, method, path, **kw)


def so_call(cfg: dict[str, str], method: str, path: str, **kw: Any):
    return _call(cfg["so_url"] + SO_API_BASE, method, path, **kw)


def pc_call(cfg: dict[str, str], method: str, path: str, **kw: Any):
    return _call(cfg["pc_url"] + PC_API_BASE, method, path, **kw)


def sc_call(cfg: dict[str, str], method: str, path: str, **kw: Any):
    return _call(cfg["sc_url"] + SC_API_BASE, method, path, **kw)


def id_call(cfg: dict[str, str], method: str, path: str, **kw: Any):
    return _call(cfg["identity_api_url"] + ID_API_BASE, method, path, **kw)


def pm_call(cfg: dict[str, str], method: str, path: str, **kw: Any):
    return _call(cfg["pm_url"] + PM_API_BASE, method, path, **kw)


def tmf_error_detail(body: Any) -> str:
    if isinstance(body, dict):
        return " ".join(
            str(part)
            for part in (body.get("code"), body.get("message"), body.get("reason"))
            if part
        )
    return str(body)[:300]


def _assert_tmf_error(status: int, body: Any, expected: int, label: str) -> None:
    assert status == expected, (
        f"{label} returned HTTP {status} — expected {expected}: "
        f"{tmf_error_detail(body)}"
    )
    assert isinstance(body, dict) and body.get("code") and body.get("reason"), (
        f"{label} error body is not TMF-shaped (non-empty code/reason): {body!r}"
    )


def _assert_tmf_error_keys(body: Any, label: str) -> None:
    keys = {"code", "reason", "message", "status", "referenceError", "@type"}
    assert isinstance(body, dict), f"{label}: expected a TMF Error object"
    assert set(body) <= keys, f"{label}: non-TMF Error keys in refusal body: {body!r}"


def _assert_no_count_headers(headers: dict[str, str], label: str) -> None:
    assert _header(headers, "X-Total-Count") is None, (
        f"{label}: a refused read carried X-Total-Count"
    )
    assert _header(headers, "X-Result-Count") is None, (
        f"{label}: a refused read carried X-Result-Count"
    )


def _total(headers: dict[str, str], label: str) -> int:
    value = _header(headers, "X-Total-Count")
    assert value is not None, f"{label}: no X-Total-Count header: {headers!r}"
    return int(value)


def _result_count(headers: dict[str, str], label: str) -> int:
    value = _header(headers, "X-Result-Count")
    assert value is not None, f"{label}: no X-Result-Count header: {headers!r}"
    return int(value)


# ---------------------------------------------------------------------------
# Tokens, identity fixtures and DSQL helpers
# ---------------------------------------------------------------------------


def _secret(secrets_manager: Any, secret_name: str) -> str:
    return str(secrets_manager.get_secret_value(SecretId=secret_name)["SecretString"])


def _sign_in_token(
    cfg: dict[str, str], secrets_manager: Any, username: str, password: str
) -> str:
    from cognito_auth import SignInError, sign_in

    try:
        result = sign_in(username, password, cfg["client_id"], cfg["region"])
    except SignInError as exc:
        pytest.skip(f"could not sign in as {username}: {exc}")
    return str(result["AccessToken"])


def _username_for_sub(cfg: dict[str, str], token: str) -> str:
    import boto3

    _, payload, _ = token.split(".", 2)
    claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    sub = str(claims["sub"])
    client = boto3.client("cognito-idp", region_name=cfg["region"])
    response = client.list_users(
        UserPoolId=cfg["user_pool_id"],
        Filter=f'sub = "{sub}"',
        Limit=1,
    )
    users = response.get("Users") or []
    assert users, f"no Cognito user for sub {sub}"
    return str(users[0]["Username"])


def _sub_of(token: str) -> str:
    _, payload, _ = token.split(".", 2)
    return str(
        json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))["sub"]
    )


def _m2m_token(
    cfg: dict[str, str], secrets_manager: Any, secret_name: str, client_id: str
) -> str:
    secret = _secret(secrets_manager, secret_name)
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


def _create_temp_user(
    cfg: dict[str, str], *, username: str, groups: list[str], password: str
) -> None:
    """Create a throwaway Cognito user directly in the role groups.

    Role membership is the Cognito group claim (the Cedar roles attribute);
    the identity-access customer assignment API does not require the user
    mirror for assignment creation.
    """
    import boto3

    client = boto3.client("cognito-idp", region_name=cfg["region"])
    client.admin_create_user(
        UserPoolId=cfg["user_pool_id"],
        Username=username,
        UserAttributes=[{"Name": "email", "Value": f"{username}@example.internal"}],
        MessageAction="SUPPRESS",
    )
    client.admin_set_user_password(
        UserPoolId=cfg["user_pool_id"],
        Username=username,
        Password=password,
        Permanent=True,
    )
    for group in groups:
        client.admin_add_user_to_group(
            UserPoolId=cfg["user_pool_id"], Username=username, GroupName=group
        )


def _delete_temp_user(cfg: dict[str, str], username: str) -> None:
    import boto3

    client = boto3.client("cognito-idp", region_name=cfg["region"])
    with contextlib.suppress(Exception):
        client.admin_delete_user(UserPoolId=cfg["user_pool_id"], Username=username)


def _role_id_by_name(cfg: dict[str, str], admin_token: str, name: str) -> str:
    status, roles, _ = id_call(cfg, "GET", "/role?limit=100", token=admin_token)
    assert status == 200, f"list roles failed (HTTP {status}): {roles!r}"
    role = next((r for r in roles if r.get("name") == name), None)
    assert role is not None, f"no '{name}' role found"
    return str(role["id"])


def _create_customer_assignment(
    cfg: dict[str, str], admin_token: str, user_sub: str, customer: str
) -> str:
    status, body, _ = id_call(
        cfg,
        "POST",
        "/customerAssignment",
        token=admin_token,
        idempotency_key=str(uuid.uuid4()),
        body={"user": {"id": user_sub}, "customer": {"id": customer}},
    )
    assert status == 201, f"customerAssignment create failed (HTTP {status}): {body!r}"
    return str(body["id"])


def _delete_customer_assignment(
    cfg: dict[str, str], admin_token: str, assignment_id: str
) -> None:
    id_call(
        cfg,
        "DELETE",
        f"/customerAssignment/{assignment_id}",
        token=admin_token,
        idempotency_key=str(uuid.uuid4()),
    )


def _create_user_role(
    cfg: dict[str, str], admin_token: str, user_sub: str, role_name: str
) -> str:
    role_id = _role_id_by_name(cfg, admin_token, role_name)
    status, body, _ = id_call(
        cfg,
        "POST",
        "/userRole",
        token=admin_token,
        idempotency_key=str(uuid.uuid4()),
        body={"user": {"id": user_sub}, "role": {"id": role_id}},
    )
    assert status == 201, f"userRole create failed (HTTP {status}): {body!r}"
    return str(body["id"])


def _delete_user_role(cfg: dict[str, str], admin_token: str, user_role_id: str) -> None:
    id_call(
        cfg,
        "DELETE",
        f"/userRole/{user_role_id}",
        token=admin_token,
        idempotency_key=str(uuid.uuid4()),
    )


def _create_program_assignment(
    cfg: dict[str, str], admin_token: str, pgm_sub: str, pm_sub: str
) -> str:
    status, body, _ = id_call(
        cfg,
        "POST",
        "/programAssignment",
        token=admin_token,
        idempotency_key=str(uuid.uuid4()),
        body={
            "programManager": {"id": pgm_sub},
            "projectManager": {"id": pm_sub},
        },
    )
    assert status == 201, f"programAssignment create failed (HTTP {status}): {body!r}"
    return str(body["id"])


def _delete_program_assignment(
    cfg: dict[str, str], admin_token: str, assignment_id: str
) -> None:
    id_call(
        cfg,
        "DELETE",
        f"/programAssignment/{assignment_id}",
        token=admin_token,
        idempotency_key=str(uuid.uuid4()),
    )


def _dsql(work: Any) -> Any:
    from galaxy_common.db import transaction

    return transaction(work)


def _delete_throwaway_orders(
    product_order_ids: list[str],
    service_order_ids: list[str],
    cancellation_ids: list[str],
) -> None:
    """Admin DSQL cleanup: remove throwaway orders and all child rows."""
    if not product_order_ids and not service_order_ids and not cancellation_ids:
        return

    def work(conn: Any) -> None:
        for cancellation_id in cancellation_ids:
            conn.execute(
                "DELETE FROM product_order_cancellation WHERE id = %s",
                (cancellation_id,),
            )
        for so_id in service_order_ids:
            conn.execute(
                "DELETE FROM service_order_item WHERE service_order_id = %s", (so_id,)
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
                "DELETE FROM service_ordering_outbox WHERE aggregate_id = %s",
                (po_id,),
            )
            conn.execute(
                "DELETE FROM product_order_item_relationship WHERE order_id = %s",
                (po_id,),
            )
            conn.execute("DELETE FROM product_order_item WHERE order_id = %s", (po_id,))
            conn.execute(
                "DELETE FROM product_order_revision "
                "WHERE original_order_id = %s OR revision_order_id = %s",
                (po_id, po_id),
            )
            conn.execute(
                "DELETE FROM product_order_customer WHERE product_order_id = %s",
                (po_id,),
            )
            conn.execute("DELETE FROM audit_record WHERE order_id = %s", (po_id,))
            conn.execute(
                "DELETE FROM product_order_cancellation WHERE order_id = %s", (po_id,)
            )
            conn.execute(
                "DELETE FROM product_ordering_outbox WHERE aggregate_id = %s", (po_id,)
            )
        for so_id in service_order_ids:
            conn.execute(
                "DELETE FROM service_ordering_outbox WHERE aggregate_id = %s", (so_id,)
            )
            conn.execute("DELETE FROM service_order WHERE id = %s", (so_id,))
        for po_id in product_order_ids:
            conn.execute("DELETE FROM product_order WHERE id = %s", (po_id,))

    _dsql(work)


# ---------------------------------------------------------------------------
# Catalog seeding for throwaway orders (product spec + rule + specs + pattern)
# ---------------------------------------------------------------------------

ARCHETYPE_DECLARATION = {
    "archetype": "pure-service",
    "modifiers": [
        {"modifier": "billingModel", "value": "flatRecurring"},
        {"modifier": "quantitySeat", "minimum": 1, "maximum": 50},
        {"modifier": "highAvailability", "value": "no"},
    ],
}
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
    status, spec, _ = pc_call(
        cfg,
        "POST",
        "/productSpecification",
        token=admin_token,
        idempotency_key=str(uuid.uuid4()),
        body={
            **ARCHETYPE_DECLARATION,
            "name": name,
            "description": "scope order reads dev integration seed.",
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
    status, spec, _ = sc_call(
        cfg,
        "POST",
        "/serviceSpecification",
        token=admin_token,
        idempotency_key=str(uuid.uuid4()),
        body={
            "name": name,
            "description": "scope order reads dev integration seed.",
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
    """The proven IT pattern: design → fan-out join → per-site → notify."""
    return [
        {
            "id": "design",
            "kind": "callSystem",
            "system": "oso",
            "operation": "createDesign",
            "completionMode": "callback",
            "dependsOn": [],
            "retryPolicy": {
                "maxAttempts": 3,
                "initialInterval": "PT5S",
                "backoffCoefficient": 2,
                "maxInterval": "PT1M",
            },
            "timeout": "P2D",
            "jeopardyAfter": "P1D",
            "ponr": False,
        },
        {
            "id": "secure-sites",
            "kind": "fanOut",
            "repeats": ["secure-site"],
            "dependsOn": ["design"],
            "retryPolicy": {
                "maxAttempts": 1,
                "initialInterval": "PT5S",
                "backoffCoefficient": 2,
                "maxInterval": "PT1M",
            },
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
            "retryPolicy": {
                "maxAttempts": 3,
                "initialInterval": "PT10S",
                "backoffCoefficient": 2,
                "maxInterval": "PT2M",
            },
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
            "retryPolicy": {
                "maxAttempts": 1,
                "initialInterval": "PT5S",
                "backoffCoefficient": 2,
                "maxInterval": "PT1M",
            },
            "timeout": "P3D",
            "ponr": False,
        },
    ]


def _seed_pattern(
    cfg: dict[str, str], admin_token: str, spec_id: str, name: str
) -> str:
    status, parsed, _ = sc_call(
        cfg,
        "POST",
        "/fulfillmentPattern",
        token=admin_token,
        idempotency_key=str(uuid.uuid4()),
        body={
            "name": f"Scope read IT pattern {name}",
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
    if status != 200:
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
) -> str:
    body = {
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


@pytest.fixture(scope="module")
def catalog_chain(
    scope_config: dict[str, str], admin_token: str, run_id: str
) -> dict[str, str]:
    """An active product spec + active rule + fulfillable CFS/RFS specs.

    No CPQ simulator template re-point is needed: throwaway orders are created
    through the product-ordering API directly.
    """
    cfg = scope_config
    product_spec = _seed_product_spec(cfg, admin_token, f"Scope IT Product {run_id}")
    cfs_spec = _seed_service_spec(
        cfg, admin_token, f"Scope IT CFS {run_id}", "CFS", pattern=True
    )
    rfs_spec = _seed_service_spec(
        cfg, admin_token, f"Scope IT RFS {run_id}", "RFS", pattern=True
    )
    rule_id = _seed_rule(cfg, admin_token, product_spec, cfs_spec, rfs_spec)
    return {
        "product_spec": product_spec,
        "cfs_spec": cfs_spec,
        "rfs_spec": rfs_spec,
        "rule_id": rule_id,
    }


# ---------------------------------------------------------------------------
# Order creation / tear-down helpers
# ---------------------------------------------------------------------------


def _order_item(
    spec_id: str, *, item_id: str = "1", bandwidth: int = 1000
) -> dict[str, Any]:
    return {
        "id": item_id,
        "action": "add",
        "product": {
            "@type": "Product",
            "productSpecification": {
                "@type": "ProductSpecificationRef",
                "id": spec_id,
                "version": "1",
            },
            "productCharacteristic": [
                {"name": "bandwidthMbps", "valueType": "integer", "value": bandwidth},
                {"name": "ottSecurity", "valueType": "boolean", "value": True},
            ],
        },
    }


def _related_party(customer: str) -> list[dict[str, Any]]:
    return [{"role": "customer", "partyOrPartyRole": {"id": customer}}]


def _create_order(
    cfg: dict[str, str],
    admin_token: str,
    product_spec: str,
    run_id: str,
    *,
    customer: str | None = "customer-a",
    item_count: int = 1,
) -> str:
    body: dict[str, Any] = {
        "externalId": [
            {
                "@type": "ExternalIdentifier",
                "owner": "cpq-simulator",
                "externalIdentifierType": "ProductOrder",
                "id": f"scope-it-{run_id}-{uuid.uuid4().hex[:8]}",
            }
        ],
        "productOrderItem": [
            _order_item(product_spec, item_id=str(index + 1), bandwidth=1000)
            for index in range(item_count)
        ],
    }
    if customer is not None:
        body["relatedParty"] = _related_party(customer)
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
    return str(order["id"])


def _advance_to_in_progress(
    cfg: dict[str, str], admin_token: str, order_id: str
) -> None:
    status, body, _ = po_call(
        cfg,
        "POST",
        f"/productOrder/{order_id}/fulfillmentStatusReport",
        token=admin_token,
        idempotency_key=str(uuid.uuid4()),
        body={"signal": "firstActivity"},
    )
    assert status == 200, (
        f"firstActivity report returned HTTP {status}: {tmf_error_detail(body)}"
    )


def _decompose(
    cfg: dict[str, str], token: str, product_order_id: str
) -> tuple[int, Any, dict[str, str]]:
    return so_call(
        cfg,
        "POST",
        "/decomposition",
        token=token,
        idempotency_key=str(uuid.uuid4()),
        body={"productOrderId": product_order_id},
    )


def _single_service_order(
    cfg: dict[str, str], admin_token: str, product_order_id: str
) -> str:
    status, orders, _ = so_call(
        cfg,
        "GET",
        f"/serviceOrder?productOrderId={product_order_id}",
        token=admin_token,
    )
    assert status == 200 and isinstance(orders, list), (
        f"serviceOrder filter returned HTTP {status}"
    )
    assert len(orders) == 1, f"expected one service order for {product_order_id}"
    return str(orders[0]["id"])


def _customer_refs(order: dict[str, Any]) -> set[str]:
    """The customer party ids a product order references (exact extraction).

    Mirrors ``product_ordering.validation.customer_party_ids``: ``role ==
    "customer"`` entries; ``partyOrPartyRole.id`` when that member is an
    object (no fallback to the entry id on a missing/empty id), else the
    entry's ``id``; string and non-empty only.
    """
    refs: set[str] = set()
    for entry in order.get("relatedParty") or []:
        if not isinstance(entry, dict) or entry.get("role") != "customer":
            continue
        party = entry.get("partyOrPartyRole")
        if isinstance(party, dict):
            value = party.get("id")
            if isinstance(value, str) and value:
                refs.add(value)
        else:
            value = entry.get("id")
            if isinstance(value, str) and value:
                refs.add(value)
    return refs


def _list_all(
    cfg: dict[str, str],
    admin_token: str,
    call_fn: Any,
    path: str,
    *,
    page_size: int = 1000,
) -> tuple[list[dict[str, Any]], int]:
    """Page an unrestricted admin collection until every item is read."""
    items: list[dict[str, Any]] = []
    offset = 0
    total: int | None = None
    while True:
        separator = "&" if "?" in path else "?"
        status, page, headers = call_fn(
            cfg,
            "GET",
            f"{path}{separator}limit={page_size}&offset={offset}",
            token=admin_token,
        )
        assert status == 200 and isinstance(page, list), (
            f"admin list {path} returned HTTP {status}: {tmf_error_detail(page)}"
        )
        page_total = _total(headers, path)
        if total is None:
            total = page_total
        if not page:
            break
        items.extend(page)
        if len(items) >= total:
            break
        offset += len(page)
    assert total is not None
    assert len(items) == total, (
        f"admin list {path}: read {len(items)} items but X-Total-Count was {total}"
    )
    return items, total


def _list_pm_all(
    cfg: dict[str, str], admin_token: str, path: str, query: dict[str, str]
) -> tuple[list[dict[str, Any]], int]:
    """Page a project-management admin collection with extra query filters."""
    items: list[dict[str, Any]] = []
    offset = 0
    total: int | None = None
    while True:
        params = {**query, "limit": "100", "offset": str(offset)}
        status, page, headers = pm_call(
            cfg, "GET", f"{path}?{urllib.parse.urlencode(params)}", token=admin_token
        )
        assert status == 200 and isinstance(page, list), (
            f"project-management list {path} returned HTTP {status}: "
            f"{tmf_error_detail(page)}"
        )
        page_total = _total(headers, path)
        if total is None:
            total = page_total
        if not page:
            break
        items.extend(page)
        if len(items) >= total:
            break
        offset += len(page)
    assert total is not None
    return items, total


def _assigned_customers(
    cfg: dict[str, str], admin_token: str, user_sub: str
) -> set[str]:
    """The user's current customer assignments (identity-access API)."""
    status, rows, _ = id_call(
        cfg,
        "GET",
        f"/customerAssignment?user={urllib.parse.quote(user_sub)}&limit=100",
        token=admin_token,
    )
    assert status == 200 and isinstance(rows, list), (
        f"customerAssignment list for {user_sub} returned HTTP {status}"
    )
    return {
        str((row.get("customer") or {}).get("id"))
        for row in rows
        if isinstance(row, dict) and (row.get("customer") or {}).get("id")
    }


def _visible_product_count(seed: dict[str, Any], customers: set[str]) -> int:
    return sum(
        1
        for order in seed["product_orders"]
        if seed["product_refs"][str(order["id"])] & customers
    )


def _visible_service_count(seed: dict[str, Any], customers: set[str]) -> int:
    return sum(
        1
        for order in seed["service_orders"]
        if seed["service_refs"][str(order["id"])] & customers
    )


def _product_state_count(seed: dict[str, Any], customers: set[str], state: str) -> int:
    return sum(
        1
        for order in seed["product_orders"]
        if seed["product_refs"][str(order["id"])] & customers
        and str(order.get("state")) == state
    )


def _service_state_count(seed: dict[str, Any], customers: set[str], state: str) -> int:
    return sum(
        1
        for order in seed["service_orders"]
        if seed["service_refs"][str(order["id"])] & customers
        and str(order.get("state")) == state
    )


def _page_count(total: int, offset: int, limit: int) -> int:
    """The expected number of items on one page of ``total`` orders."""
    return max(0, min(limit, total - offset))


def _discover_seed(cfg: dict[str, str], admin_token: str) -> dict[str, Any]:
    """Derive the live dev order state from unrestricted admin reads.

    No fixed dev totals are asserted: the dev cluster accumulates orders from
    release/smoke activity, so every expectation (PM totals, service
    distribution, program-manager union, unrestricted totals and projection
    rows) is derived from these lists at runtime.
    """
    product_orders, product_total = _list_all(
        cfg, admin_token, po_call, "/productOrder"
    )
    service_orders, service_total = _list_all(
        cfg, admin_token, so_call, "/serviceOrder"
    )
    product_refs = {str(order["id"]): _customer_refs(order) for order in product_orders}
    service_refs: dict[str, set[str]] = {}
    service_origin: dict[str, str] = {}
    for order in service_orders:
        related = order.get("relatedEntity") or []
        product_order_id = (
            str(related[0].get("id"))
            if related and isinstance(related[0], dict) and related[0].get("id")
            else ""
        )
        service_origin[str(order["id"])] = product_order_id
        service_refs[str(order["id"])] = set(product_refs.get(product_order_id, set()))

    by_customer: dict[str, list[dict[str, Any]]] = {}
    no_customer: list[dict[str, Any]] = []
    product_counts: dict[str, int] = {}
    for order in product_orders:
        refs = product_refs[str(order["id"])]
        if not refs:
            no_customer.append(order)
        for ref in refs:
            by_customer.setdefault(ref, []).append(order)
            product_counts[ref] = product_counts.get(ref, 0) + 1
    service_counts: dict[str, int] = {}
    for order in service_orders:
        for ref in service_refs[str(order["id"])]:
            service_counts[ref] = service_counts.get(ref, 0) + 1

    def _first_product(customer: str) -> str:
        orders = by_customer.get(customer) or []
        return str(orders[0]["id"]) if orders else ""

    def _first_service(customers: set[str]) -> str:
        for order in service_orders:
            refs = service_refs[str(order["id"])]
            if customers and refs & customers:
                return str(order["id"])
            if not customers and not refs:
                return str(order["id"])
        return ""

    def _first_service_without(customers: set[str]) -> str:
        for order in service_orders:
            refs = service_refs[str(order["id"])]
            if refs and not (refs & customers):
                return str(order["id"])
        return ""

    customer_bearing_orders = sum(1 for refs in product_refs.values() if refs)
    # Projection own rows = sum of distinct customer references per order (on
    # dev each customer-bearing order carries one reference, so this equals
    # the number of customer-bearing orders); inherited rows = revisions with
    # no own customer reference whose supplemented order carries references.
    expected_own_rows = sum(len(refs) for refs in product_refs.values())
    expected_inherited_rows = 0
    inherited_revision_ids: list[str] = []
    for order in product_orders:
        order_id = str(order["id"])
        if product_refs[order_id]:
            continue
        for relationship in order.get("orderRelationship") or []:
            if not isinstance(relationship, dict):
                continue
            if relationship.get("relationshipType") != "supplements":
                continue
            ancestor_id = str(relationship.get("id"))
            ancestor_refs = product_refs.get(ancestor_id)
            if ancestor_refs:
                expected_inherited_rows += len(ancestor_refs)
                inherited_revision_ids.append(order_id)
                break

    po_a = _first_product("customer-a")
    po_b = _first_product("customer-b")
    po_n = str(no_customer[0]["id"]) if no_customer else ""
    po_any = str(product_orders[0]["id"]) if product_orders else ""
    out_of_scope_po = next(
        (
            str(order["id"])
            for order in product_orders
            if "customer-a" not in product_refs[str(order["id"])]
        ),
        "",
    )
    so_a = _first_service({"customer-a"})
    so_b = _first_service({"customer-b"})
    so_n = _first_service(set())
    so_out_of_scope_customer_a = _first_service_without({"customer-a"})
    return {
        "po_a": po_a,
        "po_b": po_b,
        "po_n": po_n,
        "po_any": po_any,
        "out_of_scope_po": out_of_scope_po,
        "so_a": so_a,
        "so_b": so_b,
        "so_n": so_n,
        "so_out_of_scope_customer_a": so_out_of_scope_customer_a,
        "product_orders": product_orders,
        "service_orders": service_orders,
        "product_total": product_total,
        "service_total": service_total,
        "product_refs": product_refs,
        "service_refs": service_refs,
        "service_origin": service_origin,
        "by_customer": by_customer,
        "product_counts": product_counts,
        "service_counts": service_counts,
        "no_customer_product_orders": no_customer,
        "no_customer_product_count": len(no_customer),
        "customer_bearing_orders": customer_bearing_orders,
        "expected_own_rows": expected_own_rows,
        "expected_inherited_rows": expected_inherited_rows,
        "inherited_revision_ids": inherited_revision_ids,
        "service_customer_bearing_count": sum(
            1 for refs in service_refs.values() if refs
        ),
    }


@pytest.fixture(scope="module")
def pm_tokens(
    scope_config: dict[str, str],
    secrets_manager: Any,
    admin_token: str,
    pm_token: str,
    run_id: str,
) -> dict[str, str]:
    """Tokens for the role matrix, provisioning + cleaning the throwaway users.

    Re-runnable: every temporary user, customer assignment, program assignment
    and role assignment created here is removed on teardown.
    """
    cfg = scope_config
    created_users: list[str] = []
    created_assignments: list[str] = []
    created_program_assignments: list[str] = []
    strong_password = f"Scope-It-{run_id}-Aa1!"
    tokens: dict[str, str] = {}

    def _temp(username: str, groups: list[str], customer: str | None = None) -> str:
        _create_temp_user(
            cfg, username=username, groups=groups, password=strong_password
        )
        created_users.append(username)
        token = _sign_in_token(cfg, secrets_manager, username, strong_password)
        tokens[username] = token
        if customer is not None:
            created_assignments.append(
                _create_customer_assignment(cfg, admin_token, _sub_of(token), customer)
            )
        return token

    def _insert_program_assignment(pgm_sub: str, pm_sub: str) -> str:
        """Insert a temporary supervision row on the shared DSQL cluster.

        The identity-access ``createProgramAssignment`` API validates both
        users against the identity directory mirror; throwaway Cognito users
        are not mirrored, so the fixture writes the decision-time
        ``identity_program_assignment`` row directly and removes it on
        teardown.
        """
        row_id = str(uuid.uuid4())
        _dsql(
            lambda conn: conn.execute(
                "INSERT INTO identity_program_assignment "
                "(id, program_manager_user_id, project_manager_user_id) "
                "VALUES (%s, %s, %s)",
                (row_id, pgm_sub, pm_sub),
            )
        )
        created_program_assignments.append(row_id)
        return row_id

    try:
        # Seeded/fixture users with clean state (mirror + password secret).
        ops_token = _sign_in_token(
            cfg,
            secrets_manager,
            "ops-1",
            _secret(secrets_manager, "galaxy/dev/identity/fixture-ops-1-password"),
        )
        pm_empty_token = _sign_in_token(
            cfg,
            secrets_manager,
            "pm-noemail",
            _secret(
                secrets_manager,
                "galaxy/dev/identity/fixture-pm-noemail-password",
            ),
        )
        # Isolated throwaway users: the dev fixture users pm-1/pm-2 carry
        # stale assignments from earlier smoke runs, so PM customer-a/PM
        # customer-b/PGM are provisioned fresh and removed on teardown.
        pm_a_token = _temp(
            f"scope-it-pma-{run_id}",
            ["customerProjectManager"],
            customer="customer-a",
        )
        pm_b_token = _temp(
            f"scope-it-pmb-{run_id}",
            ["customerProjectManager"],
            customer="customer-b",
        )
        pgm_token = _temp(f"scope-it-pgm-{run_id}", ["programManager"])
        _insert_program_assignment(_sub_of(pgm_token), _sub_of(pm_a_token))
        _insert_program_assignment(_sub_of(pgm_token), _sub_of(pm_b_token))

        internal_ro = _temp(f"scope-it-ro-{run_id}", ["internalReadOnly"])
        catalog_mgr = _temp(f"scope-it-cat-{run_id}", ["catalogManager"])
        integration_eng = _temp(f"scope-it-ie-{run_id}", ["integrationEngineer"])
        pm_ops = _temp(
            f"scope-it-pmops-{run_id}",
            ["customerProjectManager", "orderOperations"],
            customer="customer-a",
        )
        machine_token = _m2m_token(
            cfg,
            secrets_manager,
            SO_M2M_SECRET,
            cfg["so_m2m_client_id"],
        )
        tokens.update(
            {
                "admin": admin_token,
                "pm": pm_token,
                "pm_b": pm_b_token,
                "pm_empty": pm_empty_token,
                "pgm": pgm_token,
                "order_operations": ops_token,
                "internal_read_only": internal_ro,
                "catalog_manager": catalog_mgr,
                "integration_engineer": integration_eng,
                "pm_ops": pm_ops,
                "machine": machine_token,
                "pm_1": pm_a_token,
            }
        )
        yield tokens
    finally:
        if created_program_assignments:

            def _cleanup_program(conn: Any) -> None:
                for row_id in created_program_assignments:
                    conn.execute(
                        "DELETE FROM identity_program_assignment WHERE id = %s",
                        (row_id,),
                    )

            with contextlib.suppress(Exception):
                _dsql(_cleanup_program)
        for assignment_id in created_assignments:
            with contextlib.suppress(Exception):
                _delete_customer_assignment(cfg, admin_token, assignment_id)
        for username in created_users:
            _delete_temp_user(cfg, username)


# ---------------------------------------------------------------------------
# Baseline counts, paging, state (dev seed)
# ---------------------------------------------------------------------------


def test_scope_dev__pm_collection_counts_paging_and_state_filter(
    scope_config: dict[str, str], pm_tokens: dict[str, str], admin_token: str
) -> None:
    """PM galaxy-pm: product paging/totals/state and service paging/totals/
    state derived from the live admin state (no fixed seed counts)."""
    cfg = scope_config
    pm = pm_tokens["pm"]
    seed = _discover_seed(cfg, admin_token)
    customers = {"customer-a"}
    page_size = 50
    product_total = _visible_product_count(seed, customers)
    st, page, headers = po_call(
        cfg, "GET", f"/productOrder?offset=0&limit={page_size}", token=pm
    )
    assert st == 200, tmf_error_detail(page)
    expected_page = _page_count(product_total, 0, page_size)
    assert len(page) == expected_page
    assert _total(headers, "PM product list") == product_total
    assert _result_count(headers, "PM product list") == expected_page
    for order in page:
        assert customers & _customer_refs(order), (
            f"PM saw an order outside customer-a: {_customer_refs(order)}"
        )

    st, page2, headers2 = po_call(
        cfg,
        "GET",
        f"/productOrder?offset={page_size}&limit={page_size}",
        token=pm,
    )
    assert st == 200
    expected_page2 = _page_count(product_total, page_size, page_size)
    assert len(page2) == expected_page2
    assert _total(headers2, "PM product list page 2") == product_total
    assert _result_count(headers2, "PM product list page 2") == expected_page2
    assert not ({item["id"] for item in page} & {item["id"] for item in page2})

    expected_state = _product_state_count(seed, customers, "inProgress")
    st, state_page, state_headers = po_call(
        cfg, "GET", "/productOrder?state=inProgress&limit=1000", token=pm
    )
    assert st == 200
    assert len(state_page) == expected_state
    assert _total(state_headers, "PM product state filter") == expected_state
    assert all(order.get("state") == "inProgress" for order in state_page)
    assert all(customers & _customer_refs(order) for order in state_page)

    service_total = _visible_service_count(seed, customers)
    st, service_page, service_headers = so_call(
        cfg, "GET", f"/serviceOrder?offset=0&limit={page_size}", token=pm
    )
    assert st == 200, tmf_error_detail(service_page)
    expected_service_page = _page_count(service_total, 0, page_size)
    assert len(service_page) == expected_service_page
    assert _total(service_headers, "PM service list") == service_total
    assert _result_count(service_headers, "PM service list") == expected_service_page
    for order in service_page:
        assert seed["service_refs"][str(order["id"])] & customers

    offset2, limit2 = 20, 10
    st, service_page2, service_headers2 = so_call(
        cfg, "GET", f"/serviceOrder?offset={offset2}&limit={limit2}", token=pm
    )
    assert st == 200
    expected_service_page2 = _page_count(service_total, offset2, limit2)
    assert len(service_page2) == expected_service_page2
    assert _total(service_headers2, "PM service list page 2") == service_total
    assert (
        _result_count(service_headers2, "PM service list page 2")
        == expected_service_page2
    )
    assert all(
        seed["service_refs"][str(order["id"])] & customers for order in service_page2
    )

    expected_service_state = _service_state_count(seed, customers, "inProgress")
    st, service_state, service_state_headers = so_call(
        cfg, "GET", "/serviceOrder?state=inProgress&limit=1000", token=pm
    )
    assert st == 200
    assert len(service_state) == expected_service_state
    assert _total(service_state_headers, "PM service state filter") == (
        expected_service_state
    )
    assert all(order.get("state") == "inProgress" for order in service_state)
    assert all(
        seed["service_refs"][str(order["id"])] & customers for order in service_state
    )


def test_scope_dev__unrestricted_role_matrix_counts(
    scope_config: dict[str, str],
    pm_tokens: dict[str, str],
    admin_token: str,
    pm_token: str,
) -> None:
    """Unrestricted totals = all live orders; program-manager union = orders
    whose customer refs intersect the supervised PMs' assignments; pm-empty 0."""
    cfg = scope_config
    seed = _discover_seed(cfg, admin_token)
    product_total = seed["product_total"]
    service_total = seed["service_total"]
    supervised: set[str] = set()
    for token_key in ("pgm", "pm_1", "pm_b"):
        supervised |= _assigned_customers(
            cfg, admin_token, _sub_of(pm_tokens[token_key])
        )
    pgm_product = _visible_product_count(seed, supervised)
    pgm_service = _visible_service_count(seed, supervised)
    matrix = [
        ("admin", pm_tokens["admin"], product_total, service_total),
        (
            "orderOperations",
            pm_tokens["order_operations"],
            product_total,
            service_total,
        ),
        (
            "internalReadOnly",
            pm_tokens["internal_read_only"],
            product_total,
            service_total,
        ),
        ("machineClient", pm_tokens["machine"], product_total, service_total),
        ("catalogManager", pm_tokens["catalog_manager"], product_total, service_total),
        ("pm-ops", pm_tokens["pm_ops"], product_total, service_total),
        ("pgm", pm_tokens["pgm"], pgm_product, pgm_service),
        ("pm-empty", pm_tokens["pm_empty"], 0, 0),
    ]
    for label, token, expected_product, expected_service in matrix:
        st, _, po_headers = po_call(cfg, "GET", "/productOrder?limit=1", token=token)
        assert st == 200, f"{label} product list returned HTTP {st}"
        assert _total(po_headers, f"{label} product") == expected_product, label
        st, _, so_headers = so_call(cfg, "GET", "/serviceOrder?limit=1", token=token)
        assert st == 200, f"{label} service list returned HTTP {st}"
        assert _total(so_headers, f"{label} service") == expected_service, label
    # Product orders of no customer and service orders of no-customer product
    # orders are readable by the unrestricted roles and the machine client.
    unrestricted = (
        ("admin", pm_tokens["admin"]),
        ("orderOperations", pm_tokens["order_operations"]),
        ("internalReadOnly", pm_tokens["internal_read_only"]),
        ("machineClient", pm_tokens["machine"]),
        ("catalogManager", pm_tokens["catalog_manager"]),
        ("pm-ops", pm_tokens["pm_ops"]),
    )
    if seed["po_n"]:
        for label, token in unrestricted:
            st, _, _ = po_call(cfg, "GET", f"/productOrder/{seed['po_n']}", token=token)
            assert st == 200, f"{label} po-n returned HTTP {st}"
    if seed["so_n"]:
        for label, token in unrestricted:
            st, _, _ = so_call(cfg, "GET", f"/serviceOrder/{seed['so_n']}", token=token)
            assert st == 200, f"{label} so-n returned HTTP {st}"
    # pm-empty: 200 with zero items and zero totals.
    st, empty_page, headers = po_call(
        cfg, "GET", "/productOrder", token=pm_tokens["pm_empty"]
    )
    assert st == 200 and empty_page == []
    assert _total(headers, "pm-empty product") == 0
    assert _result_count(headers, "pm-empty product") == 0
    st, empty_service, service_headers = so_call(
        cfg, "GET", "/serviceOrder", token=pm_tokens["pm_empty"]
    )
    assert st == 200 and empty_service == []
    assert _total(service_headers, "pm-empty service") == 0
    assert _result_count(service_headers, "pm-empty service") == 0


def test_scope_dev__dev_seed_distribution_and_projection_backfill(
    scope_config: dict[str, str],
    admin_token: str,
    pm_token: str,
) -> None:
    """Live-derived seed distribution and projection consistency.

    Dev state drifts from the historical snapshot (release/smoke orders), so
    the checks compare the admin-derived distribution and projection
    expectations against the admin lists and the actual
    ``product_order_customer`` table rather than fixed counts.
    """
    cfg = scope_config
    seed = _discover_seed(cfg, admin_token)
    assert len(seed["product_orders"]) == seed["product_total"]
    assert len(seed["service_orders"]) == seed["service_total"]

    customer_bearing = seed["customer_bearing_orders"]
    no_customer = seed["no_customer_product_count"]
    assert customer_bearing + no_customer == seed["product_total"]
    assert sum(len(refs) for refs in seed["product_refs"].values()) == sum(
        seed["product_counts"].values()
    )
    for ref, count in seed["product_counts"].items():
        assert count == sum(
            1 for refs in seed["product_refs"].values() if ref in refs
        ), f"product count mismatch for {ref}"

    service_customer_bearing = seed["service_customer_bearing_count"]
    service_no_customer = seed["service_total"] - service_customer_bearing
    assert service_no_customer >= 0
    assert service_customer_bearing + service_no_customer == seed["service_total"]
    for ref, count in seed["service_counts"].items():
        assert count == sum(
            1 for refs in seed["service_refs"].values() if ref in refs
        ), f"service count mismatch for {ref}"

    def work(conn: Any) -> tuple[int, int, int, int]:
        own = conn.execute(
            "SELECT COUNT(*) FROM product_order_customer WHERE inherited = false"
        )
        own_distinct = conn.execute(
            "SELECT COUNT(DISTINCT product_order_id) FROM product_order_customer "
            "WHERE inherited = false"
        )
        inherited = conn.execute(
            "SELECT COUNT(*) FROM product_order_customer WHERE inherited = true"
        )
        total_rows = conn.execute("SELECT COUNT(*) FROM product_order_customer")
        return (
            int(own.fetchone()[0]),
            int(own_distinct.fetchone()[0]),
            int(inherited.fetchone()[0]),
            int(total_rows.fetchone()[0]),
        )

    own_rows, own_distinct, inherited_rows, total_rows = _dsql(work)
    assert own_rows == seed["expected_own_rows"], (
        f"own-customer projection rows {own_rows} != live-derived "
        f"{seed['expected_own_rows']} (customer-bearing orders {customer_bearing})"
    )
    assert own_rows == customer_bearing, (
        f"own-customer projection rows {own_rows} != customer-bearing "
        f"product orders {customer_bearing}"
    )
    assert own_distinct == customer_bearing
    assert inherited_rows == seed["expected_inherited_rows"], (
        f"inherited projection rows {inherited_rows} != live-derived "
        f"{seed['expected_inherited_rows']} from revisions without own refs "
        f"({len(seed['inherited_revision_ids'])} revisions)"
    )
    assert total_rows == own_rows + inherited_rows
    # The seeded PM total equals the live admin-derived customer-a count.
    expected_pm = _visible_product_count(seed, {"customer-a"})
    st, _, headers = po_call(cfg, "GET", "/productOrder?limit=1", token=pm_token)
    assert st == 200 and _total(headers, "seeded PM") == expected_pm


# ---------------------------------------------------------------------------
# Direct reads: allow / 403 / 404 and refusal shape
# ---------------------------------------------------------------------------


def test_scope_dev__single_reads_allow_403_404_and_error_shape(
    scope_config: dict[str, str],
    pm_tokens: dict[str, str],
    admin_token: str,
) -> None:
    """PM: assigned single reads 200; other-customer / no-customer 403 TMF
    Error (no data, no count headers); unknown 404; pm-b reads customer-b 200.
    Fixtures are discovered from the live admin state."""
    cfg = scope_config
    seed = _discover_seed(cfg, admin_token)
    if not seed["po_a"]:
        pytest.skip("no customer-a product order in dev")
    pm = pm_tokens["pm"]
    pm_b = pm_tokens["pm_b"]
    st, body, _ = po_call(cfg, "GET", f"/productOrder/{seed['po_a']}", token=pm)
    assert st == 200 and body.get("id") == seed["po_a"]
    out_of_scope_products = list(
        dict.fromkeys(
            order_id for order_id in (seed["po_b"], seed["out_of_scope_po"]) if order_id
        )
    )
    for index, order_id in enumerate(out_of_scope_products):
        label = f"po-out-of-scope-{index}"
        st, body, headers = po_call(
            cfg,
            "GET",
            f"/productOrder/{order_id}",
            token=pm,
            correlation_id=f"dev-refuse-{label}",
        )
        _assert_tmf_error(st, body, 403, label)
        _assert_tmf_error_keys(body, label)
        _assert_no_count_headers(headers, label)
        assert order_id not in str(body)
        assert "relatedParty" not in str(body)
    if seed["po_n"]:
        st, body, headers = po_call(
            cfg,
            "GET",
            f"/productOrder/{seed['po_n']}",
            token=pm,
            correlation_id="dev-refuse-po-n",
        )
        _assert_tmf_error(st, body, 403, "po-n")
        _assert_tmf_error_keys(body, "po-n")
        _assert_no_count_headers(headers, "po-n")
        assert seed["po_n"] not in str(body)
        assert "relatedParty" not in str(body)
    service_out = list(
        dict.fromkeys(
            order_id
            for order_id in (
                seed["so_out_of_scope_customer_a"],
                seed["so_n"],
            )
            if order_id
        )
    )
    for index, order_id in enumerate(service_out):
        label = f"so-out-of-scope-{index}"
        st, body, headers = so_call(cfg, "GET", f"/serviceOrder/{order_id}", token=pm)
        _assert_tmf_error(st, body, 403, label)
        _assert_tmf_error_keys(body, label)
        _assert_no_count_headers(headers, label)
    unknown = str(uuid.uuid4())
    st, body, _ = po_call(cfg, "GET", f"/productOrder/{unknown}", token=pm)
    _assert_tmf_error(st, body, 404, "unknown product order")
    st, body, _ = so_call(cfg, "GET", f"/serviceOrder/{unknown}", token=pm)
    _assert_tmf_error(st, body, 404, "unknown service order")
    # pm-b reads a customer-b product order and any customer-b service order.
    if seed["po_b"]:
        st, _, _ = po_call(cfg, "GET", f"/productOrder/{seed['po_b']}", token=pm_b)
        assert st == 200
    if seed["so_b"]:
        st, _, _ = so_call(cfg, "GET", f"/serviceOrder/{seed['so_b']}", token=pm_b)
        assert st == 200
    if seed["so_a"]:
        st, body, headers = so_call(
            cfg, "GET", f"/serviceOrder/{seed['so_a']}", token=pm_b
        )
        _assert_tmf_error(st, body, 403, "pm-b customer-a service order")
        _assert_no_count_headers(headers, "pm-b customer-a service order")


# ---------------------------------------------------------------------------
# Throwaway order flows: sub-resources, revision, PATCH move, filters
# ---------------------------------------------------------------------------


def test_scope_dev__throwaway_subresources_filter_and_decomposition_status(
    scope_config: dict[str, str],
    admin_token: str,
    pm_tokens: dict[str, str],
    catalog_chain: dict[str, str],
    run_id: str,
) -> None:
    """Item relationships, cancellations, decomposition status and the
    productOrderId filter for a throwaway customer-a order; cleanup is
    re-runnable."""
    cfg = scope_config
    pm = pm_tokens["pm"]
    pm_b = pm_tokens["pm_b"]
    product_order_id = _create_order(
        cfg, admin_token, catalog_chain["product_spec"], run_id, item_count=2
    )
    service_order_id = ""
    cancellation_ids: list[str] = []
    try:
        # Sync decomposition creates exactly one service order for the order.
        st, body, _ = _decompose(cfg, admin_token, product_order_id)
        assert st == 201, f"decomposition returned HTTP {st}: {tmf_error_detail(body)}"
        service_order_id = str(body["id"])

        # Item relationship between the two items.
        st, rel, _ = po_call(
            cfg,
            "POST",
            f"/productOrder/{product_order_id}/productOrderItemRelationship",
            token=admin_token,
            idempotency_key=str(uuid.uuid4()),
            body={
                "@type": "ProductOrderItemRelationship",
                "relationshipType": "bundles",
                "productOrderItem": {"@type": "ProductOrderItemRef", "id": "1"},
                "relatedProductOrderItem": {"@type": "ProductOrderItemRef", "id": "2"},
            },
        )
        assert st == 201, tmf_error_detail(rel)
        st, rels, headers = po_call(
            cfg,
            "GET",
            f"/productOrder/{product_order_id}/productOrderItemRelationship",
            token=pm,
        )
        assert st == 200, tmf_error_detail(rels)
        assert _total(headers, "PM relationships") == 1
        assert _result_count(headers, "PM relationships") == 1
        st, body, headers = po_call(
            cfg,
            "GET",
            f"/productOrder/{product_order_id}/productOrderItemRelationship",
            token=pm_b,
        )
        _assert_tmf_error(st, body, 403, "pm-b relationships")
        _assert_no_count_headers(headers, "pm-b relationships")

        # Immediate cancellation (acknowledged order).
        st, cancel, _ = po_call(
            cfg,
            "POST",
            "/cancelProductOrder",
            token=admin_token,
            idempotency_key=str(uuid.uuid4()),
            body={
                "@type": "CancelProductOrder",
                "productOrder": {"@type": "ProductOrderRef", "id": product_order_id},
                "cancellationReason": "scope read integration test",
            },
        )
        assert st == 201, tmf_error_detail(cancel)
        cancellation_id = str(cancel["id"])
        cancellation_ids.append(cancellation_id)
        st, cancel_read, _ = po_call(
            cfg,
            "GET",
            f"/cancelProductOrder/{cancellation_id}",
            token=pm,
        )
        assert st == 200 and cancel_read.get("id") == cancellation_id
        st, body, headers = po_call(
            cfg,
            "GET",
            f"/cancelProductOrder/{cancellation_id}",
            token=pm_b,
        )
        _assert_tmf_error(st, body, 403, "pm-b cancellation")
        _assert_no_count_headers(headers, "pm-b cancellation")

        # Decomposition status follows the product order's customer.
        st, run, _ = so_call(cfg, "GET", f"/decomposition/{product_order_id}", token=pm)
        assert st == 200 and run.get("productOrderId") == product_order_id
        st, body, headers = so_call(
            cfg, "GET", f"/decomposition/{product_order_id}", token=pm_b
        )
        _assert_tmf_error(st, body, 403, "pm-b decomposition")
        _assert_no_count_headers(headers, "pm-b decomposition")

        # scoped productOrderId filter: in-scope page; other/unknown 403 identical.
        st, filtered, f_headers = so_call(
            cfg,
            "GET",
            f"/serviceOrder?productOrderId={product_order_id}",
            token=pm,
        )
        assert st == 200
        assert _total(f_headers, "PM productOrderId filter") == 1
        assert filtered[0]["id"] == service_order_id
        seed = _discover_seed(cfg, admin_token)
        out_of_scope_po = seed["po_b"] or seed["out_of_scope_po"]
        assert out_of_scope_po, "no out-of-scope product order in dev"
        st_out, body_out, headers_out = so_call(
            cfg,
            "GET",
            f"/serviceOrder?productOrderId={out_of_scope_po}",
            token=pm,
        )
        st_unknown, body_unknown, headers_unknown = so_call(
            cfg,
            "GET",
            f"/serviceOrder?productOrderId={uuid.uuid4()}",
            token=pm,
        )
        _assert_tmf_error(st_out, body_out, 403, "filter out-of-scope")
        _assert_tmf_error(st_unknown, body_unknown, 403, "filter unknown")
        assert body_out == body_unknown, "filter existence must not be disclosed"
        _assert_no_count_headers(headers_out, "filter out-of-scope")
        _assert_no_count_headers(headers_unknown, "filter unknown")
        # Unrestricted unknown filter keeps the empty 200 page.
        st, empty, empty_headers = so_call(
            cfg,
            "GET",
            f"/serviceOrder?productOrderId={uuid.uuid4()}",
            token=admin_token,
        )
        assert st == 200 and empty == []
        assert _total(empty_headers, "admin unknown filter") == 0
    finally:
        _delete_throwaway_orders(
            [product_order_id],
            [service_order_id] if service_order_id else [],
            cancellation_ids,
        )


def test_scope_dev__transactional_revision_inherits_the_original_customer(
    scope_config: dict[str, str],
    admin_token: str,
    pm_tokens: dict[str, str],
    catalog_chain: dict[str, str],
    run_id: str,
) -> None:
    """A transactional revision without relatedParty is readable/counted for
    the original order's PM and forbidden for another PM's."""
    cfg = scope_config
    pm = pm_tokens["pm"]
    pm_b = pm_tokens["pm_b"]
    original = _create_order(
        cfg, admin_token, catalog_chain["product_spec"], run_id, customer="customer-a"
    )
    revision_id: str | None = None
    try:
        _advance_to_in_progress(cfg, admin_token, original)
        st, revision, _ = po_call(
            cfg,
            "POST",
            "/productOrder",
            token=admin_token,
            idempotency_key=str(uuid.uuid4()),
            body={
                "productOrderItem": [
                    _order_item(catalog_chain["product_spec"], item_id="1")
                ],
                "orderRelationship": [
                    {
                        "@type": "OrderRelationship",
                        "id": original,
                        "relationshipType": "supplements",
                    }
                ],
            },
        )
        assert st == 201, (
            f"transactional revision create returned HTTP {st}: "
            f"{tmf_error_detail(revision)}"
        )
        revision_id = str(revision["id"])
        # The spec scenario's GIVEN has the revision in state ``inProgress``; an
        # accepted order starts in ``acknowledged``, so advance it first.
        _advance_to_in_progress(cfg, admin_token, revision_id)
        st, rev_admin, _ = po_call(
            cfg, "GET", f"/productOrder/{revision_id}", token=admin_token
        )
        assert st == 200 and rev_admin.get("state") == "inProgress", (
            f"revision state {rev_admin.get('state')!r} is not inProgress"
        )
        st, rev_read, _ = po_call(cfg, "GET", f"/productOrder/{revision_id}", token=pm)
        assert st == 200 and rev_read.get("id") == revision_id
        st, body, headers = po_call(
            cfg, "GET", f"/productOrder/{revision_id}", token=pm_b
        )
        _assert_tmf_error(st, body, 403, "pm-b revision")
        _assert_no_count_headers(headers, "pm-b revision")
        # Derive the expected customer-a inProgress total from the admin state:
        # orders carrying a customer-a reference plus revisions with no own
        # reference that supplement one.
        st_admin, admin_inprog, _ = po_call(
            cfg, "GET", "/productOrder?state=inProgress&limit=1000", token=admin_token
        )
        assert st_admin == 200
        refs_by_id = {str(order["id"]): _customer_refs(order) for order in admin_inprog}
        expected_total = 0
        for order in admin_inprog:
            order_id = str(order["id"])
            refs = refs_by_id[order_id]
            if "customer-a" in refs:
                expected_total += 1
            elif not refs:
                for relationship in order.get("orderRelationship") or []:
                    if (
                        isinstance(relationship, dict)
                        and relationship.get("relationshipType") == "supplements"
                        and "customer-a"
                        in refs_by_id.get(str(relationship.get("id")), set())
                    ):
                        expected_total += 1
                        break
        st, listed, list_headers = po_call(
            cfg, "GET", "/productOrder?state=inProgress&limit=1000", token=pm
        )
        assert st == 200
        assert revision_id in {str(order["id"]) for order in listed}
        assert _total(list_headers, "PM inProgress with revision") == expected_total
        assert len(listed) == expected_total
    finally:
        _delete_throwaway_orders(
            [original] + ([revision_id] if revision_id else []), [], []
        )


def test_scope_dev__product_order_patch_moves_its_service_orders(
    scope_config: dict[str, str],
    admin_token: str,
    pm_tokens: dict[str, str],
    catalog_chain: dict[str, str],
    run_id: str,
) -> None:
    """PATCH /productOrder/{id} relatedParty moves the product order and its
    service orders to the new customer on the next read."""
    cfg = scope_config
    pm = pm_tokens["pm"]
    pm_b = pm_tokens["pm_b"]
    product_order_id = _create_order(
        cfg, admin_token, catalog_chain["product_spec"], run_id, customer="customer-a"
    )
    service_order_id = ""
    try:
        _advance_to_in_progress(cfg, admin_token, product_order_id)
        st, body, _ = _decompose(cfg, admin_token, product_order_id)
        assert st == 201, tmf_error_detail(body)
        service_order_id = str(body["id"])
        st, patched, _ = po_call(
            cfg,
            "PATCH",
            f"/productOrder/{product_order_id}",
            token=admin_token,
            body={"relatedParty": _related_party("customer-b")},
            content_type="application/merge-patch+json",
        )
        assert st == 200, tmf_error_detail(patched)
        st, _, _ = po_call(cfg, "GET", f"/productOrder/{product_order_id}", token=pm_b)
        assert st == 200, "pm-b should read the moved product order"
        st, _, _ = so_call(cfg, "GET", f"/serviceOrder/{service_order_id}", token=pm_b)
        assert st == 200, "pm-b should read the moved service order"
        st, body, headers = po_call(
            cfg, "GET", f"/productOrder/{product_order_id}", token=pm
        )
        _assert_tmf_error(st, body, 403, "pm old customer product order")
        _assert_no_count_headers(headers, "pm old customer product order")
        st, body, headers = so_call(
            cfg, "GET", f"/serviceOrder/{service_order_id}", token=pm
        )
        _assert_tmf_error(st, body, 403, "pm old customer service order")
        _assert_no_count_headers(headers, "pm old customer service order")
    finally:
        _delete_throwaway_orders(
            [product_order_id],
            [service_order_id] if service_order_id else [],
            [],
        )


def test_scope_dev__service_order_own_relatedparty_change_does_not_move_scope(
    scope_config: dict[str, str],
    admin_token: str,
    pm_tokens: dict[str, str],
    catalog_chain: dict[str, str],
    run_id: str,
) -> None:
    """A service-order-only relatedParty PATCH does not change its scope."""
    cfg = scope_config
    pm = pm_tokens["pm"]
    pm_b = pm_tokens["pm_b"]
    product_order_id = _create_order(
        cfg, admin_token, catalog_chain["product_spec"], run_id, customer="customer-a"
    )
    service_order_id = ""
    try:
        st, body, _ = _decompose(cfg, admin_token, product_order_id)
        assert st == 201, tmf_error_detail(body)
        service_order_id = str(body["id"])
        st, patched, _ = so_call(
            cfg,
            "PATCH",
            f"/serviceOrder/{service_order_id}",
            token=admin_token,
            body={"relatedParty": _related_party("customer-b")},
            content_type="application/merge-patch+json",
        )
        assert st == 200, tmf_error_detail(patched)
        st, body, headers = so_call(
            cfg, "GET", f"/serviceOrder/{service_order_id}", token=pm_b
        )
        _assert_tmf_error(st, body, 403, "pm-b after service-order patch")
        _assert_no_count_headers(headers, "pm-b after service-order patch")
        st, read, _ = so_call(cfg, "GET", f"/serviceOrder/{service_order_id}", token=pm)
        assert st == 200 and read.get("id") == service_order_id
    finally:
        _delete_throwaway_orders(
            [product_order_id],
            [service_order_id] if service_order_id else [],
            [],
        )


# ---------------------------------------------------------------------------
# Assignment / role timing, auditRecord, Portal hierarchy, operational checks
# ---------------------------------------------------------------------------


def test_scope_dev__unassignment_and_role_change_take_effect(
    scope_config: dict[str, str],
    admin_token: str,
    secrets_manager: Any,
    pm_tokens: dict[str, str],
    run_id: str,
) -> None:
    """Unassignment revokes access on the next request; a role change takes
    effect with a fresh token."""
    cfg = scope_config
    seed = _discover_seed(cfg, admin_token)
    if not seed["po_b"]:
        pytest.skip("no customer-b product order in dev")
    pm_b = pm_tokens["pm_b"]
    # Unassign the throwaway pm-b user from customer-b → po-b becomes 403. The
    # temp user and its remaining fixture rows are removed on teardown.
    status, assignments, _ = id_call(
        cfg,
        "GET",
        f"/customerAssignment?user={urllib.parse.quote(_sub_of(pm_b))}",
        token=admin_token,
    )
    assert status == 200
    assignment = next(
        (
            row
            for row in assignments
            if str((row.get("customer") or {}).get("id")) == "customer-b"
        ),
        None,
    )
    assert assignment is not None, "the pm-b → customer-b assignment was not created"
    status, _, _ = id_call(
        cfg,
        "DELETE",
        f"/customerAssignment/{assignment['id']}",
        token=admin_token,
        idempotency_key=str(uuid.uuid4()),
    )
    assert status == 204, f"unassignment failed (HTTP {status})"
    st, body, headers = po_call(cfg, "GET", f"/productOrder/{seed['po_b']}", token=pm_b)
    _assert_tmf_error(st, body, 403, "pm-b after unassignment")
    _assert_no_count_headers(headers, "pm-b after unassignment")

    # Role change: the seeded galaxy-pm user gains admin; a fresh token reads
    # customer-b orders while the old token remains customer-scoped. The role
    # assignment is removed on teardown.
    pm_user = pm_tokens["pm"]
    user_role_id = _create_user_role(cfg, admin_token, _sub_of(pm_user), "admin")
    try:
        fresh_token = _sign_in_token(
            cfg,
            secrets_manager,
            "galaxy-pm",
            _secret(secrets_manager, "galaxy/dev/identity/pm-user-password"),
        )
        st, _, _ = po_call(cfg, "GET", f"/productOrder/{seed['po_b']}", token=pm_user)
        assert st == 403, "the old token must remain customer-scoped"
        st, _, headers = po_call(
            cfg, "GET", f"/productOrder/{seed['po_b']}", token=fresh_token
        )
        assert st == 200, "a fresh token with admin must read all orders"
    finally:
        _delete_user_role(cfg, admin_token, user_role_id)


def test_scope_dev__audit_record_authorization_is_unchanged(
    scope_config: dict[str, str],
    pm_tokens: dict[str, str],
    admin_token: str,
) -> None:
    """GET /auditRecord stays PM 403, orderOperations and integrationEngineer
    200, machine clients denied; unknown entity 404."""
    cfg = scope_config
    seed = _discover_seed(cfg, admin_token)
    entity_id = seed["po_a"] or seed["po_any"]
    if not entity_id:
        pytest.skip("no product order available for the auditRecord fixture")
    st, body, _headers = po_call(
        cfg, "GET", f"/auditRecord?entityId={entity_id}", token=pm_tokens["pm"]
    )
    _assert_tmf_error(st, body, 403, "PM auditRecord")
    _assert_tmf_error_keys(body, "PM auditRecord")
    st, _, _ = po_call(
        cfg,
        "GET",
        f"/auditRecord?entityId={entity_id}",
        token=pm_tokens["order_operations"],
    )
    assert st == 200, "orderOperations should read auditRecord"
    st, _, _ = po_call(
        cfg,
        "GET",
        f"/auditRecord?entityId={entity_id}",
        token=pm_tokens["integration_engineer"],
    )
    assert st == 200, "integrationEngineer should read auditRecord"
    st, body, _ = po_call(
        cfg,
        "GET",
        f"/auditRecord?entityId={entity_id}",
        token=pm_tokens["machine"],
    )
    _assert_tmf_error(st, body, 403, "machine auditRecord")
    st, body, _ = po_call(
        cfg,
        "GET",
        "/auditRecord?entityId=po-9999-item-9",
        token=pm_tokens["order_operations"],
    )
    _assert_tmf_error(st, body, 404, "unknown audit entity")


def test_scope_dev__portal_hierarchy_project_linked_order_reads(
    scope_config: dict[str, str],
    admin_token: str,
    pm_token: str,
) -> None:
    """Portal hierarchy reads: project-linked orders carrying the project's
    customer (``customer-a``) return 200 for galaxy-pm; present linked orders
    with no customer reference or another customer return 403 TMF Error (no
    data, no count headers); unknown milestone-linked ids return 404. Dev has
    no customer-a umbrella/child-classified seed orders, so that specific
    fixture scenario stays covered by the unit, contract and security suites.
    """
    cfg = scope_config
    projects, _ = _list_pm_all(cfg, admin_token, "/customerProject", {})
    candidates = [
        project
        for project in projects
        if isinstance(project, dict)
        and str(project.get("customerExternalId")) == "customer-a"
    ]
    chosen: dict[str, Any] | None = None
    linked: list[str] = []
    for project in candidates:
        project_id = str(project.get("id") or "")
        if not project_id:
            continue
        milestones, _ = _list_pm_all(
            cfg, admin_token, "/milestone", {"customerProjectId": project_id}
        )
        ids = list(
            dict.fromkeys(
                str(milestone["orderId"])
                for milestone in milestones
                if isinstance(milestone, dict)
                and isinstance(milestone.get("orderId"), str)
                and milestone.get("orderId")
            )
        )
        if ids:
            chosen = project
            linked = ids
            break
    if chosen is None:
        pytest.skip("no customer-a project with milestone-linked orders in dev")
    seed = _discover_seed(cfg, admin_token)
    project_customer = str(chosen.get("customerExternalId"))
    in_scope: list[str] = []
    out_of_scope: list[str] = []
    no_customer: list[str] = []
    unknown: list[str] = []
    for order_id in linked:
        refs = seed["product_refs"].get(order_id)
        if refs is None:
            status_admin, body_admin, _ = po_call(
                cfg, "GET", f"/productOrder/{order_id}", token=admin_token
            )
            if status_admin == 404:
                unknown.append(order_id)
                continue
            assert status_admin == 200 and isinstance(body_admin, dict), (
                f"admin read of milestone-linked order {order_id} returned "
                f"HTTP {status_admin}: {tmf_error_detail(body_admin)}"
            )
            refs = _customer_refs(body_admin)
        if not refs:
            no_customer.append(order_id)
        elif project_customer in refs:
            in_scope.append(order_id)
        else:
            out_of_scope.append(order_id)
    assert len(in_scope) + len(out_of_scope) + len(no_customer) + len(unknown) == len(
        linked
    )
    if in_scope:
        for order_id in in_scope:
            st, body, _ = po_call(
                cfg, "GET", f"/productOrder/{order_id}", token=pm_token
            )
            assert st == 200, (
                f"in-scope project-linked order {order_id} returned HTTP {st}: "
                f"{tmf_error_detail(body)}"
            )
            assert isinstance(body, dict) and body.get("id") == order_id
    for order_id in out_of_scope + no_customer:
        st, body, headers = po_call(
            cfg, "GET", f"/productOrder/{order_id}", token=pm_token
        )
        _assert_tmf_error(st, body, 403, f"portal linked order {order_id}")
        _assert_tmf_error_keys(body, f"portal linked order {order_id}")
        _assert_no_count_headers(headers, f"portal linked order {order_id}")
        assert "relatedParty" not in str(body)
    for order_id in unknown:
        st, body, _ = po_call(cfg, "GET", f"/productOrder/{order_id}", token=pm_token)
        _assert_tmf_error(st, body, 404, f"unknown portal linked order {order_id}")
    print(
        f"Portal fixture: project={chosen.get('id')} "
        f"customer={project_customer} linked={len(linked)} "
        f"in_scope_200={len(in_scope)} out_of_scope_403={len(out_of_scope)} "
        f"no_customer_403={len(no_customer)} unknown_404={len(unknown)}"
    )


def test_scope_dev__galaxy_policy_force_fail_is_absent_from_ordering_lambdas(
    scope_config: dict[str, str],
) -> None:
    """``GALAXY_POLICY_FORCE_FAIL`` is not set on either ordering Lambda (the
    fail-closed toggle is never enabled in dev)."""
    import boto3

    cfg = scope_config
    client = boto3.client("lambda", region_name=cfg["region"])
    functions = list_functions(client)["Functions"]
    names = {fn["FunctionName"] for fn in functions}
    ordering = [
        fn
        for fn in functions
        if "ProductOrdering" in fn["FunctionName"]
        or "ServiceOrdering" in fn["FunctionName"]
        or fn["FunctionName"].lower().startswith("galaxy-product-ordering")
        or fn["FunctionName"].lower().startswith("galaxy-service-ordering")
    ]
    # Fall back to the stack's API functions by naming convention if the
    # deployment prefixes differ.
    if not ordering:
        ordering = [
            fn
            for fn in functions
            if any(
                token in fn["FunctionName"].lower()
                for token in ("product-ordering", "service-ordering")
            )
        ]
    assert ordering, f"no ordering Lambdas found (known: {sorted(names)[:10]})"
    for fn in ordering:
        env = (fn.get("Environment") or {}).get("Variables") or {}
        assert "GALAXY_POLICY_FORCE_FAIL" not in env, (
            f"GALAXY_POLICY_FORCE_FAIL must not be set on {fn['FunctionName']}"
        )

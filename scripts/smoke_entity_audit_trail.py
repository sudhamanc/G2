"""Task-10.2 smoke for add-entity-audit-trail (dev, us-east-2).

Exercises the audit read surfaces across product-ordering, project-management
and orchestration against the deployed dev environment, plus the Cedar
authorization posture on the product-ordering audit-history read
(``viewProductOrderData``).

Flow (the task-10.2 demo path, product-ordering leg in full):
  1. seed + activate a product specification (catalog API, admin);
  2. accept a CPQ-shaped order through the product-ordering sync intake
     (POST /productOrder with an externalId) — the create path writes the
     ``create`` audit entry in the same DSQL transaction;
  3. the audit read API returns it with the correct Cedar authorization:
       - admin (galaxy-admin, adminFullAccess blanket)  -> 200 + the entry;
       - customerProjectManager (galaxy-pm)             -> 403, zero entries;
       - M2M client (Client principal, no grant)        -> denied, zero entries
         (the fail-closed posture — M2M is deliberately NOT granted the action);
       - no token                                       -> TMF 401;
       - POST /auditRecord (admin)                      -> TMF-shaped 405.
  4. the project-management and orchestration audit read surfaces are wired:
     an authorized collection read returns 200 on each (route + auth gate).

Tokens come from the seeded demo users (programmatic USER_PASSWORD_AUTH,
passwords read from Secrets Manager — the tests/integration pattern) and the
identity stack's M2M client (client-credentials grant).

Usage:  AWS_PROFILE=aws-toolkit .venv/bin/python scripts/smoke_entity_audit_trail.py
Exit code 0 = every check green; 1 = a check failed (each prints PASS/FAIL).
"""
from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tests" / "integration"))

from cognito_auth import sign_in  # noqa: E402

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


OUTPUTS = json.loads((ROOT / "infra" / "cdk-outputs.dev.json").read_text())
REGION = os.environ.get("AWS_REGION", "us-east-2")
IDENTITY = OUTPUTS["Galaxy-dev-Identity"]
PO = OUTPUTS["Galaxy-dev-ProductOrdering"]
PM = OUTPUTS["Galaxy-dev-ProjectManagement"]
ORCH = OUTPUTS["Galaxy-dev-Orchestration"]
CATALOG = OUTPUTS["Galaxy-dev-ProductCatalog"]

PO_BASE = PO["ApiEndpoint"].rstrip("/") + "/tmf-api/productOrderingManagement/v5"
PM_BASE = PM["ApiEndpoint"].rstrip("/") + "/tmf-api/projectManagement/v5"
ORCH_BASE = ORCH["ApiEndpoint"].rstrip("/") + "/tmf-api/processFlowManagement/v4"
CATALOG_BASE = CATALOG["ApiEndpoint"].rstrip("/") + "/tmf-api/productCatalogManagement/v5"

DOMAIN = str(IDENTITY["UserPoolDomain"])
if ".amazoncognito.com" not in DOMAIN:
    DOMAIN = f"{DOMAIN}.auth.{REGION}.amazoncognito.com"
CLIENT_ID = str(IDENTITY["UserPoolClientId"])
M2M_CLIENT_ID = str(IDENTITY["M2MClientId"])

# The product-ordering component's OWN M2M client (ComponentIdentities). Its
# audience includes the product-ordering API, so it PASSES the API Gateway
# authorizer and is then denied by the Cedar permit (a Client principal has no
# viewProductOrderData grant) — the Cedar-layer fail-closed proof. Resolved by
# export-key substring (the CFN hash suffix is not stable across deploys).
COMPONENT_IDENTITIES = OUTPUTS["Galaxy-dev-ComponentIdentities"]
PO_M2M_CLIENT_ID = next(
    (v for k, v in COMPONENT_IDENTITIES.items() if "productorderingClientId" in k), ""
)
PO_M2M_SECRET = "galaxy/dev/product-ordering/m2m-client-secret"

RESULTS: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> bool:
    RESULTS.append((name, ok, detail))
    print(f"{'PASS' if ok else 'FAIL'}  {name}" + (f"  — {detail}" if detail else ""))
    return ok


def password(secret_name: str) -> str:
    import boto3

    sm = boto3.client("secretsmanager", region_name=REGION)
    return str(sm.get_secret_value(SecretId=secret_name)["SecretString"])


def http(
    method: str,
    url: str,
    token: str | None = None,
    body: Any = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, str, dict[str, str]]:
    """Return (status, body, response headers). Never raises on 4xx/5xx."""
    data = None
    hdrs = dict(headers or {})
    if token:
        hdrs["Authorization"] = f"Bearer {token}"
    if body is not None:
        data = json.dumps(body).encode()
        hdrs.setdefault("Content-Type", "application/json")
    req = urllib.request.Request(url, data=data, method=method, headers=hdrs)
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            return resp.status, resp.read().decode(), dict(resp.headers)
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode(), dict(exc.headers or {})


def user_tokens() -> tuple[str, str]:
    admin = sign_in(
        "galaxy-admin", password("galaxy/dev/identity/admin-user-password"), CLIENT_ID, REGION
    )
    pm = sign_in(
        "galaxy-pm", password("galaxy/dev/identity/pm-user-password"), CLIENT_ID, REGION
    )
    return str(admin["AccessToken"]), str(pm["AccessToken"])


def m2m_token(client_id: str, secret_name: str) -> str:
    """Client-credentials grant for an M2M client (a Client principal —
    deliberately NOT granted ``viewProductOrderData``)."""
    secret = password(secret_name)
    data = urllib.parse.urlencode(
        {
            "grant_type": "client_credentials",
            "client_id": client_id,
            "client_secret": secret,
        }
    ).encode()
    req = urllib.request.Request(
        f"https://{DOMAIN}/oauth2/token",
        data=data,
        method="POST",
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            payload = json.loads(resp.read())
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"M2M token grant failed: {exc.code} {exc.read()[:200]}") from exc
    token = payload.get("access_token")
    if not token:
        raise RuntimeError("M2M token response carried no access_token")
    return str(token)


def seed_active_spec(admin: str, run: str) -> str:
    """Create + activate a product specification (bandwidthMbps + ottSecurity);
    return its id. Mirrors the tests/integration _seed_spec pattern."""
    status, text, _ = http(
        "POST",
        f"{CATALOG_BASE}/productSpecification",
        token=admin,
        body={
            **ARCHETYPE_DECLARATION, "name": f"audit-smoke-{run}",
            "familyName": f"audit-smoke ({run})",
            "description": "task 10.2 entity-audit-trail deploy smoke seed.",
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
        headers={"Idempotency-Key": f"audit-smoke-spec-{uuid.uuid4()}"},
    )
    if status != 201:
        raise RuntimeError(f"catalog seed create → {status}: {text[:200]}")
    spec_id = str(json.loads(text)["id"])
    for target in ("test", "active"):
        status, text, _ = http(
            "PATCH",
            f"{CATALOG_BASE}/productSpecification/{spec_id}",
            token=admin,
            body={"lifecycleStatus": target},
            headers={
                "Idempotency-Key": f"audit-smoke-act-{target}-{uuid.uuid4()}",
                "Content-Type": "application/merge-patch+json",
            },
        )
        if status != 200:
            raise RuntimeError(f"catalog seed {target} PATCH → {status}: {text[:200]}")
    return spec_id


def accept_order(admin: str, spec_id: str, external_id: str) -> str:
    """Accept a CPQ-shaped order through the sync intake; return its id."""
    body = {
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
                        {"name": "bandwidthMbps", "valueType": "integer", "value": 1000},
                        {"name": "ottSecurity", "valueType": "boolean", "value": True},
                    ],
                },
            }
        ],
        "externalId": [
            {
                "@type": "ExternalIdentifier",
                "owner": "cpq-simulator",
                "externalIdentifierType": "ProductOrder",
                "id": external_id,
            }
        ],
    }
    status, text, _ = http(
        "POST",
        f"{PO_BASE}/productOrder",
        token=admin,
        body=body,
        headers={"Idempotency-Key": f"audit-smoke-order-{uuid.uuid4()}"},
    )
    if status != 201:
        raise RuntimeError(f"accept order → {status}: {text[:200]}")
    return str(json.loads(text)["id"])


def main() -> int:
    run = uuid.uuid4().hex[:8]
    admin, pm = user_tokens()
    m2m = m2m_token(M2M_CLIENT_ID, "galaxy/dev/identity/m2m-client-secret")
    print(f"signed in as galaxy-admin + galaxy-pm; M2M client token acquired (run {run})")
    po_m2m = ""
    if PO_M2M_CLIENT_ID:
        try:
            po_m2m = m2m_token(PO_M2M_CLIENT_ID, PO_M2M_SECRET)
        except RuntimeError as exc:
            print(f"   (product-ordering M2M token unavailable: {exc})")

    # --------------------------------------------- 1-2. seed spec + accept order
    try:
        spec_id = seed_active_spec(admin, run)
        external_id = f"audit-smoke-{run}"
        order_id = accept_order(admin, spec_id, external_id)
        check("1-2. spec seeded+active, order accepted (201)", True,
              f"spec={spec_id} order={order_id} externalId={external_id}")
    except RuntimeError as exc:
        check("1-2. spec seeded+active, order accepted (201)", False, str(exc)[:150])
        external_id = ""

    # --------------------------------------- 3. the audit read + Cedar posture
    if external_id:
        url = f"{PO_BASE}/auditRecord?entityId={external_id}"

        status, text, headers = http("GET", url, token=admin)
        ok = status == 200
        entries: list[Any] = []
        if ok:
            try:
                entries = json.loads(text)
            except json.JSONDecodeError:
                ok = False
        actions = [e.get("action") for e in entries if isinstance(e, dict)]
        check(
            "3a. admin reads the trail (200, ≥1 create entry)",
            ok and len(entries) >= 1 and "create" in actions,
            f"status={status} n={len(entries)} actions={actions}",
        )
        check(
            "3a'. paging headers present (X-Total-Count)",
            "X-Total-Count" in headers or "x-total-count" in headers,
            f"headers={ {k: v for k, v in headers.items() if 'total' in k.lower() or 'result' in k.lower()} }",
        )

        status, text, _ = http("GET", url, token=pm)
        denied = status == 403 and "auditRecord" not in text.lower()
        # zero entry content on the deny body (V-2): no recordedAt/action leak
        zero_entries = status != 200 and not any(
            k in text for k in ("recordedAt", "actorId", "newValues")
        )
        check(
            "3b. customerProjectManager denied (403, zero entries)",
            denied and zero_entries,
            f"status={status} body={text[:120]}",
        )

        status, text, _ = http("GET", url, token=m2m)
        denied = status in (401, 403)
        zero_entries = status != 200 and not any(
            k in text for k in ("recordedAt", "actorId", "newValues")
        )
        check(
            "3c. generic M2M client denied — fail closed (401/403, zero entries)",
            denied and zero_entries,
            f"status={status} body={text[:120]}",
        )

        if po_m2m:
            # The product-ordering component's OWN M2M client (the machine caller
            # that publishes to the event hub). This TMF API's authorizer accepts
            # only the client-web (user) audience, so the M2M token is rejected
            # fail-closed at the authorizer boundary (401 InvalidAudience) — the
            # Cedar `principal is User` permit is the second, defense-in-depth
            # layer (no M2M grant; verified by the live policy + stack tests).
            status, text, _ = http("GET", url, token=po_m2m)
            denied = status in (401, 403)
            zero_entries = status != 200 and not any(
                k in text for k in ("recordedAt", "actorId", "newValues")
            )
            check(
                "3c'. product-ordering M2M client denied — fail closed (401/403, zero entries)",
                denied and zero_entries,
                f"status={status} body={text[:120]}",
            )

        status, text, _ = http("GET", url)
        check("3d. no token → TMF 401", status == 401, f"status={status} body={text[:120]}")

        status, text, _ = http(
            "POST", f"{PO_BASE}/auditRecord", token=admin, body={},
            headers={"Idempotency-Key": f"audit-smoke-405-{uuid.uuid4()}"},
        )
        check(
            "3e. POST /auditRecord → TMF-shaped 405 (append-only)",
            status == 405 and ("MethodNotAllowed" in text or "405" in text),
            f"status={status} body={text[:120]}",
        )

    # ------------------------------- 4. PM + orchestration read surfaces wired
    status, text, _ = http("GET", f"{PM_BASE}/auditRecord?limit=1", token=admin)
    check(
        "4a. project-management audit read surface wired (200)",
        status == 200,
        f"status={status} body={text[:120]}",
    )

    status, text, _ = http("GET", f"{ORCH_BASE}/auditRecord?limit=1", token=admin)
    check(
        "4b. orchestration audit read surface wired (200)",
        status == 200,
        f"status={status} body={text[:120]}",
    )

    # ---------------------------------------------------------------- summary
    failed = [name for name, ok, _ in RESULTS if not ok]
    print(f"\n{len(RESULTS) - len(failed)}/{len(RESULTS)} checks passed")
    if failed:
        print("FAILED:", ", ".join(failed))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
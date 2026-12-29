#!/usr/bin/env python3
"""Operator dev smoke gate for add-archetype-registry (task 10.2).

Run by a human after the approved dev deploy (the deploy itself stays a
human-gated operator step; see docs/runbooks/archetype-registry-release.md):

    AWS_PROFILE=aws-toolkit python3 scripts/smoke_archetype_registry.py
    python3 scripts/smoke_archetype_registry.py --list-checks

Checks (the authoritative list is CHECK_LIST below; --list-checks prints it):

  C01  GET /archetype?status=active returns the six seeded archetypes;
       managed-hardware-service lists eight modifiers and the construction
       variant.
  C02  GET /modifier?status=active lists the eight seeded modifiers.
  C03  create a product specification with a valid declaration (201, response
       carries it) — also proves product-catalog resolved the SSM endpoint
       parameter (not 503).
  C04  create a CFS service specification and a fulfillment pattern, dry-run
       and publish it (the freshly published pattern for C05).
  C05  create an archetype for the freshly published pattern (201 + Location).
  C06  resolve the created product specification version (200 with resolved
       pattern and PONR name + stepId).
  C07  retire the non-referenced created archetype (200).
  C08  catalogManager-only caller 403 on archetype create and serviceDesigner
       201.
  C09  DELETE route 404 (no delete operation).
  C10  unauthenticated 401.
  C11  verify the manageArchetypeRegistry policy in the policy store.
  C12  SSM parameter resolve (declaration create 201, not 503).

Endpoints, Cognito ids and the policy-store id come from
``infra/cdk-outputs.dev.json``. The seeded demo admin password is read from
Secrets Manager; the throwaway ``serviceDesigner`` and ``catalogManager``
Cognito users (no seeded demo user carries those groups) are created at run
time with generated passwords and deleted in teardown. Nothing here embeds a
secret, host or endpoint literal.

Exit code 0 = every check green; 1 = at least one check failed (each prints
PASS or FAIL).
"""

from __future__ import annotations

import json
import os
import secrets
import string
import sys
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tests" / "integration"))

REGION = os.environ.get("AWS_REGION", "us-east-2")
ENV = os.environ.get("GALAXY_ENV", "dev")
OUTPUTS_PATH = ROOT / "infra" / "cdk-outputs.dev.json"

SERVICE_CATALOG_API_BASE = "/tmf-api/serviceCatalogManagement/v5"
PRODUCT_CATALOG_API_BASE = "/tmf-api/productCatalogManagement/v5"

ADMIN_USER = "galaxy-admin"
ADMIN_PASSWORD_SECRET = "galaxy/dev/identity/admin-user-password"

SD_USER_PREFIX = "galaxy-sd-smoke"
CM_USER_PREFIX = "galaxy-cm-smoke"

POLICY_NAME_MARKER = "serviceCatalogManageArchetypeRegistry"

SEEDED_ARCHETYPE_CODES = (
    "shared-connectivity",
    "dedicated-connectivity",
    "managed-hardware-service",
    "unified-communications",
    "pure-service",
    "professional-services",
)
SEEDED_MODIFIER_CODES = (
    "siteBound",
    "equipmentOwnership",
    "delivery",
    "buildRequired",
    "billingModel",
    "install",
    "highAvailability",
    "quantitySeat",
)

MANAGED_DECLARATION = (
    {"modifier": "siteBound", "value": "yes"},
    {"modifier": "equipmentOwnership", "value": "rental"},
    {"modifier": "delivery", "value": "onNet"},
    {"modifier": "buildRequired", "value": "no"},
    {"modifier": "billingModel", "value": "flatRecurring"},
    {"modifier": "install", "value": "self"},
    {"modifier": "highAvailability", "value": "no"},
    {"modifier": "quantitySeat", "minimum": 1, "maximum": 50},
)

SMOKE_PATTERN_STEPS = (
    {
        "id": "prepare",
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
        "id": "deliver",
        "kind": "callSystem",
        "system": "cosmos",
        "operation": "enableSecurity",
        "completionMode": "callback",
        "dependsOn": ["prepare"],
        "retryPolicy": {
            "maxAttempts": 3,
            "initialInterval": "PT10S",
            "backoffCoefficient": 2,
            "maxInterval": "PT2M",
        },
        "timeout": "P3D",
        "jeopardyAfter": "P2D",
        "ponr": True,
        "name": "Delivery confirmed",
    },
)

CHECK_LIST = (
    {
        "id": "C01",
        "title": "seeded archetypes",
        "covers": "GET /archetype?status=active returns six seeded archetypes with "
        "managed-hardware-service listing eight modifiers and the construction variant",
    },
    {
        "id": "C02",
        "title": "seeded modifiers",
        "covers": "GET /modifier?status=active lists eight seeded modifier definitions",
    },
    {
        "id": "C03",
        "title": "declaration create",
        "covers": "create a product specification with a valid declaration (201, response carries it)",
    },
    {
        "id": "C04",
        "title": "freshly published pattern",
        "covers": "create a CFS service specification and fulfillment pattern, dry-run and publish it "
        "(precondition for C05)",
    },
    {
        "id": "C05",
        "title": "archetype create",
        "covers": "create an archetype for a freshly published pattern (201 + Location)",
    },
    {
        "id": "C06",
        "title": "resolution",
        "covers": "resolve the created specification version (200 with resolved pattern and "
        "PONR name + stepId)",
    },
    {
        "id": "C07",
        "title": "retire",
        "covers": "retire a non-referenced archetype (200)",
    },
    {
        "id": "C08",
        "title": "role matrix",
        "covers": "catalogManager-only caller 403 on archetype create and serviceDesigner 201",
    },
    {
        "id": "C09",
        "title": "DELETE route",
        "covers": "DELETE route 404 (no delete operation on /archetype or /modifier)",
    },
    {
        "id": "C10",
        "title": "unauthenticated",
        "covers": "unauthenticated 401",
    },
    {
        "id": "C11",
        "title": "manageArchetypeRegistry policy",
        "covers": "verify the manageArchetypeRegistry policy (User-only permit for admin or "
        "serviceDesigner, no forbid)",
    },
    {
        "id": "C12",
        "title": "SSM parameter resolve",
        "covers": "SSM parameter /galaxy/<env>/service-catalog/api-endpoint resolves; declaration "
        "create not 503",
    },
)

FAILURES: list[str] = []
PASSED = 0


def check(name: str, ok: bool, detail: str = "") -> bool:
    """Print one PASS/FAIL line and record a failure."""
    global PASSED
    mark = "PASS" if ok else "FAIL"
    print(f"  [{mark}] {name}" + (f" — {detail}" if detail else ""))
    if ok:
        PASSED += 1
    else:
        FAILURES.append(name)
    return ok


def _short(value: Any, limit: int = 220) -> str:
    text = str(value)
    return text if len(text) <= limit else text[: limit - 3] + "..."


def _json_or_none(text: str) -> Any:
    try:
        return json.loads(text) if text else None
    except ValueError:
        return None


def _header(headers: dict[str, str], name: str) -> str:
    for key, value in headers.items():
        if key.lower() == name.lower():
            return str(value)
    return ""


def http(
    method: str,
    url: str,
    token: str | None = None,
    body: Any = None,
    headers: dict[str, str] | None = None,
    timeout: int = 60,
) -> tuple[int, str, dict[str, str]]:
    """Return (status, body text, response headers). Never raises on 4xx/5xx."""
    data = None
    hdrs = dict(headers or {})
    if token:
        hdrs["Authorization"] = f"Bearer {token}"
    if body is not None:
        data = json.dumps(body).encode()
        hdrs.setdefault("Content-Type", "application/json")
    req = urllib.request.Request(url, data=data, method=method, headers=hdrs)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read().decode(), dict(resp.headers)
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode(), dict(exc.headers or {})


def secret_value(secret_name: str) -> str:
    """Read a Secrets Manager secret value at run time (never logged)."""
    import boto3

    sm = boto3.client("secretsmanager", region_name=REGION)
    return str(sm.get_secret_value(SecretId=secret_name)["SecretString"])


def sign_in_user(username: str, password: str, client_id: str) -> str:
    """Programmatic Cognito USER_PASSWORD_AUTH sign-in; returns the access token."""
    from cognito_auth import sign_in

    result = sign_in(username, password, client_id, REGION)
    return str(result["AccessToken"])


def _strong_password() -> str:
    """Generate a password satisfying the pool policy. Never logged."""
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


def create_role_user(cognito: Any, pool_id: str, username: str, group: str) -> str:
    """Create a throwaway Cognito user in ``group``; return its generated password."""
    password = _strong_password()
    cognito.admin_create_user(
        UserPoolId=pool_id,
        Username=username,
        TemporaryPassword=password,
        UserAttributes=[{"Name": "email", "Value": f"{username}@galaxy-dev.example"}],
    )
    cognito.admin_set_user_password(
        UserPoolId=pool_id,
        Username=username,
        Password=password,
        Permanent=True,
    )
    cognito.admin_add_user_to_group(
        UserPoolId=pool_id,
        Username=username,
        GroupName=group,
    )
    return password


def delete_role_user(cognito: Any, pool_id: str, username: str) -> None:
    """Best-effort teardown of a throwaway Cognito user."""
    try:
        cognito.admin_delete_user(UserPoolId=pool_id, Username=username)
    except Exception:  # noqa: BLE001 - best-effort cleanup only
        pass


def _print_checks() -> None:
    print("Operator smoke checks for add-archetype-registry (task 10.2):")
    for item in CHECK_LIST:
        print(f"  {item['id']}  {item['title']} — {item['covers']}")


def main(argv: list[str]) -> int:
    if "--list-checks" in argv:
        _print_checks()
        return 0

    if not OUTPUTS_PATH.exists():
        print(
            f"FAIL  {OUTPUTS_PATH} not found — deploy Galaxy-dev-ProductCatalog and "
            "Galaxy-dev-ServiceCatalog as the human-gated operator step first"
        )
        return 1

    try:
        outputs = json.loads(OUTPUTS_PATH.read_text())
        identity = outputs["Galaxy-dev-Identity"]
        sc = outputs["Galaxy-dev-ServiceCatalog"]
        pc = outputs["Galaxy-dev-ProductCatalog"]
        sc_endpoint = str(sc["ApiEndpoint"]).rstrip("/")
        pc_endpoint = str(pc["ApiEndpoint"]).rstrip("/")
        client_id = str(identity["UserPoolClientId"])
        pool_id = str(identity["UserPoolId"])
        policy_store_id = str(identity["PolicyStoreId"])
    except (KeyError, ValueError) as exc:
        print(f"FAIL  {OUTPUTS_PATH} is missing a required stack output ({exc})")
        return 1

    sc_api = sc_endpoint + SERVICE_CATALOG_API_BASE
    pc_api = pc_endpoint + PRODUCT_CATALOG_API_BASE

    run = uuid.uuid4().hex[:8]
    print(f"add-archetype-registry smoke run {run}")

    try:
        admin_token = sign_in_user(
            ADMIN_USER, secret_value(ADMIN_PASSWORD_SECRET), client_id
        )
    except Exception as exc:  # noqa: BLE001 - surfaced as an operator failure
        print(
            f"FAIL  could not sign in {ADMIN_USER}: {_short(exc)}. "
            "Check AWS_PROFILE=aws-toolkit and run `aws login --profile aws-toolkit` "
            "if credentials are missing or expired."
        )
        return 1

    import boto3

    cognito = boto3.client("cognito-idp", region_name=REGION)
    sd_username = f"{SD_USER_PREFIX}-{run}"
    cm_username = f"{CM_USER_PREFIX}-{run}"
    sd_created = False
    cm_created = False
    spec_id = ""
    archetype_id = ""
    archetype_create_status = None
    declaration_create_status = None
    pattern_id = ""
    mod_by_code: dict[str, dict[str, Any]] = {}

    try:
        sd_password = create_role_user(cognito, pool_id, sd_username, "serviceDesigner")
        sd_created = True
        cm_password = create_role_user(cognito, pool_id, cm_username, "catalogManager")
        cm_created = True
        sd_token = sign_in_user(sd_username, sd_password, client_id)
        cm_token = sign_in_user(cm_username, cm_password, client_id)
        print("signed in as galaxy-admin plus throwaway serviceDesigner and catalogManager users")

        # ------------------------------------------------ C01 seeded archetypes
        print("\nC01 seeded archetypes:")
        status, text, _ = http(
            "GET", f"{sc_api}/archetype?status=active&limit=100", token=sd_token
        )
        check("C01 GET /archetype?status=active -> 200", status == 200, f"status={status}")
        baseline = _json_or_none(text) if status == 200 else None
        archetypes = baseline if isinstance(baseline, list) else []
        by_code = {
            str(item.get("code")): item
            for item in archetypes
            if isinstance(item, dict)
        }
        check(
            "C01 six seeded active archetypes",
            set(by_code) == set(SEEDED_ARCHETYPE_CODES),
            f"codes={sorted(by_code)}",
        )
        managed = by_code.get("managed-hardware-service") or {}
        declared_modifiers = managed.get("applicableModifiers") or []
        check(
            "C01 managed-hardware-service lists eight modifiers",
            len(declared_modifiers) == 8
            and set(declared_modifiers) == set(SEEDED_MODIFIER_CODES),
            f"modifiers={sorted(declared_modifiers)}",
        )
        variants = managed.get("patternVariants") or []
        construction = [
            variant
            for variant in variants
            if isinstance(variant, dict)
            and variant.get("condition") == [{"modifier": "buildRequired", "value": "yes"}]
        ]
        construction_ok = (
            len(construction) == 1
            and construction[0].get("ponrMilestone") == "Construction complete"
            and bool((construction[0].get("pattern") or {}).get("id"))
        )
        check(
            "C01 construction variant (buildRequired=yes -> Construction complete)",
            construction_ok,
            f"variants={_short(variants)}",
        )

        # ------------------------------------------------ C02 seeded modifiers
        print("\nC02 seeded modifiers:")
        status, text, _ = http(
            "GET", f"{sc_api}/modifier?status=active&limit=100", token=sd_token
        )
        check("C02 GET /modifier?status=active -> 200", status == 200, f"status={status}")
        modifier_body = _json_or_none(text) if status == 200 else None
        modifiers = modifier_body if isinstance(modifier_body, list) else []
        mod_by_code = {
            str(item.get("code")): item
            for item in modifiers
            if isinstance(item, dict)
        }
        check(
            "C02 eight seeded active modifiers",
            set(mod_by_code) == set(SEEDED_MODIFIER_CODES),
            f"codes={sorted(mod_by_code)}",
        )
        delivery = mod_by_code.get("delivery") or {}
        check(
            "C02 delivery allowedValues",
            delivery.get("allowedValues") == ["onNet", "offNet", "partner", "external"],
            f"allowedValues={delivery.get('allowedValues')!r}",
        )
        quantity = mod_by_code.get("quantitySeat") or {}
        check(
            "C02 quantitySeat integer 1..10000 with no allowedValues",
            quantity.get("valueType") == "integer"
            and quantity.get("minimum") == 1
            and quantity.get("maximum") == 10000
            and "allowedValues" not in quantity,
            _short(quantity),
        )

        # ------------------------------------------------ C03 declaration create
        print("\nC03 product specification with a valid declaration:")
        spec_body = {
            "name": f"Smoke Product Spec {run}",
            "description": "operator smoke for add-archetype-registry (task 10.2)",
            "archetype": "managed-hardware-service",
            "modifiers": [dict(item) for item in MANAGED_DECLARATION],
        }
        status, text, headers = http(
            "POST",
            f"{pc_api}/productSpecification",
            token=admin_token,
            body=spec_body,
            headers={"Idempotency-Key": f"smoke-decl-{uuid.uuid4()}"},
        )
        declaration_create_status = status
        spec = _json_or_none(text) if status == 201 else None
        spec_id = str(spec.get("id", "")) if isinstance(spec, dict) else ""
        check(
            "C03 create product specification with a valid declaration -> 201 (not 503)",
            status == 201 and bool(spec_id),
            f"status={status} body={_short(text)}",
        )
        spec_archetype = spec.get("archetype") if isinstance(spec, dict) else None
        spec_modifiers = spec.get("modifiers") if isinstance(spec, dict) else None
        check(
            "C03 response carries the archetype and eight modifiers",
            isinstance(spec, dict)
            and spec_archetype == "managed-hardware-service"
            and isinstance(spec_modifiers, list)
            and len(spec_modifiers) == 8,
            f"archetype={spec_archetype!r} modifiers={len(spec_modifiers or [])}",
        )

        # ------------------------------------------------ C04 freshly published pattern
        print("\nC04 freshly published pattern:")
        cfs_body = {
            "name": f"Smoke Registry CFS {run}",
            "description": "operator smoke for add-archetype-registry (task 10.2)",
            "serviceRole": "CFS",
            "characteristics": [
                {
                    "name": "bandwidthMbps",
                    "valueType": "integer",
                    "required": True,
                    "constraints": {"minValue": 10, "maxValue": 1000},
                }
            ],
        }
        status, text, _ = http(
            "POST",
            f"{sc_api}/serviceSpecification",
            token=sd_token,
            body=cfs_body,
            headers={"Idempotency-Key": f"smoke-cfs-{uuid.uuid4()}"},
        )
        cfs = _json_or_none(text) if status == 201 else None
        cfs_id = str(cfs.get("id", "")) if isinstance(cfs, dict) else ""
        check(
            "C04 create CFS service specification -> 201",
            status == 201 and bool(cfs_id),
            f"status={status} body={_short(text)}",
        )
        if cfs_id:
            for target in ("test", "active"):
                status, text, _ = http(
                    "PATCH",
                    f"{sc_api}/serviceSpecification/{cfs_id}",
                    token=sd_token,
                    body={"lifecycleStatus": target},
                    headers={"Content-Type": "application/merge-patch+json"},
                )
                check(
                    f"C04 CFS lifecycle -> {target}",
                    status == 200,
                    f"status={status} body={_short(text)}",
                )
            status, text, _ = http(
                "POST",
                f"{sc_api}/fulfillmentPattern",
                token=sd_token,
                body={
                    "name": f"smoke-registry-pattern-{run}",
                    "serviceSpecification": {"id": cfs_id},
                    "dslVersion": "1.0",
                    "steps": [dict(step) for step in SMOKE_PATTERN_STEPS],
                },
                headers={"Idempotency-Key": f"smoke-pattern-{uuid.uuid4()}"},
            )
            pattern = _json_or_none(text) if status == 201 else None
            pattern_id = str(pattern.get("id", "")) if isinstance(pattern, dict) else ""
            check(
                "C04 create fulfillment pattern (draft) -> 201",
                status == 201 and bool(pattern_id),
                f"status={status} body={_short(text)}",
            )
        if pattern_id:
            status, text, _ = http(
                "PATCH",
                f"{sc_api}/fulfillmentPattern/{pattern_id}",
                token=sd_token,
                body={"lifecycleStatus": "test"},
                headers={"Content-Type": "application/merge-patch+json"},
            )
            check(
                "C04 pattern draft -> test",
                status == 200,
                f"status={status} body={_short(text)}",
            )
            status, text, _ = http(
                "POST",
                f"{sc_api}/fulfillmentPattern/{pattern_id}/dryRun",
                token=sd_token,
                body={
                    "sampleOrderItem": {
                        "productSpecificationVersionId": str(uuid.uuid4()),
                        "characteristics": {"bandwidthMbps": 500},
                        "sites": [{"id": "site-a"}],
                    }
                },
            )
            check(
                "C04 pattern dry-run -> 200",
                status == 200,
                f"status={status} body={_short(text)}",
            )
            status, text, _ = http(
                "PATCH",
                f"{sc_api}/fulfillmentPattern/{pattern_id}",
                token=sd_token,
                body={"lifecycleStatus": "published"},
                headers={"Content-Type": "application/merge-patch+json"},
            )
            check(
                "C04 pattern test -> published",
                status == 200,
                f"status={status} body={_short(text)}",
            )

        # ------------------------------------------------ C05 archetype create
        print("\nC05 create archetype for the freshly published pattern:")
        if pattern_id:
            archetype_body = {
                "code": f"smoke-archetype-{run}",
                "name": f"Smoke Archetype {run}",
                "description": "operator smoke for add-archetype-registry (task 10.2)",
                "pattern": {"id": pattern_id},
                "ponrMilestone": "Delivery confirmed",
                "applicableModifiers": ["billingModel"],
            }
            status, text, headers = http(
                "POST",
                f"{sc_api}/archetype",
                token=sd_token,
                body=archetype_body,
                headers={"Idempotency-Key": f"smoke-archetype-{uuid.uuid4()}"},
            )
            archetype_create_status = status
            created = _json_or_none(text) if status == 201 else None
            archetype_id = str(created.get("id", "")) if isinstance(created, dict) else ""
            check(
                "C05 create archetype for freshly published pattern -> 201",
                status == 201 and bool(archetype_id),
                f"status={status} body={_short(text)}",
            )
            location = _header(headers, "Location")
            check(
                "C05 201 carries Location header",
                bool(location),
                f"Location={location!r}",
            )
        else:
            check(
                "C05 create archetype for freshly published pattern -> 201",
                False,
                "freshly published pattern setup failed",
            )
            check("C05 201 carries Location header", False, "freshly published pattern setup failed")

        # ------------------------------------------------ C06 resolution
        print("\nC06 resolve the created product specification version:")
        if spec_id:
            status, text, _ = http(
                "GET",
                f"{sc_api}/archetypeResolution?productSpecificationVersionId="
                + urllib.parse.quote(spec_id, safe=""),
                token=sd_token,
            )
            resolved = _json_or_none(text) if status == 200 else None
            check(
                "C06 GET /archetypeResolution -> 200",
                status == 200,
                f"status={status} body={_short(text)}",
            )
            resolved_pattern = (
                resolved.get("resolvedPattern") if isinstance(resolved, dict) else None
            )
            ponr = resolved.get("ponrMilestone") if isinstance(resolved, dict) else None
            container = resolved.get("archetype") if isinstance(resolved, dict) else None
            resolved_ok = (
                isinstance(resolved_pattern, dict)
                and bool(resolved_pattern.get("id"))
                and resolved_pattern.get("lifecycleStatus") == "published"
                and isinstance(ponr, dict)
                and ponr.get("name") == "Service activated"
                and ponr.get("stepId") == "service-activated"
                and isinstance(container, dict)
                and container.get("code") == "managed-hardware-service"
            )
            check(
                "C06 resolved published pattern + PONR name/stepId (Service activated / service-activated)",
                resolved_ok,
                f"pattern={_short(resolved_pattern)} ponr={_short(ponr)}",
            )
        else:
            check("C06 GET /archetypeResolution -> 200", False, "no created product specification id")
            check(
                "C06 resolved published pattern + PONR name/stepId (Service activated / service-activated)",
                False,
                "no created product specification id",
            )

        # ------------------------------------------------ C07 retire
        print("\nC07 retire the non-referenced created archetype:")
        if archetype_id:
            status, text, _ = http(
                "PATCH",
                f"{sc_api}/archetype/{archetype_id}",
                token=sd_token,
                body={"status": "retired"},
                headers={"Content-Type": "application/merge-patch+json"},
            )
            retired = _json_or_none(text) if status == 200 else None
            check(
                "C07 retire non-referenced archetype -> 200 status=retired",
                status == 200
                and isinstance(retired, dict)
                and retired.get("status") == "retired",
                f"status={status} body={_short(text)}",
            )
        else:
            check(
                "C07 retire non-referenced archetype -> 200 status=retired",
                False,
                "no created archetype id",
            )

        # ------------------------------------------------ C08 role matrix
        print("\nC08 role matrix (catalogManager 403 on archetype create, serviceDesigner 201):")
        cm_status = None
        if pattern_id:
            cm_attempt = {
                "code": f"smoke-cm-{run}",
                "name": "Smoke catalogManager attempt",
                "pattern": {"id": pattern_id},
                "ponrMilestone": "Delivery confirmed",
                "applicableModifiers": ["billingModel"],
            }
            cm_status, cm_text, _ = http(
                "POST",
                f"{sc_api}/archetype",
                token=cm_token,
                body=cm_attempt,
                headers={"Idempotency-Key": f"smoke-cm-{uuid.uuid4()}"},
            )
            check(
                "C08 catalogManager-only caller 403 on archetype create",
                cm_status == 403,
                f"status={cm_status} body={_short(cm_text)}",
            )
        else:
            check(
                "C08 catalogManager-only caller 403 on archetype create",
                False,
                "freshly published pattern setup failed",
            )
        check(
            "C08 serviceDesigner archetype create was 201",
            archetype_create_status == 201,
            f"status={archetype_create_status}",
        )

        # ------------------------------------------------ C09 DELETE route
        print("\nC09 DELETE route (no delete operation):")
        if archetype_id:
            status, text, _ = http(
                "DELETE", f"{sc_api}/archetype/{archetype_id}", token=sd_token
            )
            error = _json_or_none(text)
            check(
                "C09 DELETE /archetype/{id} -> TMF 404",
                status == 404
                and isinstance(error, dict)
                and bool(error.get("code"))
                and bool(error.get("reason")),
                f"status={status} body={_short(text)}",
            )
        else:
            check("C09 DELETE /archetype/{id} -> TMF 404", False, "no archetype id")
        modifier_id = str((mod_by_code.get("install") or {}).get("id", ""))
        if modifier_id:
            status, text, _ = http(
                "DELETE", f"{sc_api}/modifier/{modifier_id}", token=sd_token
            )
            error = _json_or_none(text)
            check(
                "C09 DELETE /modifier/{id} -> TMF 404",
                status == 404
                and isinstance(error, dict)
                and bool(error.get("code"))
                and bool(error.get("reason")),
                f"status={status} body={_short(text)}",
            )
        else:
            check("C09 DELETE /modifier/{id} -> TMF 404", False, "no seeded install modifier id")

        # ------------------------------------------------ C10 unauthenticated
        print("\nC10 unauthenticated 401:")
        status, text, _ = http(
            "GET", f"{sc_api}/archetype?status=active&limit=1"
        )
        error = _json_or_none(text)
        check(
            "C10 unauthenticated GET /archetype -> TMF 401",
            status == 401
            and isinstance(error, dict)
            and bool(error.get("code"))
            and bool(error.get("reason")),
            f"status={status} body={_short(text)}",
        )
        status, text, _ = http(
            "POST",
            f"{sc_api}/archetype",
            body={
                "code": f"smoke-unauth-{run}",
                "name": "Unauthenticated",
                "pattern": {"id": pattern_id or str(uuid.uuid4())},
                "ponrMilestone": "Delivery confirmed",
                "applicableModifiers": ["billingModel"],
            },
            headers={"Idempotency-Key": f"smoke-unauth-{uuid.uuid4()}"},
        )
        error = _json_or_none(text)
        check(
            "C10 unauthenticated POST /archetype -> TMF 401",
            status == 401
            and isinstance(error, dict)
            and bool(error.get("code"))
            and bool(error.get("reason")),
            f"status={status} body={_short(text)}",
        )

        # ------------------------------------------------ C11 policy
        print("\nC11 manageArchetypeRegistry policy:")
        vp = boto3.client("verifiedpermissions", region_name=REGION)
        policy_present = False
        statement = ""
        policy_detail = ""
        try:
            items: list[dict[str, Any]] = []
            next_token = None
            while True:
                kwargs: dict[str, Any] = {
                    "policyStoreId": policy_store_id,
                    "maxResults": 100,
                }
                if next_token:
                    kwargs["nextToken"] = next_token
                response = vp.list_policies(**kwargs)
                items.extend(response.get("policies", []))
                next_token = response.get("nextToken")
                if not next_token:
                    break
            matching = [
                item
                for item in items
                if POLICY_NAME_MARKER in str(item.get("name", ""))
            ]
            if matching:
                policy_present = True
                detail = vp.get_policy(
                    policyStoreId=policy_store_id,
                    policyId=str(matching[0]["policyId"]),
                )
                statement = str(
                    ((detail.get("definition") or {}).get("static") or {}).get(
                        "statement", ""
                    )
                )
                policy_detail = _short(statement)
        except Exception as exc:  # noqa: BLE001 - surfaced as a failing check
            policy_detail = _short(exc)
        check(
            "C11 name/serviceCatalogManageArchetypeRegistry policy present in the policy store",
            policy_present,
            policy_detail if not policy_present else "",
        )
        policy_ok = (
            policy_present
            and "manageArchetypeRegistry" in statement
            and "principal is User" in statement
            and "admin" in statement
            and "serviceDesigner" in statement
            and "forbid" not in statement.lower()
        )
        check(
            "C11 policy permits manageArchetypeRegistry for admin or serviceDesigner Users only",
            policy_ok,
            policy_detail,
        )

        # ------------------------------------------------ C12 SSM parameter
        print("\nC12 SSM parameter resolve:")
        parameter_name = f"/galaxy/{ENV}/service-catalog/api-endpoint"
        expected_endpoint = sc_endpoint + SERVICE_CATALOG_API_BASE
        ssm_ok = False
        ssm_detail = ""
        try:
            ssm = boto3.client("ssm", region_name=REGION)
            response = ssm.get_parameter(Name=parameter_name)
            parameter = response.get("Parameter") or {}
            value = str(parameter.get("Value", ""))
            parameter_type = str(parameter.get("Type", ""))
            ssm_ok = parameter_type == "String" and value.rstrip("/") == expected_endpoint.rstrip("/")
            ssm_detail = (
                f"type={parameter_type} "
                f"matches_deployed_endpoint={value.rstrip('/') == expected_endpoint.rstrip('/')}"
            )
        except Exception as exc:  # noqa: BLE001 - surfaced as a failing check
            ssm_detail = _short(exc)
        check(
            f"C12 SSM parameter {parameter_name} resolves to the deployed service-catalog endpoint (String)",
            ssm_ok,
            ssm_detail,
        )
        check(
            "C12 declaration create was 201 (SSM endpoint resolve through product-catalog, not 503)",
            declaration_create_status == 201,
            f"declaration_create_status={declaration_create_status}",
        )
    except Exception as exc:  # noqa: BLE001 - surfaced as an operator failure
        check("smoke run completed without an unexpected error", False, _short(exc))
    finally:
        # Best-effort teardown: draft spec and the throwaway Cognito users.
        if spec_id:
            try:
                http(
                    "DELETE",
                    f"{pc_api}/productSpecification/{spec_id}",
                    token=admin_token,
                )
            except Exception:  # noqa: BLE001 - best-effort cleanup only
                pass
        if sd_created:
            delete_role_user(cognito, pool_id, sd_username)
        if cm_created:
            delete_role_user(cognito, pool_id, cm_username)

    print("\n" + "=" * 60)
    if FAILURES:
        print(f"SMOKE FAIL — {len(FAILURES)} check(s) failed: {FAILURES}")
        return 1
    print(f"SMOKE PASS — all {PASSED} checks green (task 10.2 smoke gate)")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))

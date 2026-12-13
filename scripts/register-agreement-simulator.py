#!/usr/bin/env python3
"""Register the agreement system (the CPQ simulator's TMF651 surface) in the
integration-hub system registry.

add-intake-routing-and-agreement › Migration Plan step 5 + task 7.4: the
product-ordering agreement client resolves the agreement system as the single
registry entry ``agreement-system`` (``GALAXY_AGREEMENT_SYSTEM_ID``) and reads
TMF651 Agreements through the hub ``/invoke`` seam (operation ``getAgreement``,
path-parameter substitution, completion ``sync``); with the registry empty
after deploy, every agreement-path order would fail ``503
AgreementSystemUnavailable`` (the m-0380 lesson — the registration is a
deploy-plan step, not an afterthought). This script closes that gap
**idempotently** against the live dev hub via the hub management API (the same
path Studio uses), following the ``register-nrm-simulator.py`` /
``register-inventory-simulator.py`` precedent.

Why the management API (and not a direct DSQL write): the management path runs
the save-time validation (SSRF guard, hub-managed secret-namespace check,
operation/auth/callback conditional requirements) and writes the immutable
``hub_system_version`` audit row in the same OCC transaction (design › D6). A
hand-written DSQL insert would bypass both.

What it ensures (each step idempotent — re-running is a no-op):

1. **The registry-namespace API-key secret.** The entry's ``auth.secretArn``
   must live in the hub-managed namespace ``galaxy/dev/integration-hub/
   registry/agreement-system/`` (SR-02 — the hub's ``GetSecretValue`` IAM grant
   is prefix-scoped to it). The CPQ simulator stack creates the simulator's own
   ``galaxy/dev/cpq-simulator/api-key`` (the agreement surface's ``X-Api-Key``
   value); this script mirrors that key value into
   ``galaxy/dev/integration-hub/registry/agreement-system/api-key`` so the hub
   and the simulator agree on ``X-Api-Key`` (design › Security and IAM — D15).
2. **The registry-namespace callback HMAC secret.** The contract requires a
   ``callback`` block on every entry and ``hmac-sha256`` verification requires
   a ``secretArn`` in the hub-managed namespace. The agreement read is
   synchronous (no callback is ever delivered — the design's "precedent shape;
   unused for sync read"), so the secret is created with a generated value and
   is never used.
3. **The registry entry** ``agreement-system`` (design › Integration): kind
   ``agreement``, mode ``simulator``, the CPQ simulator's API endpoint as
   ``baseUrl``, api-key auth (``X-Api-Key``), the webhook callback shape, and
   ONE operation ``getAgreement`` (``GET
   /tmf-api/agreementManagement/v5/agreement/{id}``, completion ``sync``,
   ``pathParams: {id: agreementId}``). **No mappings** (design › Integration:
   the payload ``{agreementId}`` is consumed by path-param substitution — a GET
   has no body — and the raw TMF651 response is returned as ``data``; the
   agreement client parses it).

Repointing to a live agreement system needs NO deploy: PATCH the entry's
``baseUrl`` + ``mode: live`` (and swap the secret to the live credential) —
the registry entry is runtime configuration (design › Migration Plan step 5).

No secret VALUE is ever printed: the script reads the simulator's key only to
mirror it (the value goes straight from ``get_secret_value`` into
``create_secret``) and logs only names/ARNs/status codes.

Config is read from the **live** CloudFormation stack outputs (not a possibly
stale ``cdk-outputs.dev.json``): Galaxy-dev-Identity (the web client id for the
admin sign-in), Galaxy-dev-IntegrationHub (the management API base), and
Galaxy-dev-CpqSimulator (the simulator ``baseUrl``).

Usage::

    AWS_PROFILE=aws-toolkit python3 scripts/register-agreement-simulator.py [--dry-run]

Exit 0 on success (entry present and returned by the ``kind=agreement`` filter,
created or already live). Non-zero on any failure (missing stack/secret,
sign-in failure, a non-201/200 create, or the filter check).
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
import uuid

REGION = os.environ.get("AWS_DEFAULT_REGION", "us-east-2")
MGMT_API_BASE = "/tmf-api/integrationHubManagement/v5"
ADMIN_USERNAME = "galaxy-admin"
ADMIN_PASSWORD_SECRET = "galaxy/dev/identity/admin-user-password"

SYSTEM_ID = "agreement-system"
SYSTEM_NAME = "Agreement System (CPQ Simulator)"

#: The simulator's own API-key secret (created by Galaxy-dev-CpqSimulator) and
#: the two hub-managed registry-namespace secrets the entry references.
SIM_API_KEY_SECRET = "galaxy/dev/cpq-simulator/api-key"
REGISTRY_API_KEY_SECRET = "galaxy/dev/integration-hub/registry/agreement-system/api-key"
REGISTRY_CALLBACK_SECRET = (
    "galaxy/dev/integration-hub/registry/agreement-system/callback-hmac"
)


def _cfn(region: str):
    import boto3

    return boto3.client("cloudformation", region_name=region)


def stack_outputs(cfn, stack_name: str) -> dict[str, str]:
    """The stack's Outputs as a {key: value} dict ({} when absent)."""
    try:
        resp = cfn.describe_stacks(StackName=stack_name)
    except Exception:  # noqa: BLE001 - a missing stack is a clean "not found"
        return {}
    stacks = resp.get("Stacks", [])
    if not stacks:
        return {}
    return {o["OutputKey"]: o["OutputValue"] for o in stacks[0].get("Outputs", [])}


def admin_access_token(region: str, client_id: str) -> str:
    """A USER_PASSWORD_AUTH access token for the admin user (as the suites do)."""
    import boto3

    sm = boto3.client("secretsmanager", region_name=region)
    # The admin password secret stores the password as a plain string (the
    # test harness reads it the same way: ``str(SecretString)``).
    password = str(sm.get_secret_value(SecretId=ADMIN_PASSWORD_SECRET)["SecretString"])
    idp = boto3.client("cognito-idp", region_name=region)
    resp = idp.initiate_auth(
        ClientId=client_id,
        AuthFlow="USER_PASSWORD_AUTH",
        AuthParameters={"USERNAME": ADMIN_USERNAME, "PASSWORD": password},
    )
    token = resp.get("AuthenticationResult", {}).get("AccessToken")
    if not token:
        raise SystemExit(f"admin sign-in returned no AccessToken: {resp}")
    return str(token)


def secret_arn(region: str, name: str) -> str | None:
    """The secret's ARN, or None when the secret does not exist yet."""
    import boto3

    sm = boto3.client("secretsmanager", region_name=region)
    try:
        resp = sm.describe_secret(SecretId=name)
    except sm.exceptions.ResourceNotFoundException:
        return None
    # The ARN key is ``Arn`` in most botocore shapes but ``ARN`` in others;
    # accept either.
    arn = resp.get("Arn") or resp.get("ARN")
    if not arn:
        raise SystemExit(f"describe_secret({name}) returned no ARN: {sorted(resp)}")
    return str(arn)


def ensure_registry_api_key(region: str, dry_run: bool = False) -> str:
    """The registry-namespace API-key secret's ARN, mirroring the simulator's.

    Creates ``galaxy/dev/integration-hub/registry/agreement-system/api-key``
    with the simulator's own ``galaxy/dev/cpq-simulator/api-key`` value when
    absent (design › Security and IAM — D15: the key is mirrored into the
    hub-managed namespace so the hub's prefix-scoped GetSecretValue grant can
    read it, and the simulator verifies ``X-Api-Key`` against its own copy).
    Returns the ARN; raises when the simulator's source secret is missing (the
    stack has not deployed). The value is NEVER printed.
    """
    import boto3

    sm = boto3.client("secretsmanager", region_name=region)
    existing = secret_arn(region, REGISTRY_API_KEY_SECRET)
    if existing is not None:
        return existing
    if dry_run:
        print(
            f"[dry-run] would mirror {SIM_API_KEY_SECRET} -> "
            f"{REGISTRY_API_KEY_SECRET}"
        )
        return "<dry-run:registry-api-key-arn>"
    try:
        value = str(sm.get_secret_value(SecretId=SIM_API_KEY_SECRET)["SecretString"])
    except sm.exceptions.ResourceNotFoundException as exc:
        raise SystemExit(
            f"simulator API-key secret {SIM_API_KEY_SECRET} does not exist — "
            "is Galaxy-dev-CpqSimulator deployed?"
        ) from exc
    arn = sm.create_secret(
        Name=REGISTRY_API_KEY_SECRET,
        Description=(
            "Hub-managed registry copy of the CPQ simulator agreement-surface "
            "API key (mirrored from galaxy/dev/cpq-simulator/api-key) — the hub "
            "reads it to authenticate X-Api-Key on the agreement read "
            "(add-intake-routing-and-agreement)."
        ),
        SecretString=value,
    )["ARN"]
    print(f"[create] mirrored {SIM_API_KEY_SECRET} -> {REGISTRY_API_KEY_SECRET}")
    return str(arn)


def ensure_registry_callback_secret(region: str, dry_run: bool = False) -> str:
    """The registry-namespace callback HMAC secret's ARN (generated value).

    The contract requires a ``callback`` block on every registry entry and
    ``hmac-sha256`` verification requires a ``secretArn`` in the hub-managed
    namespace. The agreement read is synchronous — no callback is ever
    delivered — so the secret is created with a generated value and is never
    used (design › Integration: "the precedent's shape; unused for a sync
    read"). Returns the ARN; the value is NEVER printed.
    """
    import boto3

    sm = boto3.client("secretsmanager", region_name=region)
    existing = secret_arn(region, REGISTRY_CALLBACK_SECRET)
    if existing is not None:
        return existing
    if dry_run:
        print(f"[dry-run] would create {REGISTRY_CALLBACK_SECRET}")
        return "<dry-run:registry-callback-arn>"
    # Generate the placeholder value client-side (secrets module, letters +
    # digits only — no JSON-escaping concerns). The value goes straight into
    # create_secret and is NEVER printed. (boto3's GenerateSecretString form
    # is not accepted by every botocore version — deploy-run lesson, see the
    # handoff.)
    import secrets
    import string

    alphabet = string.ascii_letters + string.digits
    value = "".join(secrets.choice(alphabet) for _ in range(64))
    arn = sm.create_secret(
        Name=REGISTRY_CALLBACK_SECRET,
        Description=(
            "Hub-managed registry callback HMAC secret (agreement-system) — "
            "contract-required shape, unused: the agreement read is "
            "synchronous (add-intake-routing-and-agreement)."
        ),
        SecretString=value,
    )["ARN"]
    print(f"[create] {REGISTRY_CALLBACK_SECRET} (generated placeholder)")
    return str(arn)


def entry_for(base_url: str, api_key_arn: str, callback_arn: str) -> dict[str, object]:
    """The registry entry body for the agreement system (management API shape).

    ONE operation ``getAgreement``: ``GET
    /tmf-api/agreementManagement/v5/agreement/{id}`` with completion ``sync``
    and ``pathParams: {id: agreementId}`` (ADR-0018 invoke path-parameter
    substitution — the hub resolves ``{id}`` from the payload's ``agreementId``
    field, URL-encodes it and substitutes BEFORE the SSRF guard). No mappings:
    the payload ``{agreementId}`` is consumed by the substitution (a GET has no
    body) and the raw TMF651 Agreement response is returned as ``data`` (the
    product-ordering agreement client parses it — design › Integration).
    """
    return {
        "id": SYSTEM_ID,
        "name": SYSTEM_NAME,
        "description": (
            "Galaxy agreement system — the CPQ simulator stands in with a TMF651 "
            "agreement surface (read-by-id + paginated collection); the "
            "agreement path reads it at order intake through the hub /invoke "
            "seam. Repointable to a live system with no deploy (baseUrl + mode) "
            "(add-intake-routing-and-agreement)."
        ),
        "kind": "agreement",
        "mode": "simulator",
        "baseUrl": base_url.rstrip("/"),
        "auth": {
            "type": "api-key",
            "headerName": "X-Api-Key",
            "secretArn": api_key_arn,
        },
        "callback": {
            "mode": "webhook",
            "verification": "hmac-sha256",
            "secretArn": callback_arn,
        },
        "timeouts": {"connectMs": 3000, "readMs": 15000},
        # The connector does at most one immediate connection retry — the
        # caller owns the bounded retry policy (design › D13: a retryable hub
        # failure maps to 503 and the intake retry re-invokes; the NRM
        # precedent).
        "retry": {
            "maxAttempts": 1,
            "initialInterval": "PT0S",
            "backoffCoefficient": 1.0,
            "maxInterval": "PT0S",
        },
        "rateLimit": {"requestsPerSecond": 10, "burst": 20},
        "operations": [
            {
                "name": "getAgreement",
                "transport": "rest",
                "method": "GET",
                "path": "/tmf-api/agreementManagement/v5/agreement/{id}",
                "completion": "sync",
                "pathParams": {"id": "agreementId"},
            },
        ],
        # The health probe reads the paginated agreement collection (a 200 with
        # the collection envelope — no side effects).
        "health": {
            "path": "/tmf-api/agreementManagement/v5/agreement",
            "intervalMinutes": 5,
        },
    }


def hub_call(url: str, token: str, method: str, body: dict | None) -> tuple[int, object]:
    """One authenticated call to the hub management API → (status, parsed body)."""
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Authorization", f"Bearer {token}")
    req.add_header("Content-Type", "application/json")
    req.add_header("Idempotency-Key", f"reg-agrsim-{uuid.uuid4().hex[:10]}")
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:  # noqa: S310 - https
            raw = resp.read().decode()
            return resp.status, (json.loads(raw) if raw else None)
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode()
        try:
            return exc.code, json.loads(raw)
        except json.JSONDecodeError:
            return exc.code, raw


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="print the entry that would be created; change nothing",
    )
    args = parser.parse_args()

    cfn = _cfn(REGION)
    identity = stack_outputs(cfn, "Galaxy-dev-Identity")
    hub = stack_outputs(cfn, "Galaxy-dev-IntegrationHub")
    sim = stack_outputs(cfn, "Galaxy-dev-CpqSimulator")

    client_id = identity.get("UserPoolClientId")
    hub_url = hub.get("ApiUrl") or hub.get(
        "ExportsOutputFnGetAttIntegrationHubApi0E25157DApiEndpointBBAF3242"
    )
    base_url = sim.get("ApiEndpoint")
    missing = [
        name
        for name, val in (
            ("Galaxy-dev-Identity/UserPoolClientId", client_id),
            ("Galaxy-dev-IntegrationHub/ApiUrl", hub_url),
            ("Galaxy-dev-CpqSimulator/ApiEndpoint", base_url),
        )
        if not val
    ]
    if missing:
        raise SystemExit(f"missing stack outputs: {missing} — are the stacks deployed?")

    # The two hub-managed registry-namespace secrets the entry references.
    api_key_arn = ensure_registry_api_key(REGION, args.dry_run)
    callback_arn = ensure_registry_callback_secret(REGION, args.dry_run)

    mgmt = f"{str(hub_url).rstrip('/')}{MGMT_API_BASE}"
    token = admin_access_token(REGION, str(client_id))

    status, existing = hub_call(
        f"{mgmt}/integrationSystem/{SYSTEM_ID}", token, "GET", None
    )
    rc = 0
    if status == 200 and isinstance(existing, dict):
        print(f"[skip] {SYSTEM_ID}: already registered (mode={existing.get('mode')})")
    elif status != 404:
        print(
            f"[fail] GET {SYSTEM_ID} returned HTTP {status}: {existing}",
            file=sys.stderr,
        )
        rc = 1
    else:
        entry = entry_for(str(base_url), api_key_arn, callback_arn)
        if args.dry_run:
            print(f"[dry-run] would create {SYSTEM_ID}: {json.dumps(entry, indent=2)}")
        else:
            status, created = hub_call(
                f"{mgmt}/integrationSystem", token, "POST", entry
            )
            if status == 201:
                print(f"[create] {SYSTEM_ID}: registered (HTTP 201)")
            else:
                print(
                    f"[fail] POST {SYSTEM_ID} returned HTTP {status}: {created}",
                    file=sys.stderr,
                )
                rc = 1

    # Verify the entry is readable AND returned by the kind=agreement filter
    # (task 7.4's verify line; the kind is first-class and filterable —
    # contracts/openapi/integration-hub.yaml 1.1.0 SystemKind).
    if not args.dry_run and rc == 0:
        query = urllib.parse.urlencode({"kind": "agreement", "limit": 100})
        status, listing = hub_call(f"{mgmt}/integrationSystem?{query}", token, "GET", None)
        if status != 200 or not isinstance(listing, dict):
            print(
                f"[fail] GET ?kind=agreement returned HTTP {status}: {listing}",
                file=sys.stderr,
            )
            rc = 1
        else:
            ids = {
                str(s.get("id"))
                for s in listing.get("integrationSystem", [])
                if isinstance(s, dict)
            }
            if SYSTEM_ID in ids:
                print(f"[verify] {SYSTEM_ID}: present in the kind=agreement filter")
            else:
                print(
                    f"[fail] {SYSTEM_ID}: not returned by the kind=agreement filter "
                    f"(got {sorted(ids)})",
                    file=sys.stderr,
                )
                rc = 1

    return rc


if __name__ == "__main__":
    raise SystemExit(main())
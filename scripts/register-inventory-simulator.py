#!/usr/bin/env python3
"""Register the inventory simulator(s) in the integration-hub system registry.

add-inventory-sync › Migration Plan step 4 ("register it in the hub registry …
as the source of truth") was not executed at deploy time, so the registry was
empty and every inventory-sync dispatch leg failed with the hub's
``UNKNOWN_SYSTEM`` ("no live registry entry 'inventory-simulator'") — board
m-0380 / TEST-IS-6. This script closes that gap **idempotently** against the
live dev hub via the hub management API (the same path Studio uses): it checks
the registry first and only POSTs an entry that is absent.

Why the management API (and not a direct DSQL write): the management path runs
the save-time validation (SSRF guard, hub-managed secret-namespace check,
operation/auth/callback conditional requirements) and writes the immutable
``hub_system_version`` audit row in the same OCC transaction (design › D6). A
hand-written DSQL insert would bypass both.

The registry entry's ``auth.secretArn`` must live in the hub-managed namespace
``galaxy/dev/integration-hub/registry/<systemId>/`` (SR-02 — the hub's
``GetSecretValue`` IAM grant is prefix-scoped to it). The API-key secret there
mirrors the simulator's own ``galaxy/dev/inventory-simulator/api-key`` so the
hub and the simulator agree on ``X-Api-Key`` (TM-IS-01 split-secret topology).

Config is read from the **live** CloudFormation stack outputs (not a possibly
stale ``cdk-outputs.dev.json``): Galaxy-dev-Identity (the web client id for the
admin sign-in), Galaxy-dev-IntegrationHub (the management API base), and
Galaxy-dev-InventorySimulator (the simulator ``baseUrl``).

Usage::

    AWS_PROFILE=aws-toolkit python3 scripts/register-inventory-simulator.py [--dry-run]

Exit 0 on success (entry present, created or already live). Non-zero on any
failure (missing stack/secret, sign-in failure, a non-201/200 create).
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.request
import uuid

REGION = os.environ.get("AWS_DEFAULT_REGION", "us-east-2")
MGMT_API_BASE = "/tmf-api/integrationHubManagement/v5"
ADMIN_USERNAME = "galaxy-admin"
ADMIN_PASSWORD_SECRET = "galaxy/dev/identity/admin-user-password"

#: The registry systems to ensure. ``inventory-simulator`` is the source of
#: truth the dispatch legs target; ``inventory-simulator-2`` is the second
#: registered system the assignment-switch leg names (design › smoke step 6).
#: Both point at the one deployed simulator (dev has no second instance); the
#: assignment switch only re-points the source-of-truth id, the dispatch target
#: is resolved by the hub from this registry.
SYSTEMS = ("inventory-simulator", "inventory-simulator-2")

API_KEY_SECRET_NAME = "galaxy/dev/integration-hub/registry/{sid}/api-key"
CALLBACK_SECRET_NAME = "galaxy/dev/integration-hub/registry/{sid}/callback-hmac"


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
        return sm.describe_secret(SecretId=name)["Arn"]
    except sm.exceptions.ResourceNotFoundException:
        return None


def entry_for(system_id: str, base_url: str, region: str) -> dict[str, object] | None:
    """The registry entry body for one simulator system (management API shape).

    ``completion: sync`` matches the simulator's default sync completion mode
    (the apply response carries the confirmation), which is what the reject
    leg's operator-retry → ``confirmed`` transition requires. ``externalRefPath
    $.id`` extracts the applied item id from the sync response body.

    Returns None when either hub-managed secret is absent (the system cannot be
    registered until its namespace secrets exist — see the caller).
    """
    api_key = secret_arn(region, API_KEY_SECRET_NAME.format(sid=system_id))
    callback = secret_arn(region, CALLBACK_SECRET_NAME.format(sid=system_id))
    if api_key is None or callback is None:
        return None
    return {
        "id": system_id,
        "name": f"Inventory Simulator ({system_id})",
        "description": (
            "Galaxy inventory simulator (TMF637/638/639 target) — the dev "
            "source of truth for inventory updates (add-inventory-sync)."
        ),
        "kind": "inventory",
        "mode": "simulator",
        "baseUrl": base_url.rstrip("/"),
        "auth": {
            "type": "api-key",
            "headerName": "X-Api-Key",
            "secretArn": api_key,
        },
        "callback": {
            "mode": "webhook",
            "verification": "hmac-sha256",
            "secretArn": callback,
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
                "name": "applyInventoryUpdate",
                "transport": "rest",
                "method": "POST",
                "path": "/tmf-api/productInventory/v4/product",
                "completion": "sync",
                "externalRefPath": "$.id",
            }
        ],
        "health": {"path": "/_sim/inventory/config", "intervalMinutes": 5},
    }


def hub_call(url: str, token: str, method: str, body: dict | None) -> tuple[int, object]:
    """One authenticated call to the hub management API → (status, parsed body)."""
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Authorization", f"Bearer {token}")
    req.add_header("Content-Type", "application/json")
    req.add_header("Idempotency-Key", f"reg-invsim-{uuid.uuid4().hex[:10]}")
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
        help="print the entries that would be created; change nothing",
    )
    args = parser.parse_args()

    cfn = _cfn(REGION)
    identity = stack_outputs(cfn, "Galaxy-dev-Identity")
    hub = stack_outputs(cfn, "Galaxy-dev-IntegrationHub")
    sim = stack_outputs(cfn, "Galaxy-dev-InventorySimulator")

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
            ("Galaxy-dev-InventorySimulator/ApiEndpoint", base_url),
        )
        if not val
    ]
    if missing:
        raise SystemExit(f"missing stack outputs: {missing} — are the stacks deployed?")

    mgmt = f"{hub_url.rstrip('/')}{MGMT_API_BASE}"
    token = admin_access_token(REGION, str(client_id))

    rc = 0
    for sid in SYSTEMS:
        status, existing = hub_call(f"{mgmt}/integrationSystem/{sid}", token, "GET", None)
        if status == 200 and isinstance(existing, dict):
            print(f"[skip] {sid}: already registered (mode={existing.get('mode')})")
            continue
        if status != 404:
            print(f"[fail] GET {sid} returned HTTP {status}: {existing}", file=sys.stderr)
            rc = 1
            continue
        entry = entry_for(sid, str(base_url), REGION)
        if entry is None:
            print(
                f"[skip] {sid}: hub-managed secrets "
                f"({API_KEY_SECRET_NAME.format(sid=sid)} / "
                f"{CALLBACK_SECRET_NAME.format(sid=sid)}) do not exist yet — "
                "create them, then re-run (follow-up; not required by TEST-IS-6)",
                file=sys.stderr,
            )
            continue
        if args.dry_run:
            print(f"[dry-run] would create {sid}: {json.dumps(entry, indent=2)}")
            continue
        status, created = hub_call(f"{mgmt}/integrationSystem", token, "POST", entry)
        if status == 201:
            print(f"[create] {sid}: registered (HTTP 201)")
        else:
            print(f"[fail] POST {sid} returned HTTP {status}: {created}", file=sys.stderr)
            rc = 1
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
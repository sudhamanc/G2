#!/usr/bin/env python3
"""Register the NRM simulator in the integration-hub system registry.

add-nrm-simulator-and-billing-bridge › Migration Plan step 4 + task 10.1: the
billing-bridge resolves its billing system as the single live registry entry of
``kind: billing`` (accept.py ``_resolve_billing_system``); with the registry
empty after deploy, every charge-start would fail ``400
BillingSystemNotRegistered`` (the m-0380 lesson — the registration is a
deploy-plan step, not an afterthought). This script closes that gap
**idempotently** against the live dev hub via the hub management API (the same
path Studio uses), following the ``register-inventory-simulator.py`` precedent.

Why the management API (and not a direct DSQL write): the management path runs
the save-time validation (SSRF guard, hub-managed secret-namespace check,
operation/auth/callback conditional requirements, mapping-ref format) and
writes the immutable ``hub_system_version`` audit row in the same OCC
transaction (design › D6). A hand-written DSQL insert would bypass both.

What it ensures (each step idempotent — re-running is a no-op):

1. **The registry-namespace API-key secret.** The entry's ``auth.secretArn``
   must live in the hub-managed namespace ``galaxy/dev/integration-hub/
   registry/nrm-simulator/`` (SR-02 — the hub's ``GetSecretValue`` IAM grant is
   prefix-scoped to it). The NRM simulator stack creates the simulator's own
   ``galaxy/dev/nrm-simulator/api-key`` and the registry-namespace
   ``…/nrm-simulator/callback-hmac``, but NOT the registry-namespace api-key;
   this script mirrors the simulator's key value into
   ``galaxy/dev/integration-hub/registry/nrm-simulator/api-key`` so the hub and
   the simulator agree on ``X-Api-Key`` (design › §9 "Registry entry auth").
2. **The five JSONata mappings** (design › §4.3, D5a): ``startcharge-req`` /
   ``startcharge-resp`` / ``stopcharge-req`` / ``stopcharge-resp`` /
   ``startcharge-status`` under ``systemId: nrm-simulator``, created **active**
   (the operation refs resolve the active version at call time).
   ``startcharge-status`` is the poll-fallback status mapping (BB-DEV-3 /
   design › D5a): it translates the simulator's vendor ``status`` field to the
   hub's canonical state — without it the poll reads a top-level ``state`` the
   simulator never sends and every poll resolves ``pending``.
3. **The registry entry** ``nrm-simulator`` (design › §4.2): kind ``billing``,
   mode ``simulator``, the two operations (``startCharge`` callback-completion
   with a poll-fallback status path carrying ``responseMapping:
   startcharge-status``; ``stopCharge`` sync) with their mapping refs, the
   api-key auth and the webhook callback. A live entry registered before D5a
   (no ``startCharge.status.responseMapping``) is PATCHed
   (``application/merge-patch+json`` — arrays replaced wholesale, new
   immutable audit version) so the poll fallback resolves.
4. **The simulator's callback wiring** (design › D5a): ``callbackUrl`` set to
   the hub receiver ``${hubApiUrl}/callbacks/nrm-simulator`` via
   ``PUT /_sim/nrm/config`` (merge semantics — a scenario switch never resets
   it; the simulator's url_guard validates the write). Until the simulator's
   callback payload-shape fix lands (backend-developer), a fired callback logs
   a 400 ``MissingExternalRef`` at the receiver and the poll fallback still
   confirms the charge — expected and harmless.

**Design deviations (raised on the board, not silently worked around):** the
design › §4.2/§4.3 mapping refs (``nrm/startCharge-req``) and expressions
(``payload.billingAccount.id``) are not valid against the DELIVERED hub:
mapping refs must be kebab-case (``^[a-z][a-z0-9-]{1,62}[a-z0-9]$``) with the
``<systemId>/`` part equal to the entry id, and mapping expressions evaluate
against the payload/response ROOT (invoke.py passes ``request.payload`` / the
response body directly — test_invoke.py ``{"state": state, …}``). This script
therefore uses bare kebab-case mapping ids and root-form expressions; the
translation intent is unchanged.

Config is read from the **live** CloudFormation stack outputs (not a possibly
stale ``cdk-outputs.dev.json``): Galaxy-dev-Identity (the web client id for the
admin sign-in), Galaxy-dev-IntegrationHub (the management API base), and
Galaxy-dev-NrmSimulator (the simulator ``baseUrl``).

Usage::

    AWS_PROFILE=aws-toolkit python3 scripts/register-nrm-simulator.py [--dry-run]

Exit 0 on success (entry + mappings present, created or already live). Non-zero
on any failure (missing stack/secret, sign-in failure, a non-201/200 create).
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

SYSTEM_ID = "nrm-simulator"
SYSTEM_NAME = "NRM Simulator"

#: The simulator's own API-key secret (created by Galaxy-dev-NrmSimulator) and
#: the two hub-managed registry-namespace secrets the entry references.
SIM_API_KEY_SECRET = "galaxy/dev/nrm-simulator/api-key"
REGISTRY_API_KEY_SECRET = "galaxy/dev/integration-hub/registry/nrm-simulator/api-key"
REGISTRY_CALLBACK_SECRET = (
    "galaxy/dev/integration-hub/registry/nrm-simulator/callback-hmac"
)

#: The five JSONata mappings (design › §4.3 + D5a, root-form — see the module
#: docstring's deviation note). ``(mapping_id, direction, expression)``.
MAPPINGS: tuple[tuple[str, str, str], ...] = (
    (
        "startcharge-req",
        "request",
        '{ "billingAccountId": billingAccount.id, "orderItemRef": orderItemId, '
        '"chargeStartDate": chargeStartDate, "chargeType": "recurring" }',
    ),
    (
        "startcharge-resp",
        "response",
        '{ "chargeId": chargeId, "status": status }',
    ),
    (
        # D5a / BB-DEV-3: the poll-fallback status mapping — evaluated against
        # the raw GET /v1/charges/{id} body, translating the simulator's
        # vendor `status` to the hub's canonical state (a string result IS the
        # state; poll.py). `active`/`stopped` → completed (a stopped charge was
        # confirmed before the stop); `rejected`/`failed` → failed (terminal —
        # the simulator never stores these today; the branch future-proofs a
        # vendor reporting a terminal status in the resource); everything else
        # → pending (non-destructive — the sweeper waits for the next cycle).
        #
        # Deviation from the literal D5a text (raised on the board): the design
        # writes `string(status)`, but jsonata-python (the hub's evaluator)
        # requires the `$` prefix on built-in functions — `string(...)` parses
        # (so the save-time compile check passes) but raises "Attempted to
        # invoke a non-function" at EVALUATION time, which poll.py maps to
        # `pending` forever — the exact BB-DEV-3 symptom. `$string(status)`
        # is semantically identical and evaluates the full D5a value table.
        "startcharge-status",
        "response",
        (
            "( $s := $string(status); "
            "$s = 'active' or $s = 'stopped' ? 'completed' "
            ": $s = 'rejected' or $s = 'failed' ? 'failed' "
            ": 'pending' )"
        ),
    ),
    (
        "stopcharge-req",
        "request",
        '{ "chargeId": externalChargeRef }',
    ),
    (
        "stopcharge-resp",
        "response",
        '{ "chargeId": chargeId, "status": status, "stoppedAt": stoppedAt }',
    ),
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

    Creates ``galaxy/dev/integration-hub/registry/nrm-simulator/api-key`` with
    the simulator's own ``galaxy/dev/nrm-simulator/api-key`` value when absent
    (design › §9 "Registry entry auth": the key is mirrored into the
    hub-managed namespace so the hub's prefix-scoped GetSecretValue grant can
    read it). Returns the ARN; raises when the simulator's source secret is
    missing (the stack has not deployed).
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
            "is Galaxy-dev-NrmSimulator deployed?"
        ) from exc
    arn = sm.create_secret(
        Name=REGISTRY_API_KEY_SECRET,
        Description=(
            "Hub-managed registry copy of the NRM simulator API key "
            "(mirrored from galaxy/dev/nrm-simulator/api-key) — the hub reads "
            "it to authenticate X-Api-Key (add-nrm-simulator-and-billing-bridge)."
        ),
        SecretString=value,
    )["ARN"]
    print(f"[create] mirrored {SIM_API_KEY_SECRET} -> {REGISTRY_API_KEY_SECRET}")
    return str(arn)


def entry_for(base_url: str, api_key_arn: str, callback_arn: str) -> dict[str, object]:
    """The registry entry body for the NRM simulator (management API shape).

    ``startCharge`` is callback-completion (the simulator POSTs the
    confirmation to the hub receiver) with a poll-fallback status path
    (``/v1/charges/{id}``, ``{id}`` → the external charge ref); ``stopCharge``
    is sync (the charge-stop response IS the confirmation). The mapping refs
    are bare kebab-case ids (design deviation — see the module docstring).
    """
    return {
        "id": SYSTEM_ID,
        "name": SYSTEM_NAME,
        "description": (
            "Galaxy NRM simulator (TMF666/TMF678 billing target) — the dev "
            "billing system of record for charge start/stop "
            "(add-nrm-simulator-and-billing-bridge)."
        ),
        "kind": "billing",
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
        # bridge owns the bounded retry policy (design › D6, §2.4 layering).
        "retry": {
            "maxAttempts": 1,
            "initialInterval": "PT0S",
            "backoffCoefficient": 1.0,
            "maxInterval": "PT0S",
        },
        "rateLimit": {"requestsPerSecond": 10, "burst": 20},
        "operations": [
            {
                "name": "startCharge",
                "transport": "rest",
                "method": "POST",
                "path": "/v1/charges",
                "completion": "callback",
                "requestMapping": "startcharge-req",
                "responseMapping": "startcharge-resp",
                "externalRefPath": "$.chargeId",
                "status": {
                    "path": "/v1/charges/{id}",
                    # D5a / BB-DEV-3: the poll fallback MUST map the vendor
                    # `status` field to the canonical state — without it the
                    # hub reads a top-level `state` the simulator never sends
                    # and every poll resolves `pending` (poll.py).
                    "responseMapping": "startcharge-status",
                },
            },
            {
                "name": "stopCharge",
                "transport": "rest",
                "method": "POST",
                "path": "/v1/charge-stops",
                "completion": "sync",
                "requestMapping": "stopcharge-req",
                "responseMapping": "stopcharge-resp",
            },
        ],
        "health": {"path": "/v1/billingAccounts", "intervalMinutes": 5},
    }


def hub_call(
    url: str,
    token: str,
    method: str,
    body: dict | None,
    *,
    content_type: str = "application/json",
) -> tuple[int, object]:
    """One authenticated call to the hub management API → (status, parsed body).

    Also used for the simulator control API (same Bearer admin JWT); the
    ``content_type`` seam exists for the registry PATCH
    (``application/merge-patch+json``).
    """
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Authorization", f"Bearer {token}")
    req.add_header("Content-Type", content_type)
    req.add_header("Idempotency-Key", f"reg-nrmsim-{uuid.uuid4().hex[:10]}")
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


def ensure_mappings(mgmt: str, token: str, dry_run: bool) -> int:
    """Ensure the four mappings exist and are active. Returns an exit code."""
    query = urllib.parse.urlencode({"systemId": SYSTEM_ID, "limit": 100})
    status, listing = hub_call(f"{mgmt}/mapping?{query}", token, "GET", None)
    if status != 200 or not isinstance(listing, dict):
        print(f"[fail] GET /mapping returned HTTP {status}: {listing}", file=sys.stderr)
        return 1
    existing = {
        str(m.get("id")): m for m in listing.get("mapping", []) if isinstance(m, dict)
    }
    rc = 0
    for mapping_id, direction, expression in MAPPINGS:
        current = existing.get(mapping_id)
        if current is not None and current.get("status") == "active":
            if current.get("expression") != expression:
                # Expression drift (e.g. the pre-fix `string(status)` form of
                # startcharge-status, which jsonata-python evaluates as a
                # non-function invocation — poll.py maps the failure to
                # `pending`): create a new version and activate it. The old
                # version stays readable; calls resolve the active one.
                if dry_run:
                    print(
                        f"[dry-run] would revise mapping {mapping_id} "
                        "(expression drift) + activate"
                    )
                    continue
                status, created = hub_call(
                    f"{mgmt}/mapping/{mapping_id}/versions",
                    token,
                    "POST",
                    {
                        "expression": expression,
                        "description": (
                            f"NRM simulator {direction} mapping "
                            "(design › §4.3, D5a) — revised expression."
                        ),
                    },
                )
                if status != 201:
                    print(
                        f"[fail] POST mapping version {mapping_id} returned "
                        f"HTTP {status}: {created}",
                        file=sys.stderr,
                    )
                    rc = 1
                    continue
                status, activated = hub_call(
                    f"{mgmt}/mapping/{mapping_id}/activate", token, "POST", {}
                )
                if status == 200:
                    print(
                        f"[update] mapping {mapping_id}: revised expression "
                        "activated (HTTP 200)"
                    )
                else:
                    print(
                        f"[fail] activate {mapping_id} returned HTTP {status}: "
                        f"{activated}",
                        file=sys.stderr,
                    )
                    rc = 1
                continue
            print(f"[skip] mapping {mapping_id}: already active")
            continue
        if current is not None:
            # Present but not active (e.g. a proposed version) — activate it.
            if dry_run:
                print(f"[dry-run] would activate mapping {mapping_id}")
                continue
            status, activated = hub_call(
                f"{mgmt}/mapping/{mapping_id}/activate", token, "POST", {}
            )
            if status == 200:
                print(f"[activate] mapping {mapping_id}: activated (HTTP 200)")
            else:
                print(
                    f"[fail] activate {mapping_id} returned HTTP {status}: {activated}",
                    file=sys.stderr,
                )
                rc = 1
            continue
        if dry_run:
            print(
                f"[dry-run] would create mapping {mapping_id} "
                f"({direction}): {expression}"
            )
            continue
        status, created = hub_call(
            f"{mgmt}/mapping",
            token,
            "POST",
            {
                "id": mapping_id,
                "systemId": SYSTEM_ID,
                "direction": direction,
                "description": f"NRM simulator {direction} mapping (design › §4.3).",
                "status": "active",
                "expression": expression,
            },
        )
        if status == 201:
            print(f"[create] mapping {mapping_id}: created active (HTTP 201)")
        else:
            print(
                f"[fail] POST mapping {mapping_id} returned HTTP {status}: {created}",
                file=sys.stderr,
            )
            rc = 1
    return rc


def _startcharge_status_mapping(entry: dict) -> object:
    """The live entry's ``startCharge.status.responseMapping`` (None when the
    entry predates D5a — the BB-DEV-3 defect shape)."""
    for op in entry.get("operations", []):
        if isinstance(op, dict) and op.get("name") == "startCharge":
            status_cfg = op.get("status")
            if isinstance(status_cfg, dict):
                return status_cfg.get("responseMapping")
    return None


def ensure_entry_status_mapping(
    mgmt: str,
    token: str,
    base_url: str,
    api_key_arn: str,
    callback_arn: str,
    dry_run: bool,
) -> int:
    """PATCH a live entry that predates D5a so the poll fallback resolves.

    A registry entry created before ``startcharge-status`` existed carries a
    ``startCharge.status`` block with no ``responseMapping`` — every poll then
    reads a top-level ``state`` the simulator never sends and resolves
    ``pending`` forever (BB-DEV-3). The management API's PATCH
    (``application/merge-patch+json``, closed mutable-field allow-list)
    replaces the ``operations`` array wholesale and writes a new immutable
    audit version — no deploy. Idempotent: a no-op once the mapping ref is
    present.
    """
    status, existing = hub_call(
        f"{mgmt}/integrationSystem/{SYSTEM_ID}", token, "GET", None
    )
    if status != 200 or not isinstance(existing, dict):
        # The entry does not exist (fresh deploy) — main() creates it with the
        # mapping already referenced; nothing to patch.
        return 0
    if _startcharge_status_mapping(existing) == "startcharge-status":
        print("[skip] entry operations: startCharge.status.responseMapping present")
        return 0
    desired_ops = entry_for(base_url, api_key_arn, callback_arn)["operations"]
    if dry_run:
        print("[dry-run] would PATCH operations (startCharge.status.responseMapping)")
        return 0
    status, patched = hub_call(
        f"{mgmt}/integrationSystem/{SYSTEM_ID}",
        token,
        "PATCH",
        {"operations": desired_ops},
        content_type="application/merge-patch+json",
    )
    if status == 200:
        print(
            "[update] operations patched: startCharge.status.responseMapping = "
            "startcharge-status (HTTP 200, new version)"
        )
        return 0
    print(
        f"[fail] PATCH {SYSTEM_ID} returned HTTP {status}: {patched}",
        file=sys.stderr,
    )
    return 1


def ensure_simulator_callback_url(
    sim_base_url: str, hub_url: str, token: str, dry_run: bool
) -> int:
    """Wire the simulator's ``callbackUrl`` to the hub receiver (design › D5a).

    ``PUT /_sim/nrm/config`` merges (only the provided keys change — a scenario
    switch never resets it) and the simulator's url_guard validates the write
    at config time. Idempotent: skips when the live config already points at
    the receiver. Until the simulator's callback payload-shape fix lands, a
    fired callback 400s at the receiver (``MissingExternalRef``) and the poll
    fallback confirms — expected and harmless.
    """
    desired = f"{hub_url.rstrip('/')}/callbacks/{SYSTEM_ID}"
    config_url = f"{sim_base_url.rstrip('/')}/_sim/nrm/config"
    status, config = hub_call(config_url, token, "GET", None)
    if status != 200 or not isinstance(config, dict):
        print(
            f"[fail] GET simulator config returned HTTP {status}: {config}",
            file=sys.stderr,
        )
        return 1
    if config.get("callbackUrl") == desired:
        print(f"[skip] simulator callbackUrl: already {desired}")
        return 0
    if dry_run:
        print(f"[dry-run] would PUT simulator config callbackUrl={desired}")
        return 0
    status, updated = hub_call(config_url, token, "PUT", {"callbackUrl": desired})
    if status == 200:
        print(f"[update] simulator callbackUrl -> {desired} (HTTP 200)")
        return 0
    print(
        f"[fail] PUT simulator config returned HTTP {status}: {updated}",
        file=sys.stderr,
    )
    return 1


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="print the entry/mappings that would be created; change nothing",
    )
    args = parser.parse_args()

    cfn = _cfn(REGION)
    identity = stack_outputs(cfn, "Galaxy-dev-Identity")
    hub = stack_outputs(cfn, "Galaxy-dev-IntegrationHub")
    sim = stack_outputs(cfn, "Galaxy-dev-NrmSimulator")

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
            ("Galaxy-dev-NrmSimulator/ApiEndpoint", base_url),
        )
        if not val
    ]
    if missing:
        raise SystemExit(f"missing stack outputs: {missing} — are the stacks deployed?")

    # The two hub-managed registry-namespace secrets the entry references.
    api_key_arn = ensure_registry_api_key(REGION, args.dry_run)
    callback_arn = secret_arn(REGION, REGISTRY_CALLBACK_SECRET)
    if callback_arn is None:
        raise SystemExit(
            f"registry callback secret {REGISTRY_CALLBACK_SECRET} does not exist — "
            "is Galaxy-dev-NrmSimulator deployed?"
        )

    mgmt = f"{str(hub_url).rstrip('/')}{MGMT_API_BASE}"
    token = admin_access_token(REGION, str(client_id))

    # The registry entry FIRST: a mapping POST validates that its systemId is
    # a live entry (400 UnknownReference otherwise), while the entry's
    # operation mapping refs are format-validated at save time and resolved at
    # call time — so the entry can (and must) exist before its mappings.
    rc = 0
    status, existing = hub_call(
        f"{mgmt}/integrationSystem/{SYSTEM_ID}", token, "GET", None
    )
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

    # Then the mappings (the system now exists to reference them).
    rc |= ensure_mappings(mgmt, token, args.dry_run)

    # Then the D5a confirmation-seam fixes (BB-DEV-3): patch a live entry that
    # predates the status mapping, and wire the simulator's callbackUrl to the
    # hub receiver.
    rc |= ensure_entry_status_mapping(
        mgmt, token, str(base_url), api_key_arn, callback_arn, args.dry_run
    )
    rc |= ensure_simulator_callback_url(
        str(base_url), str(hub_url), token, args.dry_run
    )
    return rc


if __name__ == "__main__":
    raise SystemExit(main())

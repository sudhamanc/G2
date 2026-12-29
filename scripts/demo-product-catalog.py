#!/usr/bin/env python3
"""Galaxy product-catalog deploy verification (add-product-catalog task 9.2).

Runs the deploy-stage smoke + security verification against the deployed dev
environment, exactly the checks the Migration Plan (design › Migration Plan
step 3) and the threat model (TM-02 real-Cedar proof, T-20 real-AWS command
check) require:

1.  **Unauthenticated 401** — ``GET /productSpecification`` with no token →
    TMF-shaped 401 (product-catalog spec: "A caller without a token is
    unauthorized").
2.  **catalogManager/admin create → 201 + Location** — the delivered admin
    user (``adminFullAccess`` covers every mutation; the ``catalogManager``
    group is the binding the design asks for, ready for assignment without
    admin). This is also the **real-AWS command check (T-20)**: a create with
    ``Idempotency-Key`` through the deployed stack proves the IAM grants moto
    cannot (the m-0015 lesson).
3.  **Non-role caller → 403** — the PM user (no ``catalogManager``) is denied
    on a mutation (fail-closed Cedar).
4.  **draft → retired jump → 409** — the lifecycle state machine rejects an
    invalid transition (``StateConflict``), state unchanged.
5.  **Duplicate ``Idempotency-Key`` → original result** — the second create
    returns the first's resource id (one specification, not two).
6.  **Real-Cedar proof (TM-02)** — the dedicated product-catalog M2M client
    (ADR-0003) publishing as ``urn:galaxy:product-catalog`` is ACCEPTED (202),
    and the SAME client claiming any other source component (``demo``) is
    rejected 403 fail closed.
7.  **Event leg** — register a hub listener (TMF688 ``POST /hub``, query
    ``component=product-catalog``), walk a fresh spec draft → test → active,
    and poll the listener's delivery queue: exactly one envelope with
    ``subject`` = the version id, ``correlationid`` = the request's,
    ``data.event.productSpecification.lifecycleStatus == "active"``, and
    ``orderid`` absent. (Depends on the EventHub redeploy — Migration Plan
    step 0 — which shipped the m-0044/m-0045/m-0046 fixes.)

Configuration is resolved from CLI flags, then ``infra/cdk-outputs.dev.json``
(``Galaxy-dev-ProductCatalog``: ``ApiEndpoint``;
``Galaxy-dev-ComponentIdentities``: ``PublisherClientIds`` — the dedicated M2M
publisher client id, ADR-0004;
``Galaxy-dev-Identity``: ``UserPoolDomain``, ``UserPoolClientId``;
``Galaxy-dev-EventHub``: ``EventHubApiUrl``). Demo secrets (the seeded users'
passwords and the product-catalog M2M client secret) are read from **Secrets
Manager at run time** and never hard-coded (threat model TM-06).

The API URL is guarded like the smoke test (TM-03): only https endpoints on
``*.execute-api.us-east-2.amazonaws.com`` are accepted; ``--allow-url``
overrides for local testing only.

Dependencies: Python 3.13 standard library only, except ``boto3`` (lazy import
for the AWS-side steps: Cognito sign-in, Secrets Manager, SQS polling). Run
from a uv environment that has boto3, e.g.::

    uv run --with boto3 python scripts/demo-product-catalog.py

Exit codes:
    0 — every check passed
    1 — a check failed (assertion or unexpected HTTP status)
    2 — usage/config error (missing outputs, token refused, bad URL)
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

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


ROOT = Path(__file__).resolve().parent.parent
OUTPUTS_FILE = ROOT / "infra" / "cdk-outputs.dev.json"
CATALOG_STACK = "Galaxy-dev-ProductCatalog"
IDENTITY_STACK = "Galaxy-dev-Identity"
EVENT_HUB_STACK = "Galaxy-dev-EventHub"
#: ADR-0004: the dedicated M2M publisher client id is owned by this stack
#: (``PublisherClientIds`` component→client-id map), not by ProductCatalog.
COMPONENT_IDENTITIES_STACK = "Galaxy-dev-ComponentIdentities"

#: The deployed catalog API base path (contract › servers; TMF620 v5).
API_BASE = "/tmf-api/productCatalogManagement/v5"
#: The hub API base path (TMF688 v4) for the event-leg listener registration.
HUB_API_BASE = "/tmf-api/event/v4"

#: Secrets Manager secret names (read at run time; never hard-coded — TM-06).
ADMIN_PASSWORD_SECRET = "galaxy/dev/identity/admin-user-password"
PM_PASSWORD_SECRET = "galaxy/dev/identity/pm-user-password"
CATALOG_M2M_SECRET = "galaxy/dev/product-catalog/m2m-client-secret"

#: Seeded demo usernames (infra/lib/identity-stack.ts).
ADMIN_USERNAME = "galaxy-admin"
PM_USERNAME = "galaxy-pm"

#: TM-03 URL guard (same policy as scripts/smoke-test.mjs).
ALLOWED_HOST_PATTERN = "execute-api.us-east-2.amazonaws.com"

REQUEST_TIMEOUT_S = 20
EVENT_POLL_TIMEOUT_S = 150
EVENT_POLL_INTERVAL_S = 5

#: How long the event leg waits for a freshly-registered listener's EventBridge
#: rule to activate before publishing the event under test. A new rule only
#: matches events published *after* it activates, and activation is variable and
#: slow in this environment (observed 3–12 min during the 2026-12-05 deploy-fix);
#: events published before activation are never retroactively delivered. So the
#: leg publishes a dedicated probe event (distinct type + subject) repeatedly —
#: once per poll window — until one lands, which proves the rule is active.
#: Delivery itself is instant once the rule is active (observed t+0s).
RULE_PROBE_TIMEOUT_S = 900
RULE_PROBE_POLL_S = 20

#: The event-leg listener's consumer id (unique per run; queue
#: ``galaxy-eventhub-<consumerId>``). Matches ^sqs:([a-z][a-z0-9-]{1,39})$.
LISTENER_CONSUMER_PREFIX = "catalog-verify"


class VerifyError(Exception):
    """A verification check failed (exit 1)."""


class ConfigError(Exception):
    """Usage/config problem (exit 2)."""


# ---------------------------------------------------------------------------
# Config resolution
# ---------------------------------------------------------------------------


def load_outputs() -> dict[str, Any]:
    if not OUTPUTS_FILE.exists():
        raise ConfigError(
            f"outputs file not found: {OUTPUTS_FILE}\n"
            f"Deploy Galaxy-dev-ProductCatalog first."
        )
    try:
        return json.loads(OUTPUTS_FILE.read_text())
    except json.JSONDecodeError as exc:
        raise ConfigError(f"outputs file is not valid JSON: {exc}") from exc


def resolve_catalog_m2m_client_id(
    args: argparse.Namespace,
    identities: dict[str, Any],
) -> str:
    """The product-catalog M2M publisher client id (ADR-0004).

    Resolution order:
    1. ``--m2m-client-id`` flag (explicit override);
    2. the ``Galaxy-dev-ComponentIdentities`` ``PublisherClientIds`` output —
       a JSON component→client-id map; take the ``product-catalog`` entry;
    3. the ``ComponentM2mClientIdList`` output (comma-joined ids) — only when
       the registry has exactly one entry (today: product-catalog).
    """
    if getattr(args, "m2m_client_id", None):
        return str(args.m2m_client_id)
    if not identities:
        raise ConfigError(
            f"outputs file has no '{COMPONENT_IDENTITIES_STACK}' stack — "
            f"deploy it first (ADR-0004 registry)."
        )
    raw_map = identities.get("PublisherClientIds")
    if raw_map:
        try:
            mapping = json.loads(str(raw_map))
        except json.JSONDecodeError as exc:
            raise ConfigError(
                f"PublisherClientIds output is not valid JSON: {exc}"
            ) from exc
        client_id = mapping.get("product-catalog")
        if client_id:
            return str(client_id)
    raw_list = identities.get("ComponentM2mClientIdList")
    if raw_list:
        ids = [i.strip() for i in str(raw_list).split(",") if i.strip()]
        if len(ids) == 1:
            return ids[0]
    raise ConfigError(
        "missing product-catalog M2M client id: pass --m2m-client-id or "
        "deploy Galaxy-dev-ComponentIdentities so the outputs file has "
        "PublisherClientIds."
    )


def resolve_config(args: argparse.Namespace) -> dict[str, str]:
    data = load_outputs()
    catalog = data.get(CATALOG_STACK)
    if not catalog:
        raise ConfigError(f"outputs file has no '{CATALOG_STACK}' stack — deploy it first.")
    identity = data.get(IDENTITY_STACK) or {}
    hub = data.get(EVENT_HUB_STACK) or {}
    identities = data.get(COMPONENT_IDENTITIES_STACK) or {}

    def pick(flag: str, key: str, label: str, source: dict[str, Any]) -> str:
        value = getattr(args, flag, None) or source.get(key)
        if not value:
            raise ConfigError(f"missing {label}: pass --{flag} or deploy so the outputs file has {key}.")
        return str(value)

    api_url = pick("api_url", "ApiEndpoint", "product-catalog API URL", catalog)
    assert_allowed_url(api_url, args.allow_url)
    domain = pick("domain", "UserPoolDomain", "Cognito domain", identity)
    if ".amazoncognito.com" not in domain:
        domain = f"{domain}.auth.{args.region}.amazoncognito.com"
    hub_url = pick("hub_url", "EventHubApiUrl", "event-hub API URL", hub)
    assert_allowed_url(hub_url, args.allow_url)
    return {
        "api_url": api_url.rstrip("/"),
        "hub_url": hub_url.rstrip("/"),
        "catalog_m2m_client_id": resolve_catalog_m2m_client_id(args, identities),
        "web_client_id": pick("web_client_id", "UserPoolClientId", "web client id", identity),
        "domain": domain,
        "region": args.region,
    }


def assert_allowed_url(url: str, allow_url: bool) -> None:
    if allow_url:
        print("  ! URL guard bypassed via --allow-url (local testing only)")
        return
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme != "https":
        raise ConfigError(f"TM-03 URL guard: only https:// URLs are accepted, got '{url}'.")
    host = parsed.hostname or ""
    if not host.endswith("." + ALLOWED_HOST_PATTERN) and host != ALLOWED_HOST_PATTERN:
        raise ConfigError(
            f"TM-03 URL guard: host '{host}' is not an API Gateway endpoint in us-east-2."
        )


# ---------------------------------------------------------------------------
# HTTP helpers (stdlib only)
# ---------------------------------------------------------------------------


def http_request(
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
        raise VerifyError(f"could not reach {url}: {exc.reason}") from exc


def catalog_call(
    cfg: dict[str, str],
    method: str,
    path: str,
    *,
    token: str | None = None,
    body: Any | None = None,
    idempotency_key: str | None = None,
    correlation_id: str | None = None,
    content_type: str = "application/json",
) -> tuple[int, Any, dict[str, str]]:
    url = cfg["api_url"] + path
    headers = {"Accept": "application/json", "X-Correlation-Id": correlation_id or str(uuid.uuid4())}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if idempotency_key:
        headers["Idempotency-Key"] = idempotency_key
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = content_type
    status, resp_headers, raw = http_request(method, url, headers=headers, data=data)
    try:
        parsed: Any = json.loads(raw) if raw else None
    except json.JSONDecodeError:
        parsed = raw.decode(errors="replace")
    return status, parsed, resp_headers


def hub_call(
    cfg: dict[str, str],
    method: str,
    path: str,
    *,
    token: str | None = None,
    body: Any | None = None,
    idempotency_key: str | None = None,
) -> tuple[int, Any, dict[str, str]]:
    url = cfg["hub_url"] + path
    headers = {"Accept": "application/json", "X-Correlation-Id": str(uuid.uuid4())}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if idempotency_key:
        headers["Idempotency-Key"] = idempotency_key
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    status, resp_headers, raw = http_request(method, url, headers=headers, data=data)
    try:
        parsed: Any = json.loads(raw) if raw else None
    except json.JSONDecodeError:
        parsed = raw.decode(errors="replace")
    return status, parsed, resp_headers


def tmf_error_detail(body: Any) -> str:
    if isinstance(body, dict):
        return " ".join(str(p) for p in (body.get("code"), body.get("message"), body.get("reason")) if p)
    return str(body)[:200]


# ---------------------------------------------------------------------------
# Display helpers
# ---------------------------------------------------------------------------


def step(title: str) -> None:
    print(f"\n▶ {title}")


def ok(message: str) -> None:
    print(f"  ✓ {message}")


def fail(message: str) -> None:
    raise VerifyError(message)


# ---------------------------------------------------------------------------
# AWS-side helpers (boto3 lazily imported)
# ---------------------------------------------------------------------------


def _boto(service: str, cfg: dict[str, str]) -> Any:
    try:
        import boto3
    except ImportError as exc:
        raise ConfigError(
            "boto3 is required; run with 'uv run --with boto3 python scripts/demo-product-catalog.py'"
        ) from exc
    return boto3.client(service, region_name=cfg["region"])


def _secret(cfg: dict[str, str], name: str) -> str:
    sm = _boto("secretsmanager", cfg)
    try:
        return str(sm.get_secret_value(SecretId=name)["SecretString"])
    except Exception as exc:
        raise ConfigError(f"could not read {name} from Secrets Manager: {exc}") from exc


def sign_in(cfg: dict[str, str], username: str, password: str) -> str:
    """USER_PASSWORD_AUTH sign-in; return the access token."""
    cog = _boto("cognito-idp", cfg)
    try:
        resp = cog.initiate_auth(
            ClientId=cfg["web_client_id"],
            AuthFlow="USER_PASSWORD_AUTH",
            AuthParameters={"USERNAME": username, "PASSWORD": password},
        )
    except Exception as exc:
        raise ConfigError(f"sign-in as {username} failed: {exc}") from exc
    result = resp.get("AuthenticationResult")
    if not result or not result.get("AccessToken"):
        raise ConfigError(f"sign-in as {username} returned no access token")
    return str(result["AccessToken"])


def get_catalog_m2m_token(cfg: dict[str, str]) -> str:
    """The dedicated product-catalog M2M client's access token (ADR-0003)."""
    secret = _secret(cfg, CATALOG_M2M_SECRET)
    body = urllib.parse.urlencode(
        {
            "grant_type": "client_credentials",
            "client_id": cfg["catalog_m2m_client_id"],
            "client_secret": secret,
        }
    ).encode()
    status, _, raw = http_request(
        "POST",
        f"https://{cfg['domain']}/oauth2/token",
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        data=body,
    )
    if status != 200:
        fail(f"product-catalog M2M client-credentials grant failed (HTTP {status}): {raw.decode(errors='replace')[:200]}")
    token = json.loads(raw).get("access_token")
    if not token:
        fail("M2M token response carried no access_token")
    return str(token)


# ---------------------------------------------------------------------------
# Verification checks
# ---------------------------------------------------------------------------


def check_unauthenticated_401(cfg: dict[str, str]) -> None:
    step("Unauthenticated catalog call — GET /productSpecification with no token (expect TMF 401)")
    status, body, _ = catalog_call(cfg, "GET", f"{API_BASE}/productSpecification")
    if status != 401:
        fail(f"unauthenticated GET returned HTTP {status} — expected 401: {tmf_error_detail(body)}")
    if not isinstance(body, dict) or not body.get("code") or not body.get("reason"):
        fail(f"401 body is not TMF-shaped (non-empty code/reason): {body!r:.200}")
    ok(f"GET /productSpecification without a token → 401: {tmf_error_detail(body)}")


def check_create_and_idempotency(cfg: dict[str, str], admin_token: str) -> str:
    step("catalogManager/admin create → 201 + Location (real-AWS command check, T-20)")
    idem_key = str(uuid.uuid4())
    body = {**ARCHETYPE_DECLARATION, "name": f"Deploy Verify Spec {uuid.uuid4().hex[:8]}", "description": "add-product-catalog 9.2 verification"}
    status, parsed, headers = catalog_call(
        cfg, "POST", f"{API_BASE}/productSpecification", token=admin_token, body=body, idempotency_key=idem_key
    )
    if status != 201:
        fail(f"create returned HTTP {status} — expected 201: {tmf_error_detail(parsed)}")
    location = headers.get("Location") or headers.get("location") or ""
    if not location:
        fail("create response carried no Location header")
    spec_id = str(parsed.get("id", "")) if isinstance(parsed, dict) else ""
    if not spec_id:
        fail(f"create response carried no id: {parsed!r:.200}")
    lifecycle = parsed.get("lifecycleStatus") if isinstance(parsed, dict) else None
    if lifecycle != "draft":
        fail(f"created spec lifecycleStatus={lifecycle!r} — expected 'draft'")
    ok(f"create → 201 + Location (id={spec_id}, lifecycleStatus=draft)")

    step("Duplicate Idempotency-Key → original result (one specification, not two)")
    status2, parsed2, _ = catalog_call(
        cfg, "POST", f"{API_BASE}/productSpecification", token=admin_token, body=body, idempotency_key=idem_key
    )
    if status2 != 201:
        fail(f"duplicate-key create returned HTTP {status2} — expected 201 (original result): {tmf_error_detail(parsed2)}")
    spec_id2 = str(parsed2.get("id", "")) if isinstance(parsed2, dict) else ""
    if spec_id2 != spec_id:
        fail(f"duplicate Idempotency-Key created a SECOND specification ({spec_id2} != {spec_id})")
    ok(f"duplicate Idempotency-Key returned the original result (same id={spec_id2})")
    return spec_id


def check_non_role_403(cfg: dict[str, str], pm_token: str) -> None:
    step("Non-role caller (PM, no catalogManager) → 403 on a mutation")
    status, body, _ = catalog_call(
        cfg,
        "POST",
        f"{API_BASE}/productSpecification",
        token=pm_token,
        body={**ARCHETYPE_DECLARATION, "name": f"PM Denied Spec {uuid.uuid4().hex[:8]}"},
        idempotency_key=str(uuid.uuid4()),
    )
    if status != 403:
        fail(f"PM create returned HTTP {status} — expected 403 (fail-closed Cedar): {tmf_error_detail(body)}")
    ok(f"PM mutation → 403: {tmf_error_detail(body)}")


def check_draft_to_retired_409(cfg: dict[str, str], admin_token: str) -> None:
    step("draft → retired jump → 409 StateConflict (state unchanged)")
    status, parsed, _ = catalog_call(
        cfg,
        "POST",
        f"{API_BASE}/productSpecification",
        token=admin_token,
        body={**ARCHETYPE_DECLARATION, "name": f"Jump Spec {uuid.uuid4().hex[:8]}"},
        idempotency_key=str(uuid.uuid4()),
    )
    if status != 201:
        fail(f"setup create returned HTTP {status} — expected 201: {tmf_error_detail(parsed)}")
    spec_id = str(parsed.get("id", ""))
    status2, body2, _ = catalog_call(
        cfg,
        "PATCH",
        f"{API_BASE}/productSpecification/{spec_id}",
        token=admin_token,
        body={"lifecycleStatus": "retired"},
        content_type="application/merge-patch+json",
    )
    if status2 != 409:
        fail(f"draft→retired PATCH returned HTTP {status2} — expected 409: {tmf_error_detail(body2)}")
    ok(f"draft→retired jump → 409: {tmf_error_detail(body2)}")
    # Confirm the state is unchanged (still draft).
    status3, body3, _ = catalog_call(cfg, "GET", f"{API_BASE}/productSpecification/{spec_id}", token=admin_token)
    if status3 == 200 and isinstance(body3, dict) and body3.get("lifecycleStatus") != "draft":
        fail(f"state changed after the rejected jump: {body3.get('lifecycleStatus')!r}")


def check_cedar_proof(cfg: dict[str, str]) -> None:
    step("Real-Cedar proof (TM-02) — dedicated M2M client bound to product-catalog only")
    token = get_catalog_m2m_token(cfg)
    ok(f"obtained the dedicated product-catalog M2M token (client {cfg['catalog_m2m_client_id']})")

    # Negative: the SAME client claims a source it is NOT bound to (demo) → 403.
    correlation_id = str(uuid.uuid4())
    unbound_envelope = {
        "specversion": "1.0",
        "id": str(uuid.uuid4()),
        "source": "urn:galaxy:demo",
        "type": "galaxy.demo.ProductOrderStateChangeEvent",
        "subject": "cedar-proof-403",
        "datacontenttype": "application/json",
        "correlationid": correlation_id,
        "orderid": "cedar-proof-403",
        "data": {"correlationId": correlation_id, "state": "VERIFY"},
    }
    status, body, _ = hub_call(cfg, "POST", f"{HUB_API_BASE}/publish", token=token, body=unbound_envelope)
    if status != 403:
        fail(
            f"product-catalog client publishing as 'demo' returned HTTP {status} — expected 403 "
            f"(ADR-0003 binding, fail closed): {tmf_error_detail(body)}"
        )
    ok(f"same client claiming source 'demo' → 403: {tmf_error_detail(body)}")

    # Positive: the client publishes as its bound component → accepted (202).
    event_id = str(uuid.uuid4())
    now = datetime.now(timezone.utc).isoformat()
    accepted_envelope = {
        "specversion": "1.0",
        "id": event_id,
        "source": "urn:galaxy:product-catalog",
        "type": "galaxy.product-catalog.ProductSpecificationStateChangeEvent",
        "subject": "cedar-proof-accepted",
        "datacontenttype": "application/json",
        "correlationid": correlation_id,
        "data": {
            "eventId": event_id,
            "eventTime": now,
            "eventType": "ProductSpecificationStateChangeEvent",
            "correlationId": correlation_id,
            "event": {"productSpecification": {"id": "cedar-proof", "lifecycleStatus": "active"}},
        },
    }
    status2, body2, _ = hub_call(cfg, "POST", f"{HUB_API_BASE}/publish", token=token, body=accepted_envelope)
    if status2 != 202:
        fail(
            f"product-catalog client publishing as 'product-catalog' returned HTTP {status2} — "
            f"expected 202 (accepted): {tmf_error_detail(body2)}"
        )
    ok(f"same client publishing as 'product-catalog' → 202 accepted (eventId={event_id})")


def check_event_leg(cfg: dict[str, str], admin_token: str, run_id: str) -> None:
    step("Event leg — activate a test version; a registered listener receives exactly one event")
    # 1. Create a fresh spec (draft) and walk it to test BEFORE the listener is
    #    registered, so the listener only receives the test→active event.
    status, parsed, _ = catalog_call(
        cfg,
        "POST",
        f"{API_BASE}/productSpecification",
        token=admin_token,
        body={**ARCHETYPE_DECLARATION, "name": f"Event Leg Spec {run_id}"},
        idempotency_key=str(uuid.uuid4()),
    )
    if status != 201:
        fail(f"event-leg setup create returned HTTP {status}: {tmf_error_detail(parsed)}")
    spec_id = str(parsed.get("id", ""))
    status, parsed_test, _ = catalog_call(
        cfg, "PATCH", f"{API_BASE}/productSpecification/{spec_id}", token=admin_token,
        body={"lifecycleStatus": "test"}, content_type="application/merge-patch+json",
    )
    if status != 200:
        fail(f"draft→test PATCH returned HTTP {status}: {tmf_error_detail(parsed_test)}")
    ok(f"spec {spec_id} created and moved to 'test' (pre-listener event not captured)")

    # 2. Register the hub listener (query component=product-catalog).
    consumer_id = f"{LISTENER_CONSUMER_PREFIX}-{run_id}"
    queue_name = f"galaxy-eventhub-{consumer_id}"
    status, body, _ = hub_call(
        cfg,
        "POST",
        f"{HUB_API_BASE}/hub",
        token=admin_token,
        body={"callback": f"sqs:{consumer_id}", "query": "component=product-catalog"},
        idempotency_key=str(uuid.uuid4()),
    )
    if status not in (200, 201):
        fail(f"POST /hub returned HTTP {status} — expected 201: {tmf_error_detail(body)}")
    ok(f"listener registered (consumerId={consumer_id}, queue={queue_name})")

    # 2b. Wait for the new EventBridge rule to ACTIVATE before publishing the
    #     event under test. A freshly-created rule only matches events published
    #     *after* it activates, and activation is variable and slow in this
    #     environment (observed 3–12 min); events published before activation are
    #     never retroactively delivered. The event leg's own event would
    #     otherwise be published into that window and silently missed by this
    #     listener — while still matching the *older* listeners' rules and
    #     landing in their queues (observed during the 2026-12-05 deploy-fix).
    #     So publish a dedicated probe event (distinct type and subject, so it is
    #     never confused with the event under test) repeatedly — once per poll
    #     window — until one lands; that proves the rule is active. Delivery is
    #     instant once active, so the first probe published after activation is
    #     the one that lands; earlier probes (published pre-activation) are never
    #     delivered and need no cleanup.
    sqs = _boto("sqs", cfg)
    queue_url = sqs.get_queue_url(QueueName=queue_name)["QueueUrl"]
    m2m_token = get_catalog_m2m_token(cfg)
    probe_deadline = time.monotonic() + RULE_PROBE_TIMEOUT_S
    probe_receipt: str | None = None
    probe_subject = ""
    attempts = 0
    while time.monotonic() < probe_deadline and probe_receipt is None:
        attempts += 1
        probe_subject = f"rule-activation-probe-{run_id}-{attempts}"
        probe_id = str(uuid.uuid4())
        probe_correlation = str(uuid.uuid4())
        probe_envelope = {
            "specversion": "1.0",
            "id": probe_id,
            "source": "urn:galaxy:product-catalog",
            "type": "galaxy.product-catalog.RuleActivationProbeEvent",
            "subject": probe_subject,
            "datacontenttype": "application/json",
            "correlationid": probe_correlation,
            "data": {
                "eventId": probe_id,
                "eventTime": datetime.now(timezone.utc).isoformat(),
                "eventType": "RuleActivationProbeEvent",
                "correlationId": probe_correlation,
                "event": {"probe": True},
            },
        }
        status, body, _ = hub_call(
            cfg, "POST", f"{HUB_API_BASE}/publish", token=m2m_token, body=probe_envelope,
        )
        if status != 202:
            fail(
                f"rule-activation probe publish returned HTTP {status} — expected "
                f"202: {tmf_error_detail(body)}"
            )
        # Poll for THIS probe for one window. If the rule activated, it lands
        # promptly; otherwise publish the next probe (this one was published
        # pre-activation and will never be delivered).
        poll_deadline = time.monotonic() + RULE_PROBE_POLL_S
        while time.monotonic() < poll_deadline and probe_receipt is None:
            resp = sqs.receive_message(
                QueueUrl=queue_url, MaxNumberOfMessages=10, WaitTimeSeconds=5
            )
            for msg in resp.get("Messages", []):
                try:
                    wrapped = json.loads(msg["Body"])
                except (json.JSONDecodeError, KeyError):
                    continue
                # EventBridge wraps the published envelope in a CloudEvents
                # envelope; the original envelope (subject, data, …) is under
                # "detail". Unwrap if present, else use the message as-is.
                env = (
                    wrapped.get("detail")
                    if isinstance(wrapped.get("detail"), dict)
                    else wrapped
                )
                if env.get("subject") == probe_subject:
                    probe_receipt = str(msg["ReceiptHandle"])
                    break
    if probe_receipt is None:
        fail(
            f"rule-activation probe was not delivered to {queue_name} within "
            f"{RULE_PROBE_TIMEOUT_S}s ({attempts} attempts) — the EventBridge rule "
            f"did not activate"
        )
    sqs.delete_message(QueueUrl=queue_url, ReceiptHandle=probe_receipt)
    ok(
        f"EventBridge rule active after {attempts} probe(s) "
        f"(probe {probe_subject} delivered and removed)"
    )

    # 3. Activate (test → active) with a known correlation id. The rule is
    #    confirmed active (step 2b), so this listener receives the event.
    correlation_id = str(uuid.uuid4())
    status, parsed, _ = catalog_call(
        cfg, "PATCH", f"{API_BASE}/productSpecification/{spec_id}", token=admin_token,
        body={"lifecycleStatus": "active"}, content_type="application/merge-patch+json",
        correlation_id=correlation_id,
    )
    if status != 200:
        fail(f"test→active PATCH returned HTTP {status}: {tmf_error_detail(parsed)}")
    ok(f"spec activated (test→active) with X-Correlation-Id={correlation_id}")

    # 4. Poll the delivery queue for the envelope (sqs/queue_url from step 2b).
    deadline = time.monotonic() + EVENT_POLL_TIMEOUT_S
    matching: list[dict[str, Any]] = []
    seen_event_ids: set[str] = set()
    seen_other = 0
    while time.monotonic() < deadline and not matching:
        resp = sqs.receive_message(
            QueueUrl=queue_url, MaxNumberOfMessages=10, WaitTimeSeconds=5
        )
        for msg in resp.get("Messages", []):
            try:
                wrapped = json.loads(msg["Body"])
            except (json.JSONDecodeError, KeyError):
                continue
            # EventBridge wraps the published envelope in a CloudEvents
            # envelope; the original envelope (subject, correlationid, data,
            # orderid) is under "detail". Unwrap if present, else use as-is.
            envelope = (
                wrapped.get("detail")
                if isinstance(wrapped.get("detail"), dict)
                else wrapped
            )
            if envelope.get("subject") == spec_id:
                # Dedupe on the event id: EventBridge delivery is at-least-once,
                # so the same event can arrive more than once. The assertion is
                # that the catalog published ONE event for this transition.
                event_id = str(envelope.get("id"))
                if event_id not in seen_event_ids:
                    seen_event_ids.add(event_id)
                    matching.append(envelope)
                sqs.delete_message(QueueUrl=queue_url, ReceiptHandle=msg["ReceiptHandle"])
            else:
                seen_other += 1
        if not matching:
            elapsed = int(EVENT_POLL_TIMEOUT_S - (deadline - time.monotonic()))
            print(f"    … waiting for the event on {queue_name} ({elapsed}s elapsed)")
            time.sleep(EVENT_POLL_INTERVAL_S)
    if not matching:
        fail(f"no event with subject={spec_id} arrived on {queue_name} within {EVENT_POLL_TIMEOUT_S}s")
    if len(matching) != 1:
        fail(f"expected exactly ONE event with subject={spec_id}, got {len(matching)}")

    envelope = matching[0]
    data = envelope.get("data") or {}
    inner = data.get("event") or {}
    ps = inner.get("productSpecification") or {}
    if envelope.get("correlationid") != correlation_id:
        fail(f"event correlationid={envelope.get('correlationid')!r} != request's {correlation_id!r}")
    if ps.get("lifecycleStatus") != "active":
        fail(f"event lifecycleStatus={ps.get('lifecycleStatus')!r} — expected 'active'")
    if "orderid" in envelope:
        fail("event carries an orderid extension — expected it absent (non-order event)")
    ok(
        f"exactly one event delivered: subject={spec_id}, correlationid matches, "
        f"lifecycleStatus=active, orderid absent"
    )


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="demo-product-catalog.py",
        description="Galaxy product-catalog deploy verification (add-product-catalog task 9.2): "
        "401 / create 201 / 403 / 409 / idempotency / real-Cedar proof / event leg.",
        epilog="Config: CLI flags, else infra/cdk-outputs.dev.json "
        "(Galaxy-dev-ProductCatalog + Galaxy-dev-Identity + Galaxy-dev-EventHub).",
    )
    parser.add_argument("--api-url", help="product-catalog HTTP API URL (else ApiEndpoint output)")
    parser.add_argument("--hub-url", help="event-hub HTTP API URL (else EventHubApiUrl output)")
    parser.add_argument(
        "--m2m-client-id",
        help="product-catalog M2M client id (else the ComponentIdentities "
        "PublisherClientIds output, ADR-0004)",
    )
    parser.add_argument("--web-client-id", help="web client id (else UserPoolClientId output)")
    parser.add_argument("--domain", help="Cognito domain (else UserPoolDomain output)")
    parser.add_argument("--region", default="us-east-2", help="AWS region (default: us-east-2)")
    parser.add_argument("--allow-url", action="store_true", help="bypass the TM-03 URL guard (local testing only)")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    print("Galaxy product-catalog deploy verification (add-product-catalog task 9.2)")
    try:
        cfg = resolve_config(args)
    except ConfigError as exc:
        print(f"\nconfig error: {exc}", file=sys.stderr)
        return 2
    print(f"  catalog API: {cfg['api_url']}")
    print(f"  hub API:     {cfg['hub_url']}")
    print(f"  M2M client:  {cfg['catalog_m2m_client_id']}")

    run_id = uuid.uuid4().hex[:8]

    try:
        # Secrets + sign-in (read at run time; never hard-coded — TM-06).
        admin_token = sign_in(cfg, ADMIN_USERNAME, _secret(cfg, ADMIN_PASSWORD_SECRET))
        pm_token = sign_in(cfg, PM_USERNAME, _secret(cfg, PM_PASSWORD_SECRET))
        ok("signed in as galaxy-admin and galaxy-pm (passwords read from Secrets Manager)")

        check_unauthenticated_401(cfg)
        check_create_and_idempotency(cfg, admin_token)
        check_non_role_403(cfg, pm_token)
        check_draft_to_retired_409(cfg, admin_token)
        check_cedar_proof(cfg)
        check_event_leg(cfg, admin_token, run_id)
    except VerifyError as exc:
        print(f"\n✗ verification failed: {exc}", file=sys.stderr)
        return 1
    except ConfigError as exc:
        print(f"\nconfig error: {exc}", file=sys.stderr)
        return 2
    except (KeyboardInterrupt, EOFError):
        print("\ninterrupted.", file=sys.stderr)
        return 2

    print("\n══ product-catalog deploy verification complete: 401 / 201 / 403 / 409 / "
          "idempotency / real-Cedar proof / event leg ✓")
    return 0


if __name__ == "__main__":
    sys.exit(main())
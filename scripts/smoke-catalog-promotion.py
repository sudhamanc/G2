#!/usr/bin/env python3
"""Task 12.2 dev smoke — add-catalog-effective-dates-and-promotion.

Runs the design › Migration Plan step 3 matrix VERBATIM, per catalog
(product-catalog and service-catalog), against the deployed dev environment:

  1. create with ``validFrom`` future → activation 409 naming the date;
  2. create naming ``prod`` → 403;
  3. promotion create → 201 ``pendingApproval``;
  4. self-approval → 409;
  5. non-admin approval → 403;
  6. approval → 200 ``promoted`` + target version ``active`` + predecessor
     ``retired`` recorded;
  7. a registered listener receives the ``PromotionStateChangeEvent``;
  8. rollback → predecessor ``active``;
  9. the audit collection reads filter/paginate;
 10. ``PATCH``/``DELETE`` on an audit record → 405;
 11. a sweep invocation retires an expired ``active`` version with exactly
     one state-change event.

Configuration is resolved from ``infra/cdk-outputs.dev.json`` exactly like
``tests/integration/test_product_catalog_dev.py``. Secrets (seeded users'
passwords, M2M client secrets) are read from Secrets Manager at run time and
never hard-coded (TM-06). The second platform admin (``galaxy-admin2``) is
created once in the pool (the demo script's setup pattern) with a generated
password kept in memory only.

Exit code: 0 = every check passed for both catalogs; 1 = at least one check
failed; 2 = configuration/usage error.
"""

from __future__ import annotations

import json
import os
import secrets
import string
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tests" / "integration"))  # cognito_auth

OUTPUTS_FILE = ROOT / "infra" / "cdk-outputs.dev.json"
ALLOWED_HOST_SUFFIX = "execute-api.us-east-2.amazonaws.com"  # TM-03 URL guard
REQUEST_TIMEOUT_S = 30

HUB_API_BASE = "/tmf-api/event/v4"

ADMIN_PASSWORD_SECRET = "galaxy/dev/identity/admin-user-password"
PM_PASSWORD_SECRET = "galaxy/dev/identity/pm-user-password"
ADMIN_USERNAME = "galaxy-admin"
PM_USERNAME = "galaxy-pm"
ADMIN2_USERNAME = "galaxy-admin2"
ADMIN_GROUP = "admin"

RULE_PROBE_TIMEOUT_S = 900
RULE_PROBE_POLL_S = 20
EVENT_POLL_TIMEOUT_S = 240
EVENT_POLL_INTERVAL_S = 5

CATALOGS = {
    "product-catalog": {
        "stack": "Galaxy-dev-ProductCatalog",
        "api_base": "/tmf-api/productCatalogManagement/v5",
        "resource": "productSpecification",
        "source": "urn:galaxy:product-catalog",
        # The envelope TYPE prefix (galaxy.<component>.<TmfEventType>) — the
        # hub rejects a type that is not in this shape (400 InvalidEnvelope).
        "event_prefix": "galaxy.product-catalog",
        "m2m_secret": "galaxy/dev/product-catalog/m2m-client-secret",
        # The Lambda physical name is truncated by the 64-char function-name
        # limit (…ExpirySwee-<hash>, no "Function" suffix) — match the stem.
        "sweep_function_contains": "ProductCatalogExpirySwee",
        "state_event": "ProductSpecificationStateChangeEvent",
        "create_extra": {},
        # service-catalog promotion create requires sourceType; product does not.
        "promotion_extra": {},
    },
    "service-catalog": {
        "stack": "Galaxy-dev-ServiceCatalog",
        "api_base": "/tmf-api/serviceCatalogManagement/v5",
        "resource": "serviceSpecification",
        "source": "urn:galaxy:service-catalog",
        "event_prefix": "galaxy.service-catalog",
        "m2m_secret": "galaxy/dev/service-catalog/m2m-client-secret",
        "sweep_function_contains": "ServiceCatalogExpirySwee",
        "state_event": "ServiceSpecificationStateChangeEvent",
        "create_extra": {"serviceRole": "CFS"},
        # The service-catalog promotionRequest create payload is closed and
        # requires sourceType; the smoke promotes spec versions.
        "promotion_extra": {"sourceType": "specification"},
    },
}

RESULTS: list[tuple[str, bool, str]] = []


class SmokeError(Exception):
    pass


def check(catalog: str, name: str, ok: bool, detail: str = "") -> bool:
    RESULTS.append((f"{catalog} › {name}", ok, detail))
    mark = "PASS" if ok else "FAIL"
    print(f"  [{mark}] {catalog}: {name}" + (f" — {detail}" if detail else ""), flush=True)
    return ok


def iso(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def now() -> datetime:
    return datetime.now(UTC)


# ---------------------------------------------------------------------------
# HTTP helpers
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


def api_call(
    api_url: str,
    method: str,
    path: str,
    *,
    token: str | None = None,
    body: Any | None = None,
    idempotency_key: str | None = None,
    content_type: str = "application/json",
) -> tuple[int, Any, dict[str, str]]:
    headers = {"Accept": "application/json", "X-Correlation-Id": str(uuid.uuid4())}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if idempotency_key:
        headers["Idempotency-Key"] = idempotency_key
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = content_type
    status, resp_headers, raw = http_request(method, api_url + path, headers=headers, data=data)
    try:
        parsed: Any = json.loads(raw) if raw else None
    except json.JSONDecodeError:
        parsed = raw.decode(errors="replace")
    return status, parsed, resp_headers


def hub_call(
    hub_url: str,
    method: str,
    path: str,
    *,
    token: str | None = None,
    body: Any | None = None,
    idempotency_key: str | None = None,
) -> tuple[int, Any, dict[str, str]]:
    headers = {"Accept": "application/json", "X-Correlation-Id": str(uuid.uuid4())}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if idempotency_key:
        headers["Idempotency-Key"] = idempotency_key
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    status, resp_headers, raw = http_request(method, hub_url + path, headers=headers, data=data)
    try:
        parsed: Any = json.loads(raw) if raw else None
    except json.JSONDecodeError:
        parsed = raw.decode(errors="replace")
    return status, parsed, resp_headers


def tmf_detail(body: Any) -> str:
    if isinstance(body, dict):
        return " ".join(
            str(p)
            for p in (body.get("code"), body.get("message"), body.get("reason"))
            if p
        )
    return str(body)[:200]


# ---------------------------------------------------------------------------
# Config + tokens
# ---------------------------------------------------------------------------


def _boto(service: str, region: str) -> Any:
    import boto3

    return boto3.client(service, region_name=region)


def _secret(region: str, name: str) -> str:
    client = _boto("secretsmanager", region)
    return str(client.get_secret_value(SecretId=name)["SecretString"])


def load_outputs() -> dict[str, Any]:
    if not OUTPUTS_FILE.exists():
        raise SmokeError(f"{OUTPUTS_FILE} not found")
    return json.loads(OUTPUTS_FILE.read_text())


def resolve(region: str) -> dict[str, Any]:
    data = load_outputs()
    hub = data.get("Galaxy-dev-EventHub") or {}
    identities = data.get("Galaxy-dev-ComponentIdentities") or {}
    identity = data.get("Galaxy-dev-Identity") or {}
    if not hub.get("EventHubApiUrl"):
        raise SmokeError("Galaxy-dev-EventHub outputs missing EventHubApiUrl")
    mapping = json.loads(str(identities.get("PublisherClientIds") or "{}"))
    domain = str(identity.get("UserPoolDomain") or "")
    if not domain:
        raise SmokeError("Galaxy-dev-Identity outputs missing UserPoolDomain")
    if ".amazoncognito.com" not in domain:
        domain = f"{domain}.auth.{region}.amazoncognito.com"
    cfg: dict[str, Any] = {
        "region": region,
        "hub_url": str(hub["EventHubApiUrl"]).rstrip("/"),
        "domain": domain,
        "client_id": str(identity["UserPoolClientId"]),
        "publisher_client_ids": mapping,
        "catalogs": {},
    }
    for name, meta in CATALOGS.items():
        stack = data.get(meta["stack"]) or {}
        api_url = str(stack.get("ApiEndpoint") or "").rstrip("/")
        if not api_url:
            raise SmokeError(f"{meta['stack']} outputs missing ApiEndpoint")
        parsed = urllib.parse.urlparse(api_url)
        host = parsed.hostname or ""
        if parsed.scheme != "https" or not (
            host == ALLOWED_HOST_SUFFIX or host.endswith("." + ALLOWED_HOST_SUFFIX)
        ):
            raise SmokeError(f"TM-03 URL guard: refusing non-us-east-2 API URL '{api_url}'")
        client_id = mapping.get(name)
        if not client_id:
            raise SmokeError(f"PublisherClientIds has no '{name}' entry")
        cfg["catalogs"][name] = {**meta, "api_url": api_url, "m2m_client_id": str(client_id)}
    return cfg


def sign_in(cfg: dict[str, Any], username: str, password: str) -> str:
    from cognito_auth import SignInError, sign_in as cognito_sign_in

    try:
        result = cognito_sign_in(username, password, cfg["client_id"], cfg["region"])
    except SignInError as exc:
        raise SmokeError(f"sign-in as {username} failed: {exc}") from exc
    token = result.get("AccessToken")
    if not token:
        raise SmokeError(f"sign-in as {username} returned no access token")
    return str(token)


def ensure_admin2(cfg: dict[str, Any]) -> str:
    """Create/refresh the second platform admin (demo setup pattern) and sign
    in. The generated password lives in memory only (TM-06)."""
    idp = _boto("cognito-idp", cfg["region"])
    pool = cfg["pool_id"]
    alphabet = string.ascii_letters + string.digits
    random_part = "".join(secrets.choice(alphabet) for _ in range(20))
    password = f"Gx{random_part}!a1"
    try:
        idp.admin_get_user(UserPoolId=pool, Username=ADMIN2_USERNAME)
    except Exception as exc:  # noqa: BLE001 — only the not-found code proceeds
        if "UserNotFoundException" not in type(exc).__name__:
            raise
        idp.admin_create_user(
            UserPoolId=pool,
            Username=ADMIN2_USERNAME,
            UserAttributes=[{"Name": "email", "Value": "galaxy-admin2@example.com"}],
            MessageAction="SUPPRESS",
        )
    idp.admin_add_user_to_group(UserPoolId=pool, Username=ADMIN2_USERNAME, GroupName=ADMIN_GROUP)
    idp.admin_set_user_password(
        UserPoolId=pool, Username=ADMIN2_USERNAME, Password=password, Permanent=True
    )
    return sign_in(cfg, ADMIN2_USERNAME, password)


# ---------------------------------------------------------------------------
# Listener (event leg) helpers
# ---------------------------------------------------------------------------


def find_subscription(cfg: dict[str, Any], token: str, consumer_id: str) -> str | None:
    """Find a registered listener's subscription id by its callback
    (``sqs:<consumer_id>``); None when not registered."""
    offset = 0
    while True:
        status, page, _ = hub_call(
            cfg["hub_url"], "GET", f"{HUB_API_BASE}/hub?limit=100&offset={offset}", token=token
        )
        if status != 200 or not isinstance(page, list) or not page:
            return None
        for sub in page:
            if str(sub.get("callback") or "") == f"sqs:{consumer_id}":
                return str(sub.get("id") or "") or None
        if len(page) < 100:
            return None
        offset += 100


def register_listener(cfg: dict[str, Any], token: str, consumer_id: str, query: str) -> str:
    """Register a hub listener; returns the subscription id.

    Retries on ``503 DeliveryActivationTimeout`` — the hub verifies the
    EventBridge delivery rule is active within a window, and rule activation
    is slow in this free-plan environment (observed 3-12 min); a retry after
    a delay finds the rule active. A ``409 AlreadyRegistered`` (the
    registration row persisted through the timeout) is resolved by looking
    the subscription up instead of re-creating it."""
    last: tuple[int, Any] = (0, None)
    for attempt in range(6):
        status, body, _ = hub_call(
            cfg["hub_url"],
            "POST",
            f"{HUB_API_BASE}/hub",
            token=token,
            body={"callback": f"sqs:{consumer_id}", "query": query},
            idempotency_key=str(uuid.uuid4()),
        )
        last = (status, body)
        if status == 201 and isinstance(body, dict):
            return str(body["id"])
        if status == 503 and "DeliveryActivationTimeout" in str(body):
            print(f"  [retry] listener activation timeout (attempt {attempt + 1}) — waiting 60s")
            time.sleep(60)
            continue
        if status == 409 and "AlreadyRegistered" in str(body):
            sub_id = find_subscription(cfg, token, consumer_id)
            if sub_id:
                return sub_id
        break
    status, body = last
    raise SmokeError(f"POST /hub returned HTTP {status} — expected 201: {body!r}")


def unregister_listener(cfg: dict[str, Any], token: str, subscription_id: str) -> None:
    status, body, _ = hub_call(
        cfg["hub_url"], "DELETE", f"{HUB_API_BASE}/hub/{subscription_id}", token=token
    )
    if status != 204:
        print(f"  [warn] DELETE /hub/{subscription_id} returned HTTP {status}: {body!r}")


def cleanup_orphan_listeners(cfg: dict[str, Any], token: str) -> None:
    """Remove leftover ``sqs:smokepromo-*`` registrations from earlier crashed
    runs (the hub registers consumers globally; a stale registration would
    collide with AlreadyRegistered)."""
    offset = 0
    while True:
        status, page, _ = hub_call(
            cfg["hub_url"], "GET", f"{HUB_API_BASE}/hub?limit=100&offset={offset}", token=token
        )
        if status != 200 or not isinstance(page, list) or not page:
            return
        for sub in page:
            callback = str(sub.get("callback") or "")
            if callback.startswith("sqs:smokepromo-"):
                sub_id = str(sub.get("id") or "")
                if sub_id:
                    print(f"  [cleanup] removing orphan listener {sub_id} ({callback})")
                    unregister_listener(cfg, token, sub_id)
        if len(page) < 100:
            return
        offset += 100


def queue_url_for(consumer_id: str, region: str) -> str:
    sqs = _boto("sqs", region)
    name = f"galaxy-eventhub-{consumer_id}"
    url = sqs.get_queue_url(QueueName=name)["QueueUrl"]
    return url


def unwrap_envelope(message_body: str) -> dict[str, Any] | None:
    try:
        wrapped = json.loads(message_body)
    except (json.JSONDecodeError, TypeError):
        return None
    if not isinstance(wrapped, dict):
        return None
    detail = wrapped.get("detail")
    return detail if isinstance(detail, dict) else wrapped


def drain_queue(sqs: Any, queue_url: str, deadline: float) -> list[dict[str, Any]]:
    """Receive+delete everything on the queue until the deadline; returns the
    unwrapped envelopes."""
    found: list[dict[str, Any]] = []
    while time.monotonic() < deadline:
        resp = sqs.receive_message(
            QueueUrl=queue_url, MaxNumberOfMessages=10, WaitTimeSeconds=5
        )
        messages = resp.get("Messages", [])
        for msg in messages:
            envelope = unwrap_envelope(msg["Body"])
            if envelope:
                found.append(envelope)
            sqs.delete_message(QueueUrl=queue_url, ReceiptHandle=msg["ReceiptHandle"])
        if not messages:
            time.sleep(EVENT_POLL_INTERVAL_S)
    return found


def wait_for_envelope(
    sqs: Any, queue_url: str, predicate: Any, timeout_s: int
) -> dict[str, Any] | None:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        resp = sqs.receive_message(
            QueueUrl=queue_url, MaxNumberOfMessages=10, WaitTimeSeconds=5
        )
        for msg in resp.get("Messages", []):
            envelope = unwrap_envelope(msg["Body"])
            sqs.delete_message(QueueUrl=queue_url, ReceiptHandle=msg["ReceiptHandle"])
            if envelope and predicate(envelope):
                return envelope
        time.sleep(EVENT_POLL_INTERVAL_S)
    return None


def m2m_token(cfg: dict[str, Any], catalog: dict[str, Any]) -> str:
    secret = _secret(cfg["region"], catalog["m2m_secret"])
    body = urllib.parse.urlencode(
        {
            "grant_type": "client_credentials",
            "client_id": catalog["m2m_client_id"],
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
        raise SmokeError(f"{catalog['stack']} M2M grant failed (HTTP {status}): {raw[:200]!r}")
    token = json.loads(raw).get("access_token")
    if not token:
        raise SmokeError("M2M token response carried no access_token")
    return str(token)


def publish_probe(cfg: dict[str, Any], catalog: dict[str, Any], token: str, subject: str) -> None:
    probe_id = str(uuid.uuid4())
    correlation = str(uuid.uuid4())
    envelope = {
        "specversion": "1.0",
        "id": probe_id,
        "source": catalog["source"],
        "type": f"{catalog['event_prefix']}.PromotionStateChangeEvent",
        "subject": subject,
        "datacontenttype": "application/json",
        "correlationid": correlation,
        "data": {
            "eventId": probe_id,
            "eventTime": iso(now()),
            "eventType": "PromotionStateChangeEvent",
            "correlationId": correlation,
            "event": {"id": probe_id, "state": "pendingApproval"},
        },
    }
    status, body, _ = hub_call(
        cfg["hub_url"], "POST", f"{HUB_API_BASE}/publish", token=token, body=envelope
    )
    if status != 202:
        raise SmokeError(f"probe publish returned HTTP {status} — expected 202: {tmf_detail(body)}")


# ---------------------------------------------------------------------------
# Per-catalog sweep
# ---------------------------------------------------------------------------


def sweep_function_name(cfg: dict[str, Any], catalog: dict[str, Any]) -> str:
    cfn = _boto("cloudformation", cfg["region"])
    resources = cfn.describe_stack_resources(StackName=catalog["stack"])["StackResources"]
    for res in resources:
        if (
            res["ResourceType"] == "AWS::Lambda::Function"
            and catalog["sweep_function_contains"] in res["PhysicalResourceId"]
        ):
            return str(res["PhysicalResourceId"])
    raise SmokeError(f"no sweep function found in {catalog['stack']}")


def invoke_sweep(cfg: dict[str, Any], function_name: str) -> dict[str, Any]:
    import subprocess
    import tempfile

    with tempfile.NamedTemporaryFile(suffix=".json", delete=False) as fh:
        outfile = fh.name
    proc = subprocess.run(
        [
            "aws",
            "lambda",
            "invoke",
            "--function-name",
            function_name,
            "--payload",
            "{}",
            "--cli-binary-format",
            "raw-in-base64-out",
            "--profile",
            "aws-toolkit",
            "--region",
            cfg["region"],
            outfile,
        ],
        capture_output=True,
        text=True,
        timeout=300,
    )
    if proc.returncode != 0:
        raise SmokeError(f"lambda invoke failed: {proc.stderr[:300]}")
    try:
        with open(outfile, encoding="utf-8") as fh:
            return json.load(fh)
    except (json.JSONDecodeError, OSError):
        return {"raw": (proc.stdout or "")[:200]}
    finally:
        try:
            os.unlink(outfile)
        except OSError:
            pass


# ---------------------------------------------------------------------------
# The matrix (per catalog)
# ---------------------------------------------------------------------------


def run_catalog(cfg: dict[str, Any], name: str, tokens: dict[str, str], run: str) -> None:
    catalog = cfg["catalogs"][name]
    api_url = catalog["api_url"]
    base = catalog["api_base"]
    resource = catalog["resource"]
    admin = tokens["admin"]
    pm = tokens["pm"]
    admin2 = tokens["admin2"]
    sqs = _boto("sqs", cfg["region"])

    family = f"Smoke Promo Family {run}"
    print(f"\n=== {name} ===", flush=True)

    # --- listener + rule activation ---------------------------------------
    # Consumer id is unique PER CATALOG (the hub registers consumers globally;
    # a shared id across the two catalogs collides with AlreadyRegistered).
    cleanup_orphan_listeners(cfg, admin)
    consumer_id = f"smokepromo-{name.replace('-', '')}-{run}"[:40]
    sub_id = register_listener(cfg, admin, consumer_id, f"component={name}")
    queue_url = queue_url_for(consumer_id, cfg["region"])
    m2m = m2m_token(cfg, catalog)

    probe_subject = f"rule-activation-probe-{run}-{uuid.uuid4().hex[:6]}"
    probe_deadline = time.monotonic() + RULE_PROBE_TIMEOUT_S
    probe_landed = False
    attempt = 0
    while time.monotonic() < probe_deadline and not probe_landed:
        attempt += 1
        try:
            publish_probe(cfg, catalog, m2m, probe_subject)
        except SmokeError as exc:
            print(f"  [warn] probe publish: {exc}", flush=True)
            if "HTTP 400" in str(exc):
                # A validation rejection never succeeds on retry — fail fast.
                break
        env = wait_for_envelope(
            sqs, queue_url, lambda e: e.get("subject") == probe_subject, RULE_PROBE_POLL_S
        )
        probe_landed = env is not None
    if not check(name, "listener rule active (probe delivered)", probe_landed):
        unregister_listener(cfg, admin, sub_id)
        return
    print(f"  probe landed after {attempt} attempt(s)", flush=True)

    def create_spec(body: dict[str, Any], token: str = admin) -> tuple[int, Any, dict[str, str]]:
        # service-catalog requires serviceRole (CFS/RFS) on creation.
        body = {**catalog.get("create_extra", {}), **body}
        status, parsed, headers = api_call(
            api_url,
            "POST",
            f"{base}/{resource}",
            token=token,
            body=body,
            idempotency_key=str(uuid.uuid4()),
        )
        return status, parsed, headers

    def patch_spec(spec_id: str, patch: dict[str, Any], token: str = admin) -> tuple[int, Any]:
        return api_call(
            api_url,
            "PATCH",
            f"{base}/{resource}/{spec_id}",
            token=token,
            body=patch,
            content_type="application/merge-patch+json",
        )

    def get_spec(spec_id: str, token: str = admin) -> tuple[int, Any]:
        return api_call(api_url, "GET", f"{base}/{resource}/{spec_id}", token=token)

    # --- baseline V1: dev → active → promote dev→test (predecessor) -------
    status, v1, _ = create_spec({"name": family, "description": "smoke baseline"})
    if not check(name, "baseline create (V1) 201", status == 201, tmf_detail(v1)):
        unregister_listener(cfg, admin, sub_id)
        return
    v1_id = str(v1["id"])
    for target in ("test", "active"):
        status, parsed, _ = patch_spec(v1_id, {"lifecycleStatus": target})
        if not check(name, f"V1 → {target}", status == 200, tmf_detail(parsed)):
            unregister_listener(cfg, admin, sub_id)
            return

    rid1, raw1, _ = api_call(
        api_url,
        "POST",
        f"{base}/promotionRequest",
        token=admin,
        body={**catalog.get("promotion_extra", {}), "sourceVersionId": v1_id, "targetEnvironment": "test", "reason": "smoke baseline"},
        idempotency_key=str(uuid.uuid4()),
    )
    if not check(name, "baseline promotion create 201", rid1 == 201, tmf_detail(raw1)):
        unregister_listener(cfg, admin, sub_id)
        return
    if not isinstance(raw1, dict) or not raw1.get("id"):
        check(name, "baseline promotion body carries id", False, f"body={raw1!r}"[:200])
        unregister_listener(cfg, admin, sub_id)
        return
    rid1_id = str(raw1["id"])
    status, resp1, _ = api_call(
        api_url, "POST", f"{base}/promotionRequest/{rid1_id}/approve", token=admin2
    )
    if not check(name, "baseline promotion approve 200", status == 200, tmf_detail(resp1)):
        unregister_listener(cfg, admin, sub_id)
        return
    v1t_id = str(resp1.get("appliedVersionId") or "")
    # drain the baseline promotion's events so they don't pollute later counts
    drain_queue(sqs, queue_url, time.monotonic() + 30)

    # --- check 1: validFrom future → activation 409 naming the date -------
    future = iso(now() + timedelta(days=7))
    status, v2, _ = create_spec(
        {"name": family, "description": "smoke validFrom gate", "validFrom": future}
    )
    if not check(name, "V2 create (validFrom future) 201", status == 201, tmf_detail(v2)):
        unregister_listener(cfg, admin, sub_id)
        return
    v2_id = str(v2["id"])
    status, _, _ = patch_spec(v2_id, {"lifecycleStatus": "test"})
    status, body, _ = patch_spec(v2_id, {"lifecycleStatus": "active"})
    detail = tmf_detail(body)
    ok = (
        status == 409
        and "NotYetEffective" in json.dumps(body)
        and (future[:10] in detail or future in detail)
    )
    check(name, "1. validFrom-future activation → 409 naming the date", ok, f"HTTP {status}: {detail}")

    # --- check 2: create naming prod → 403 --------------------------------
    status, body, _ = create_spec(
        {"name": f"sneaky-{run}", "description": "prod authoring", "environment": "prod"}
    )
    check(name, "2. create naming prod → 403", status == 403, f"HTTP {status}: {tmf_detail(body)}")

    # --- make V2 promotable, then checks 3-6 ------------------------------
    past = iso(now() - timedelta(minutes=5))
    patch_spec(v2_id, {"validFrom": past})
    status, body, _ = patch_spec(v2_id, {"lifecycleStatus": "active"})
    if not check(name, "V2 activated (validFrom patched past)", status == 200, tmf_detail(body)):
        unregister_listener(cfg, admin, sub_id)
        return

    status, promo, _ = api_call(
        api_url,
        "POST",
        f"{base}/promotionRequest",
        token=admin,
        body={**catalog.get("promotion_extra", {}), "sourceVersionId": v2_id, "targetEnvironment": "test", "reason": "smoke"},
        idempotency_key=str(uuid.uuid4()),
    )
    promo_id = str(promo.get("id") or "") if isinstance(promo, dict) else ""
    check(
        name,
        "3. promotion create → 201 pendingApproval",
        status == 201 and promo.get("state") == "pendingApproval",
        f"HTTP {status} state={promo.get('state') if isinstance(promo, dict) else '?'}",
    )

    status, body, _ = api_call(
        api_url, "POST", f"{base}/promotionRequest/{promo_id}/approve", token=admin
    )
    check(
        name,
        "4. self-approval → 409",
        status == 409,
        f"HTTP {status}: {tmf_detail(body)}",
    )

    status, body, _ = api_call(
        api_url, "POST", f"{base}/promotionRequest/{promo_id}/approve", token=pm
    )
    check(name, "5. non-admin approval → 403", status == 403, f"HTTP {status}: {tmf_detail(body)}")

    status, resp, _ = api_call(
        api_url, "POST", f"{base}/promotionRequest/{promo_id}/approve", token=admin2
    )
    applied_id = str(resp.get("appliedVersionId") or "") if isinstance(resp, dict) else ""
    rollback_point = str(resp.get("rollbackPointVersionId") or "") if isinstance(resp, dict) else ""
    ok = status == 200 and resp.get("state") == "promoted" if isinstance(resp, dict) else False
    check(name, "6a. approval → 200 promoted", ok, f"HTTP {status}: {tmf_detail(resp)}")
    if applied_id:
        status, applied, _ = get_spec(applied_id)
        check(
            name,
            "6b. target version active",
            status == 200 and applied.get("lifecycleStatus") == "active",
            f"HTTP {status} lifecycle={applied.get('lifecycleStatus') if isinstance(applied, dict) else '?'}",
        )
    if rollback_point:
        status, pred, _ = get_spec(rollback_point)
        check(
            name,
            "6c. predecessor retired recorded",
            status == 200 and pred.get("lifecycleStatus") == "retired",
            f"HTTP {status} lifecycle={pred.get('lifecycleStatus') if isinstance(pred, dict) else '?'}",
        )

    # --- check 7: listener receives PromotionStateChangeEvent -------------
    env = wait_for_envelope(
        sqs,
        queue_url,
        lambda e: e.get("type") == f"{catalog['event_prefix']}.PromotionStateChangeEvent"
        and e.get("subject") == promo_id,
        EVENT_POLL_TIMEOUT_S,
    )
    if env:
        data = env.get("data") or {}
        event = data.get("event") or {}
        ok = (
            env.get("correlationid")
            and "orderid" not in env
            and data.get("eventId") == env.get("id")
        )
        check(
            name,
            "7. listener received PromotionStateChangeEvent",
            ok,
            f"subject={env.get('subject')} state={event.get('state')}",
        )
    else:
        check(name, "7. listener received PromotionStateChangeEvent", False, "no event within timeout")

    # --- check 8: rollback → predecessor active ----------------------------
    status, resp, _ = api_call(
        api_url,
        "POST",
        f"{base}/promotionRequest/{promo_id}/rollback",
        token=admin,
        body={"reason": "smoke rollback"},
    )
    ok = status == 200 and resp.get("state") == "rolledBack" if isinstance(resp, dict) else False
    check(name, "8a. rollback → 200 rolledBack", ok, f"HTTP {status}: {tmf_detail(resp)}")
    if rollback_point:
        status, pred, _ = get_spec(rollback_point)
        check(
            name,
            "8b. predecessor active again",
            status == 200 and pred.get("lifecycleStatus") == "active",
            f"HTTP {status} lifecycle={pred.get('lifecycleStatus') if isinstance(pred, dict) else '?'}",
        )

    # --- check 9: audit filter/paginate ------------------------------------
    status, audit, headers = api_call(
        api_url, "GET", f"{base}/auditRecord?entityId={promo_id}", token=pm
    )
    actions = (
        sorted({str(r.get("action")) for r in audit}) if isinstance(audit, list) else []
    )
    check(
        name,
        "9a. audit filter by entityId",
        status == 200 and isinstance(audit, list) and len(audit) >= 3,
        f"HTTP {status} actions={actions}",
    )
    status2, page1, h1 = api_call(api_url, "GET", f"{base}/auditRecord?limit=1&offset=0", token=pm)
    status3, page2, _ = api_call(api_url, "GET", f"{base}/auditRecord?limit=1&offset=1", token=pm)
    paging_ok = (
        status2 == 200
        and status3 == 200
        and isinstance(page1, list)
        and len(page1) == 1
        and isinstance(page2, list)
        and (not page2 or (page1 and page2 and page1[0].get("id") != page2[0].get("id")))
    )
    check(
        name,
        "9b. audit paginate (limit/offset)",
        paging_ok,
        f"X-Total-Count={h1.get('X-Total-Count')} X-Result-Count={h1.get('X-Result-Count')}",
    )

    # --- check 10: PATCH/DELETE audit → 405 --------------------------------
    audit_id = str(audit[0]["id"]) if isinstance(audit, list) and audit else ""
    if audit_id:
        status, _, _ = api_call(
            api_url,
            "PATCH",
            f"{base}/auditRecord/{audit_id}",
            token=admin,
            body={"action": "tampered"},
            content_type="application/merge-patch+json",
        )
        check(name, "10a. PATCH audit → 405", status == 405, f"HTTP {status}")
        status, _, _ = api_call(api_url, "DELETE", f"{base}/auditRecord/{audit_id}", token=admin)
        check(name, "10b. DELETE audit → 405", status == 405, f"HTTP {status}")

    # --- check 11: sweep retires an expired active version ----------------
    expired_from = iso(now() - timedelta(days=2))
    expired_to = iso(now() - timedelta(days=1))
    status, v3, _ = create_spec(
        {
            "name": f"Smoke Expired {run}",
            "description": "smoke sweep",
            "validFrom": expired_from,
            "validTo": expired_to,
        }
    )
    if status != 201:
        # some APIs reject a past validTo at creation — patch it after
        status, v3, _ = create_spec(
            {"name": f"Smoke Expired {run}", "description": "smoke sweep"}
        )
        if status == 201:
            patch_spec(str(v3["id"]), {"validFrom": expired_from, "validTo": expired_to})
    if not check(name, "11a. expired version created", status == 201, tmf_detail(v3)):
        unregister_listener(cfg, admin, sub_id)
        return
    v3_id = str(v3["id"])
    for target in ("test", "active"):
        patch_spec(v3_id, {"lifecycleStatus": target})
    status, v3r, _ = get_spec(v3_id)
    check(
        name,
        "11b. expired version active before sweep",
        status == 200 and v3r.get("lifecycleStatus") == "active",
        f"HTTP {status}",
    )
    fn_name = sweep_function_name(cfg, catalog)
    try:
        summary = invoke_sweep(cfg, fn_name)
        check(name, "11c. sweep invoked", True, json.dumps(summary)[:120])
    except SmokeError as exc:
        check(name, "11c. sweep invoked", False, str(exc))
        unregister_listener(cfg, admin, sub_id)
        return
    time.sleep(10)
    status, v3after, _ = get_spec(v3_id)
    check(
        name,
        "11d. sweep retired the expired version",
        status == 200 and v3after.get("lifecycleStatus") == "retired",
        f"HTTP {status} lifecycle={v3after.get('lifecycleStatus') if isinstance(v3after, dict) else '?'}",
    )
    # exactly one state-change event for this version (drain, then count)
    envelopes = drain_queue(sqs, queue_url, time.monotonic() + 60)
    spec_key = "productSpecification" if name == "product-catalog" else "serviceSpecification"
    retired_events = [
        e
        for e in envelopes
        if e.get("subject") == v3_id
        and e.get("type") == f"{catalog['event_prefix']}.{catalog['state_event']}"
        and (
            ((e.get("data") or {}).get("event") or {}).get(spec_key) or {}
        ).get("lifecycleStatus") == "retired"
    ]
    check(
        name,
        "11e. exactly one state-change event for the retired version",
        len(retired_events) == 1,
        f"count={len(retired_events)}",
    )

    unregister_listener(cfg, admin, sub_id)


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------


def main() -> int:
    region = os.environ.get("AWS_DEFAULT_REGION", "us-east-2")
    try:
        cfg = resolve(region)
        data = load_outputs()
        identity = data.get("Galaxy-dev-Identity") or {}
        cfg["pool_id"] = str(identity.get("UserPoolId") or identity.get("UserPoolArn") or "")
        if not cfg["pool_id"]:
            raise SmokeError("Galaxy-dev-Identity outputs missing UserPoolId/UserPoolArn")

        admin = sign_in(cfg, ADMIN_USERNAME, _secret(region, ADMIN_PASSWORD_SECRET))
        pm = sign_in(cfg, PM_USERNAME, _secret(region, PM_PASSWORD_SECRET))
        admin2 = ensure_admin2(cfg)
        tokens = {"admin": admin, "pm": pm, "admin2": admin2}
        run = uuid.uuid4().hex[:8]
        print(f"smoke run {run} — tokens acquired (admin, pm, admin2)", flush=True)

        for name in CATALOGS:
            try:
                run_catalog(cfg, name, tokens, run)
            except SmokeError as exc:
                check(name, "smoke run", False, str(exc))
            except Exception as exc:  # noqa: BLE001 — one catalog's crash must not kill the other
                import traceback

                check(name, "smoke run", False, f"{type(exc).__name__}: {exc}\n{traceback.format_exc(limit=3)}")
    except SmokeError as exc:
        print(f"configuration error: {exc}", file=sys.stderr)
        return 2

    failures = [r for r in RESULTS if not r[1]]
    print(f"\n=== summary: {len(RESULTS) - len(failures)}/{len(RESULTS)} passed ===")
    for label, _, detail in failures:
        print(f"  FAIL {label}: {detail}")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
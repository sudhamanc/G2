#!/usr/bin/env python3
"""Galaxy CPQ-simulator deploy verification (add-cpq-simulator task 9.2).

Runs the deploy-stage smoke + security verification against the deployed dev
environment, exactly the checks the Migration Plan (design › Migration Plan
step 4) and ``docs/runbooks/deploy-dev.md`` §3h require:

1.  **Unauthenticated 401** — ``GET /config`` with no token → TMF-shaped 401
    (there are no anonymous endpoints; the control API is admin-gated in the
    handler, design › D7).
2.  **Non-admin 403** — the PM user (no ``admin`` role) is denied on a config
    mutation (fail-closed role check); the scenario is **unchanged**.
3.  **Admin happy submission → 201** — a three-site ``happy`` submission is
    recorded ``completed`` with the target's order id, one attempt, and three
    ``place`` entries; exactly **one order** exists at the stub receiver.
4.  **Idempotent re-submit** — re-submitting the **same control
    ``Idempotency-Key``** returns the **original result** (same submission id
    and order id); the stub still holds **one** order for that identity.
5.  **invalid-payload → recorded 400, no retry** — the target's TMF validation
    error is a recorded outcome (``status: rejected``, ``responseStatus: 400``,
    ``attempts: 1``), not an API error.
6.  **downstream-error at 100% failure → retries** — every attempt is recorded
    (``status: failed``, ``attempts: maxAttempts``), each ``injected: true``,
    all reusing the **same** target-facing identity.
7.  **async channel marker** — an async (SQS) submission records
    ``channel: async`` with the channel's ``AsyncAcceptance`` (accepted +
    messageId).
7b. **Agreement-path + mis-routed flows** (add-intake-routing-and-agreement
    deploy-4) — against the REAL product-ordering intake edge (skipped when
    its stack is absent): the simulator's ``targetUrl`` is repointed at it,
    the demo agreements are seeded, a mis-routed 12-site submission
    (``tpl-misrouted-12site``) is recorded **rejected** with the TMF 400
    ``IntakeRoutingRejected`` naming the fired site-count rule, and an
    agreement-path submission (``tpl-agreement-5site``, reference → ``agr-1``)
    is **completed** with ``intakePath: agreement`` + the reference recorded
    on the order. The ``targetUrl`` is restored to the stub afterwards.
8.  **Invalid config → 400, previous kept** — ``failureRate: 150`` is rejected
    and the previous configuration remains in effect.
9.  **Reset → empty collection** — ``POST /reset`` clears history; the
    collection read returns ``X-Total-Count: 0``.

Finally the simulator's ``targetUrl`` is (re)pointed at the stub receiver — the
config-only seam change 9 uses to repoint at the real product-ordering
endpoint — leaving the environment ready for the real-AWS suite (task 7.5).

Configuration is resolved from CLI flags, then ``infra/cdk-outputs.dev.json``
(``Galaxy-dev-CpqSimulator``: ``ApiEndpoint``;
``Galaxy-dev-OrderIntakeStub``: ``ApiEndpoint``, ``QueueUrl``;
``Galaxy-dev-Identity``: ``UserPoolDomain``, ``UserPoolClientId``;
``Galaxy-dev-ProductOrdering``: ``ApiEndpoint`` — optional, the agreement-path
flows skip when absent). Demo secrets
(the seeded users' passwords) are read from **Secrets Manager at run time** and
never hard-coded (threat model TM-06).

The API URLs are guarded like the smoke test (TM-03): only https endpoints on
``*.execute-api.us-east-2.amazonaws.com`` are accepted; ``--allow-url``
overrides for local testing only.

Dependencies: Python 3.13 standard library only, except ``boto3`` (lazy import
for the AWS-side steps: Cognito sign-in, Secrets Manager, the stub-orders read).
Run from a uv environment that has boto3, e.g.::

    AWS_PROFILE=aws-toolkit uv run --with boto3 python scripts/demo-cpq-simulator.py

Exit codes:
    0 — every check passed
    1 — a check failed (assertion or unexpected HTTP status)
    2 — usage/config error (missing outputs, token refused, bad URL)
"""

from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
OUTPUTS_FILE = ROOT / "infra" / "cdk-outputs.dev.json"
CPQ_STACK = "Galaxy-dev-CpqSimulator"
STUB_STACK = "Galaxy-dev-OrderIntakeStub"
IDENTITY_STACK = "Galaxy-dev-Identity"
#: add-intake-routing-and-agreement (deploy-4): the agreement-path flows run
#: against the REAL product-ordering intake edge (the simulator's targetUrl is
#: repointed at it for the two submission checks and restored afterwards).
PRODUCT_ORDERING_STACK = "Galaxy-dev-ProductOrdering"

#: The control-API base path (contract › servers; ADR-0008 decision 1).
API_BASE = "/_sim/cpq"
#: The stub receiver's TMF622 base path (design §6c).
STUB_API_BASE = "/tmf-api/productOrderingManagement/v5"

#: Secrets Manager secret names (read at run time; never hard-coded — TM-06).
ADMIN_PASSWORD_SECRET = "galaxy/dev/identity/admin-user-password"
PM_PASSWORD_SECRET = "galaxy/dev/identity/pm-user-password"

#: Seeded demo usernames (infra/lib/identity-stack.ts).
ADMIN_USERNAME = "galaxy-admin"
PM_USERNAME = "galaxy-pm"

#: The stub receiver's dedupe store (design §2b) — read to prove "one order".
STUB_ORDERS_TABLE = "stub-orders"

#: TM-03 URL guard (same policy as scripts/smoke-test.mjs).
ALLOWED_HOST_PATTERN = "execute-api.us-east-2.amazonaws.com"

REQUEST_TIMEOUT_S = 60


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
            f"Deploy Galaxy-dev-CpqSimulator and Galaxy-dev-OrderIntakeStub first."
        )
    try:
        return json.loads(OUTPUTS_FILE.read_text())
    except json.JSONDecodeError as exc:
        raise ConfigError(f"outputs file is not valid JSON: {exc}") from exc


def resolve_config(args: argparse.Namespace) -> dict[str, str]:
    data = load_outputs()
    cpq = data.get(CPQ_STACK)
    if not cpq:
        raise ConfigError(f"outputs file has no '{CPQ_STACK}' stack — deploy it first.")
    stub = data.get(STUB_STACK)
    if not stub:
        raise ConfigError(f"outputs file has no '{STUB_STACK}' stack — deploy it first.")
    identity = data.get(IDENTITY_STACK) or {}

    def pick(flag: str, key: str, label: str, source: dict[str, Any]) -> str:
        value = getattr(args, flag, None) or source.get(key)
        if not value:
            raise ConfigError(
                f"missing {label}: pass --{flag} or deploy so the outputs file has {key}."
            )
        return str(value)

    api_url = pick("api_url", "ApiEndpoint", "CPQ simulator API URL", cpq)
    assert_allowed_url(api_url, args.allow_url)
    stub_url = pick("stub_url", "ApiEndpoint", "order-intake stub API URL", stub)
    assert_allowed_url(stub_url, args.allow_url)
    queue_url = pick("queue_url", "QueueUrl", "order-intake stub queue URL", stub)
    domain = pick("domain", "UserPoolDomain", "Cognito domain", identity)
    if ".amazoncognito.com" not in domain:
        domain = f"{domain}.auth.{args.region}.amazoncognito.com"
    # add-intake-routing-and-agreement (deploy-4): OPTIONAL — the agreement-path
    # checks skip when the ProductOrdering stack is absent from the outputs
    # (the script stays usable on a partial dev environment).
    po = data.get(PRODUCT_ORDERING_STACK) or {}
    product_ordering_url = args.product_ordering_url or po.get("ApiEndpoint")
    if product_ordering_url:
        product_ordering_url = str(product_ordering_url)
        assert_allowed_url(product_ordering_url, args.allow_url)
        product_ordering_url = product_ordering_url.rstrip("/")
    cfg: dict[str, str] = {
        "api_url": api_url.rstrip("/"),
        "stub_url": stub_url.rstrip("/"),
        "queue_url": queue_url,
        "web_client_id": pick("web_client_id", "UserPoolClientId", "web client id", identity),
        "domain": domain,
        "region": args.region,
    }
    if product_ordering_url:
        cfg["product_ordering_url"] = product_ordering_url
    return cfg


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


def cpq_call(
    cfg: dict[str, str],
    method: str,
    path: str,
    *,
    token: str | None = None,
    body: Any | None = None,
    idempotency_key: str | None = None,
) -> tuple[int, Any, dict[str, str]]:
    url = cfg["api_url"] + API_BASE + path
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
        return " ".join(
            str(p) for p in (body.get("code"), body.get("message"), body.get("reason")) if p
        )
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


def _boto3(cfg: dict[str, str]) -> Any:
    try:
        import boto3
    except ImportError as exc:
        raise ConfigError(
            "boto3 is required; run with "
            "'AWS_PROFILE=aws-toolkit uv run --with boto3 python scripts/demo-cpq-simulator.py'"
        ) from exc
    return boto3.Session()  # honours AWS_PROFILE / aws-toolkit


def _boto(service: str, cfg: dict[str, str]) -> Any:
    return _boto3(cfg).client(service, region_name=cfg["region"])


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


def get_stub_order(cfg: dict[str, str], external_id: str) -> dict[str, Any] | None:
    """The stub receiver's order record for an externalId (design §2b), if any.

    Read-only: proves "one order at the stub" for the idempotency legs. The
    ``EXTERNAL#<externalId>`` / ``ORDER`` item is written once per distinct
    externalId (the stub dedupes), so a single get_item returning the order is
    the one-order proof.

    Uses the resource API (not the low-level client) so attribute values come
    back as plain Python types, not ``{"S": ...}`` wrappers.
    """
    ddb = _boto3(cfg).resource("dynamodb", region_name=cfg["region"])
    try:
        resp = ddb.Table(STUB_ORDERS_TABLE).get_item(
            Key={"pk": f"EXTERNAL#{external_id}", "sk": "ORDER"},
        )
    except Exception as exc:
        raise VerifyError(f"could not read {STUB_ORDERS_TABLE} to verify the stub order: {exc}") from exc
    item = resp.get("Item")
    if not isinstance(item, dict):
        return None
    return {
        "orderId": str(item.get("orderId", "")),
        "idempotencyKey": str(item.get("idempotencyKey", "")),
    }


# ---------------------------------------------------------------------------
# Verification checks (Migration Plan step 4 / runbook §3h)
# ---------------------------------------------------------------------------


def check_unauthenticated_401(cfg: dict[str, str]) -> None:
    step("1. Unauthenticated control call — GET /config with no token (expect TMF 401)")
    status, body, _ = cpq_call(cfg, "GET", "/config")
    if status != 401:
        fail(f"unauthenticated GET /config returned HTTP {status} — expected 401: {tmf_error_detail(body)}")
    if not isinstance(body, dict) or not body.get("code") or not body.get("reason"):
        fail(f"401 body is not TMF-shaped (non-empty code/reason): {str(body)[:200]}")
    ok(f"GET /config without a token → 401: {tmf_error_detail(body)}")


def check_non_admin_403(cfg: dict[str, str], pm_token: str, admin_token: str) -> None:
    step("2. Non-admin (PM, no admin role) → 403 on a config mutation, scenario unchanged")
    status, body, _ = cpq_call(
        cfg, "PUT", "/scenario", token=pm_token, body={"scenario": "slow"}
    )
    if status != 403:
        fail(f"PM PUT /scenario returned HTTP {status} — expected 403 (fail-closed): {tmf_error_detail(body)}")
    ok(f"PM PUT /scenario → 403: {tmf_error_detail(body)}")
    # No state change: the scenario is still the seeded default (happy).
    status2, config, _ = cpq_call(cfg, "GET", "/config", token=admin_token)
    if status2 != 200 or not isinstance(config, dict):
        fail(f"GET /config after the 403 returned HTTP {status2}")
    if config.get("scenario") != "happy":
        fail(f"scenario changed after the rejected PM write: {config.get('scenario')!r} — expected 'happy'")
    ok("scenario unchanged after the rejected write (still 'happy')")


def check_happy_submission(cfg: dict[str, str], admin_token: str) -> dict[str, Any]:
    step("3. Admin happy submission → 201 recorded with the order id; one order at the stub")
    idem_key = f"deploy-verify-happy-{uuid.uuid4().hex[:8]}"
    status, record, headers = cpq_call(
        cfg, "POST", "/submissions", token=admin_token, body={"channel": "sync"}, idempotency_key=idem_key
    )
    if status != 201:
        fail(f"happy submission returned HTTP {status} — expected 201: {tmf_error_detail(record)}")
    if not isinstance(record, dict):
        fail(f"happy submission response is not a record: {str(record)[:200]}")
    if record.get("status") != "completed":
        fail(f"happy submission status={record.get('status')!r} — expected 'completed'")
    if record.get("responseStatus") != 201:
        fail(f"happy submission responseStatus={record.get('responseStatus')!r} — expected 201")
    order_id = str(record.get("orderId") or "")
    if not order_id:
        fail(f"happy submission recorded no orderId: {str(record)[:200]}")
    if record.get("attempts") != 1:
        fail(f"happy submission attempts={record.get('attempts')!r} — expected 1")
    request = record.get("request") or {}
    places = request.get("place") if isinstance(request, dict) else None
    if not isinstance(places, list) or len(places) != 3:
        fail(f"happy submission request.place has {places if isinstance(places, list) else 'no'} entries — expected 3 (three sites)")
    external_id = str(record.get("externalId") or "")
    if not external_id:
        fail(f"happy submission recorded no externalId: {str(record)[:200]}")
    ok(f"happy submission → 201 completed, orderId={order_id}, attempts=1, 3 place entries, externalId={external_id}")

    # One order at the stub for this identity.
    stub_order = get_stub_order(cfg, external_id)
    if stub_order is None:
        fail(f"no order with externalId={external_id} found at the stub receiver ({STUB_ORDERS_TABLE})")
    if stub_order["orderId"] != order_id:
        fail(f"stub order id {stub_order['orderId']!r} != submission orderId {order_id!r}")
    ok(f"exactly one order at the stub for externalId={external_id} (orderId={order_id})")
    return {
        "id": str(record.get("id", "")),
        "orderId": order_id,
        "externalId": external_id,
        "idem_key": idem_key,
    }


def check_idempotent_resubmit(cfg: dict[str, str], admin_token: str, first: dict[str, Any]) -> None:
    step("4. Re-submit the same control Idempotency-Key → original result, one order at the stub")
    # Replay the happy submission's OWN control Idempotency-Key — the control
    # layer's idempotency proof (the IdempotencyGateway returns the stored
    # original result; the handler — counter increment + target call — does not
    # run again, so no second submission and no second order is created).
    idem_key = first["idem_key"]
    status, replay, _ = cpq_call(
        cfg, "POST", "/submissions", token=admin_token, body={"channel": "sync"}, idempotency_key=idem_key
    )
    if status != 201:
        fail(f"idempotent replay returned HTTP {status} — expected 201 (original result): {tmf_error_detail(replay)}")
    if not isinstance(replay, dict):
        fail(f"idempotent replay response is not a record: {str(replay)[:200]}")
    if str(replay.get("id", "")) != first["id"]:
        fail(f"idempotent replay created a SECOND submission ({replay.get('id')!r} != {first['id']!r})")
    if str(replay.get("orderId") or "") != first["orderId"]:
        fail(f"idempotent replay orderId={replay.get('orderId')!r} != original {first['orderId']!r}")
    ok(f"idempotent replay returned the original result (same submission id={first['id']}, orderId={first['orderId']})")

    # Still exactly one order at the stub for the happy identity.
    stub_order = get_stub_order(cfg, first["externalId"])
    if stub_order is None:
        fail(f"no order with externalId={first['externalId']} found at the stub after the replay")
    if stub_order["orderId"] != first["orderId"]:
        fail(f"stub order id {stub_order['orderId']!r} != {first['orderId']!r} after the replay")
    ok(f"still exactly one order at the stub for externalId={first['externalId']}")


def check_invalid_payload(cfg: dict[str, str], admin_token: str) -> None:
    step("5. invalid-payload scenario → recorded 400 naming the item, no retry")
    status, _, _ = cpq_call(cfg, "PUT", "/scenario", token=admin_token, body={"scenario": "invalid-payload"})
    if status != 200:
        fail(f"PUT /scenario invalid-payload returned HTTP {status}: {tmf_error_detail(_)}")
    idem_key = f"deploy-verify-invalid-{uuid.uuid4().hex[:8]}"
    status2, record, _ = cpq_call(
        cfg, "POST", "/submissions", token=admin_token, body={"channel": "sync"}, idempotency_key=idem_key
    )
    if status2 != 201:
        fail(f"invalid-payload submission returned HTTP {status2} — expected 201 (recorded outcome): {tmf_error_detail(record)}")
    if not isinstance(record, dict):
        fail(f"invalid-payload response is not a record: {str(record)[:200]}")
    if record.get("status") != "rejected":
        fail(f"invalid-payload status={record.get('status')!r} — expected 'rejected'")
    if record.get("responseStatus") != 400:
        fail(f"invalid-payload responseStatus={record.get('responseStatus')!r} — expected 400")
    if record.get("attempts") != 1:
        fail(f"invalid-payload attempts={record.get('attempts')!r} — expected 1 (a 4xx is non-retryable)")
    response_body = record.get("responseBody") or {}
    message = str(response_body.get("message", "")) if isinstance(response_body, dict) else ""
    if "productOrderItem" not in message:
        fail(f"invalid-payload responseBody.message does not name the offending item: {message!r}")
    ok(f"invalid-payload → recorded rejected/400, attempts=1, message names the item: {message!r}")


def check_downstream_error(cfg: dict[str, str], admin_token: str) -> None:
    step("6. downstream-error at 100% failure → retries with the same key, every attempt recorded")
    status, _, _ = cpq_call(
        cfg, "PUT", "/config", token=admin_token,
        body={"scenario": "downstream-error", "failureRate": 100},
    )
    if status != 200:
        fail(f"PUT /config downstream-error returned HTTP {status}: {tmf_error_detail(_)}")
    idem_key = f"deploy-verify-retry-{uuid.uuid4().hex[:8]}"
    status2, record, _ = cpq_call(
        cfg, "POST", "/submissions", token=admin_token, body={"channel": "sync"}, idempotency_key=idem_key
    )
    if status2 != 201:
        fail(f"downstream-error submission returned HTTP {status2} — expected 201 (recorded outcome): {tmf_error_detail(record)}")
    if not isinstance(record, dict):
        fail(f"downstream-error response is not a record: {str(record)[:200]}")
    if record.get("status") != "failed":
        fail(f"downstream-error status={record.get('status')!r} — expected 'failed'")
    attempts = record.get("attempts")
    if attempts != 3:
        fail(f"downstream-error attempts={attempts!r} — expected 3 (the retry policy's maxAttempts)")
    attempt_log = record.get("attemptLog")
    if not isinstance(attempt_log, list) or len(attempt_log) != 3:
        fail(f"downstream-error attemptLog has {len(attempt_log) if isinstance(attempt_log, list) else 'no'} entries — expected 3")
    # Every attempt is an injected synthetic failure, and the record carries the
    # single stable target-facing identity the retries reuse (design §5.2 — the
    # attempt log records outcome/latency/injected, not a per-attempt identity).
    injected = [bool(a.get("injected")) for a in attempt_log if isinstance(a, dict)]
    if not all(injected):
        fail(f"downstream-error attempts are not all injected: {injected}")
    external_id = str(record.get("externalId") or "")
    idem_key = str(record.get("idempotencyKey") or "")
    if not external_id or not idem_key:
        fail(f"downstream-error record is missing the stable identity: externalId={external_id!r}, idempotencyKey={idem_key!r}")
    ok(f"downstream-error → failed, attempts=3, all injected, stable identity reused (externalId={external_id})")


def check_async_channel(cfg: dict[str, str], admin_token: str) -> None:
    step("7. async (SQS) mode → channel marker + acceptance recorded")
    status, _, _ = cpq_call(
        cfg, "PUT", "/config", token=admin_token,
        body={
            "scenario": "happy",
            "failureRate": None,
            "channel": {"mode": "async", "kind": "sqs", "target": cfg["queue_url"]},
        },
    )
    if status != 200:
        fail(f"PUT /config async channel returned HTTP {status}: {tmf_error_detail(_)}")
    idem_key = f"deploy-verify-async-{uuid.uuid4().hex[:8]}"
    status2, record, _ = cpq_call(
        cfg, "POST", "/submissions", token=admin_token, body={"channel": "async"}, idempotency_key=idem_key
    )
    if status2 != 201:
        fail(f"async submission returned HTTP {status2} — expected 201: {tmf_error_detail(record)}")
    if not isinstance(record, dict):
        fail(f"async response is not a record: {str(record)[:200]}")
    if record.get("channel") != "async":
        fail(f"async submission channel={record.get('channel')!r} — expected 'async'")
    acceptance = record.get("responseBody") or {}
    if not isinstance(acceptance, dict) or acceptance.get("accepted") is not True:
        fail(f"async submission recorded no AsyncAcceptance(accepted=true): {str(record.get('responseBody'))[:200]}")
    if acceptance.get("channel") != "sqs":
        fail(f"async acceptance channel={acceptance.get('channel')!r} — expected 'sqs'")
    if not acceptance.get("messageId"):
        fail("async acceptance recorded no messageId")
    ok(f"async submission → channel=async, SQS acceptance recorded (messageId={acceptance.get('messageId')})")


# ---------------------------------------------------------------------------
# add-intake-routing-and-agreement (deploy-4): the agreement-path + mis-routed
# flows (design › Migration Plan step 4; docs/demo/add-intake-routing-and-
# agreement.md; mirrors scripts/smoke-test.mjs runAgreementChecks)
# ---------------------------------------------------------------------------


def _submit_template(cfg: dict[str, str], admin_token: str, template_id: str) -> dict[str, Any]:
    """Submit one template through the simulator (sync channel) and return the
    terminal submission record. Sync submissions are processed inline — the 201
    record already carries the terminal state; poll briefly for a pending one."""
    idem_key = f"deploy-verify-{template_id}-{uuid.uuid4().hex[:8]}"
    status, record, _ = cpq_call(
        cfg,
        "POST",
        "/submissions",
        token=admin_token,
        body={"channel": "sync", "templateId": template_id},
        idempotency_key=idem_key,
    )
    if status != 201:
        fail(f"submission {template_id} returned HTTP {status} — expected 201: {tmf_error_detail(record)}")
    if not isinstance(record, dict):
        fail(f"submission {template_id} response is not a record: {str(record)[:200]}")
    deadline = time.monotonic() + 60
    while (
        record.get("status") not in ("completed", "failed", "rejected")
        and time.monotonic() < deadline
    ):
        time.sleep(2)
        status2, fetched, _ = cpq_call(
            cfg, "GET", f"/submissions/{record['id']}", token=admin_token
        )
        if status2 == 200 and isinstance(fetched, dict):
            record = fetched
    return record


def check_agreement_path_flows(cfg: dict[str, str], admin_token: str) -> None:
    """7b. The agreement-path + mis-routed flows against the REAL
    product-ordering intake edge (add-intake-routing-and-agreement deploy-4).

    Skipped (with a note) when the ProductOrdering stack is absent from the
    outputs. The simulator's targetUrl is pointed at ProductOrdering for the
    two submission checks and restored to the stub afterwards (config-only
    seam, no deploy):

    - the MIS-ROUTED submission (``tpl-misrouted-12site`` — 12 sites, no
      agreement reference) is REJECTED with the TMF 400 IntakeRoutingRejected
      naming the fired site-count rule (recorded, never retried);
    - the AGREEMENT-PATH submission (``tpl-agreement-5site`` — carries
      agreementReference → agr-1, quantity within the contracted value) is
      ACCEPTED: the order records intakePath=agreement + the reference.
    """
    po_url = cfg.get("product_ordering_url")
    if not po_url:
        print(
            "  - skipping the agreement-path flows (no Galaxy-dev-ProductOrdering "
            "ApiEndpoint in the outputs — deploy it or pass --product-ordering-url)"
        )
        return
    step("7b. Agreement-path + mis-routed flows against product-ordering (deploy-4)")

    # Point the simulator at the real intake edge (config-only seam).
    status, config, _ = cpq_call(
        cfg, "PUT", "/config", token=admin_token, body={"targetUrl": po_url}
    )
    if status != 200:
        fail(f"PUT /config targetUrl (product-ordering) returned HTTP {status}: {tmf_error_detail(config)}")

    # Seed the demo agreements (idempotent — get-or-create; agr-1 active).
    status, seeded, _ = cpq_call(
        cfg, "POST", "/seed", token=admin_token, idempotency_key=f"deploy-verify-seed-{uuid.uuid4().hex[:8]}"
    )
    if status >= 300:
        fail(f"POST /seed returned HTTP {status}: {tmf_error_detail(seeded)}")
    ok(f"demo agreements seeded (agreementsSeeded={seeded.get('agreementsSeeded') if isinstance(seeded, dict) else '?'})")

    # Mis-routed: 12 sites, no agreement reference → the site-count rule fires.
    record = _submit_template(cfg, admin_token, "tpl-misrouted-12site")
    body = record.get("responseBody") if isinstance(record.get("responseBody"), dict) else {}
    if not (
        record.get("status") == "rejected"
        and record.get("responseStatus") == 400
        and body.get("reason") == "IntakeRoutingRejected"
    ):
        fail(
            f"mis-routed submission expected recorded 400 IntakeRoutingRejected, got "
            f"status={record.get('status')!r} responseStatus={record.get('responseStatus')!r} "
            f"body={tmf_error_detail(record.get('responseBody'))}"
        )
    ok(
        "mis-routed 12-site submission → recorded rejected (400 IntakeRoutingRejected: "
        f"{str(body.get('message', ''))[:120]})"
    )

    # Agreement path: reference → agr-1, quantity within the contracted value.
    record = _submit_template(cfg, admin_token, "tpl-agreement-5site")
    body = record.get("responseBody") if isinstance(record.get("responseBody"), dict) else {}
    reference = body.get("agreementReference") if isinstance(body.get("agreementReference"), dict) else {}
    if not (
        record.get("status") == "completed"
        and isinstance(record.get("orderId"), str)
        and record.get("orderId") != ""
        and body.get("intakePath") == "agreement"
        and reference.get("id") == "agr-1"
    ):
        fail(
            f"agreement-path submission expected completed order with intakePath=agreement + agr-1, got "
            f"status={record.get('status')!r} orderId={record.get('orderId')!r} "
            f"responseStatus={record.get('responseStatus')!r} body={tmf_error_detail(record.get('responseBody'))}"
        )
    ok(
        f"agreement-path submission → completed, order {record.get('orderId')} recorded "
        "intakePath=agreement + agreementReference agr-1"
    )

    # Restore the environment (leave it pointed at the stub).
    status, _, _ = cpq_call(
        cfg, "PUT", "/config", token=admin_token, body={"targetUrl": cfg["stub_url"]}
    )
    if status != 200:
        fail(f"PUT /config targetUrl (restore) returned HTTP {status}: expected 200")
    ok(f"targetUrl restored to the stub receiver ({cfg['stub_url']})")


def check_invalid_config(cfg: dict[str, str], admin_token: str) -> None:
    step("8. Invalid config (failureRate 150) → 400, previous configuration still in effect")
    status, body, _ = cpq_call(cfg, "PUT", "/config", token=admin_token, body={"failureRate": 150})
    if status != 400:
        fail(f"PUT /config failureRate=150 returned HTTP {status} — expected 400: {tmf_error_detail(body)}")
    ok(f"PUT /config failureRate=150 → 400: {tmf_error_detail(body)}")
    # The previous configuration remains in effect.
    status2, config, _ = cpq_call(cfg, "GET", "/config", token=admin_token)
    if status2 != 200 or not isinstance(config, dict):
        fail(f"GET /config after the rejected write returned HTTP {status2}")
    if config.get("failureRate") is not None:
        fail(f"failureRate changed after the rejected write: {config.get('failureRate')!r} — expected null (previous kept)")
    if not config.get("targetUrl"):
        fail("targetUrl was cleared by the rejected write — expected it still set (previous kept)")
    ok("previous configuration still in effect (failureRate null, targetUrl set)")


def check_reset(cfg: dict[str, str], admin_token: str) -> None:
    step("9. Reset → empty collection, X-Total-Count 0")
    status, result, _ = cpq_call(
        cfg, "POST", "/reset", token=admin_token, idempotency_key=f"deploy-verify-reset-{uuid.uuid4().hex[:8]}"
    )
    if status != 200:
        fail(f"POST /reset returned HTTP {status} — expected 200: {tmf_error_detail(result)}")
    if not isinstance(result, dict) or result.get("configRestored") is not True:
        fail(f"reset did not report configRestored=true: {str(result)[:200]}")
    ok(f"reset → 200 (submissionsCleared={result.get('submissionsCleared')}, configRestored=true)")
    status2, _, headers = cpq_call(cfg, "GET", "/submissions?limit=10", token=admin_token)
    if status2 != 200:
        fail(f"GET /submissions after reset returned HTTP {status2}")
    total = headers.get("X-Total-Count") or headers.get("x-total-count")
    if total != "0":
        fail(f"GET /submissions X-Total-Count={total!r} after reset — expected '0'")
    ok("GET /submissions after reset → X-Total-Count: 0")


def point_target_at_stub(cfg: dict[str, str], admin_token: str) -> None:
    step("Point the simulator's targetUrl at the stub receiver (config-only seam; change-9 repoint)")
    status, config, _ = cpq_call(
        cfg, "PUT", "/config", token=admin_token, body={"targetUrl": cfg["stub_url"]}
    )
    if status != 200:
        fail(f"PUT /config targetUrl returned HTTP {status} — expected 200: {tmf_error_detail(config)}")
    ok(f"targetUrl pointed at the stub receiver ({cfg['stub_url']})")


def normalize_config(cfg: dict[str, str], admin_token: str) -> None:
    """Reset the scenario/failure-rate/channel to the seeded defaults so the
    script is re-runnable after an interrupted run (an earlier failed run can
    leave ``scenario: invalid-payload`` behind, which check 2's
    "scenario unchanged" assertion would misread as a failed 403 check).
    The targetUrl is handled by ``point_target_at_stub``."""
    status, config, _ = cpq_call(
        cfg,
        "PUT",
        "/config",
        token=admin_token,
        body={"scenario": "happy", "failureRate": None, "channel": {"mode": "sync"}},
    )
    if status != 200:
        fail(f"PUT /config normalization returned HTTP {status} — expected 200: {tmf_error_detail(config)}")
    ok("scenario/failure-rate/channel normalized to the seeded defaults (happy / null / sync)")


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="demo-cpq-simulator.py",
        description="Galaxy CPQ-simulator deploy verification (add-cpq-simulator task 9.2 + "
        "add-intake-routing-and-agreement deploy-4): "
        "401 / 403 / happy 201 / idempotent re-submit / invalid-payload 400 / downstream-error retries / "
        "async marker / agreement-path + mis-routed flows / invalid config 400 / reset / point targetUrl at the stub.",
        epilog="Config: CLI flags, else infra/cdk-outputs.dev.json "
        "(Galaxy-dev-CpqSimulator + Galaxy-dev-OrderIntakeStub + Galaxy-dev-Identity; "
        "Galaxy-dev-ProductOrdering optional — the agreement-path flows skip when absent).",
    )
    parser.add_argument("--api-url", help="CPQ simulator control-API URL (else CpqSimulator ApiEndpoint output)")
    parser.add_argument("--stub-url", help="order-intake stub API URL (else OrderIntakeStub ApiEndpoint output)")
    parser.add_argument("--queue-url", help="order-intake stub SQS queue URL (else OrderIntakeStub QueueUrl output)")
    parser.add_argument("--web-client-id", help="web client id (else UserPoolClientId output)")
    parser.add_argument("--domain", help="Cognito domain (else UserPoolDomain output)")
    parser.add_argument(
        "--product-ordering-url",
        help="product-ordering API URL for the agreement-path flows (else ProductOrdering ApiEndpoint output; "
        "the flows skip when absent)",
    )
    parser.add_argument("--region", default="us-east-2", help="AWS region (default: us-east-2)")
    parser.add_argument("--allow-url", action="store_true", help="bypass the TM-03 URL guard (local testing only)")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    print("Galaxy CPQ-simulator deploy verification (add-cpq-simulator task 9.2)")
    try:
        cfg = resolve_config(args)
    except ConfigError as exc:
        print(f"\nconfig error: {exc}", file=sys.stderr)
        return 2
    print(f"  simulator API: {cfg['api_url']}")
    print(f"  stub API:      {cfg['stub_url']}")
    print(f"  stub queue:    {cfg['queue_url']}")

    try:
        # Secrets + sign-in (read at run time; never hard-coded — TM-06).
        admin_token = sign_in(cfg, ADMIN_USERNAME, _secret(cfg, ADMIN_PASSWORD_SECRET))
        pm_token = sign_in(cfg, PM_USERNAME, _secret(cfg, PM_PASSWORD_SECRET))
        ok("signed in as galaxy-admin and galaxy-pm (passwords read from Secrets Manager)")

        # Setup: point the simulator at the stub (fail-safe default is null)
        # and normalize the scenario config (re-runnability after an interrupted
        # run).
        point_target_at_stub(cfg, admin_token)
        normalize_config(cfg, admin_token)

        check_unauthenticated_401(cfg)
        check_non_admin_403(cfg, pm_token, admin_token)
        first = check_happy_submission(cfg, admin_token)
        check_idempotent_resubmit(cfg, admin_token, first)
        check_invalid_payload(cfg, admin_token)
        check_downstream_error(cfg, admin_token)
        check_async_channel(cfg, admin_token)
        # add-intake-routing-and-agreement (deploy-4): the agreement-path +
        # mis-routed flows against the real product-ordering edge (skipped
        # when the ProductOrdering stack is absent from the outputs).
        check_agreement_path_flows(cfg, admin_token)
        check_invalid_config(cfg, admin_token)
        check_reset(cfg, admin_token)

        # Leave the environment pointed at the stub (ready for task 7.5).
        point_target_at_stub(cfg, admin_token)
    except VerifyError as exc:
        print(f"\n✗ verification failed: {exc}", file=sys.stderr)
        return 1
    except ConfigError as exc:
        print(f"\nconfig error: {exc}", file=sys.stderr)
        return 2
    except (KeyboardInterrupt, EOFError):
        print("\ninterrupted.", file=sys.stderr)
        return 2

    print("\n══ CPQ-simulator deploy verification complete: 401 / 403 / happy 201 / "
          "idempotent re-submit / invalid-payload 400 / downstream-error retries / "
          "async marker / agreement-path + mis-routed flows / invalid config 400 / "
          "reset / targetUrl pointed ✓")
    return 0


if __name__ == "__main__":
    sys.exit(main())
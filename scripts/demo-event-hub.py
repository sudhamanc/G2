#!/usr/bin/env python3
"""Galaxy Act 4 demo — the event hub (add-event-hub task 6.4).

Two stories live in this script:

- the **Act 4 story** (default run) — the delivered add-event-hub demo below;
- the **fix-story legs** (``--fix-story``) — the fix-event-hub-followups story
  (docs/demo/fix-event-hub-followups.md, deploy task 8.2): register a listener
  with an ``eventType`` filter (the m-0082 case) → publish a matching event
  immediately → delivered; unregister → the bus carries **no** leftover rule;
  re-register with a different query → delivered. Total runtime ~3 minutes
  (no dead-letter or sweeper waits); exit 0 means the story passed.

The Act 4 story plays the demo story from the proposal end to end against a
deployed dev environment:

1. **Register a listener** (operator token) — ``POST /hub`` with
   ``callback=sqs:demo-consumer`` and ``query=component=demo``. Idempotent
   across runs: a ``409`` (one-active-per-consumer) reuses the existing
   registration.
2. **Publish a matching event** — ``aws lambda invoke`` on the demo publisher
   (IAM-authenticated; no function URL — TM-02), ``mode=normal``. The publisher
   writes a ``demo_outbox`` row and publishes via the hub boundary as
   ``urn:galaxy:demo`` (D10).
3. **Show delivery** — the demo consumer processes the event (observed via the
   consumer's CloudWatch Logs; the ESM races the script for the queue, so the
   script never receives from it).
4. **Poison the consumer** — put the fault-flag item in
   ``galaxy-event-demo-faults``; publish another event. The consumer releases
   its dedupe claim and fails; after ``maxReceiveCount`` 5 receives the message
   dead-letters (observed via the hub's ``GET /deadLetter``).
5. **List / inspect the dead-letter** — ``GET /deadLetter`` + ``GET
   /deadLetter/{id}`` (the operations-cockpit surface).
6. **Fix the consumer** — delete the fault flag (data, not a feature flag).
7. **Redrive** — ``POST /deadLetter/{id}/redrive``; the message returns to the
   source queue and is reprocessed (the claim was released on fault).
8. **Show processing + dedupe skip** — the redriven message is processed; then
   the same message body is resent to the queue and the consumer skips it
   (the dedupe claim exists — "no double effect").
9. **sweeper-demo recovery** — invoke the publisher with ``mode=sweeper-demo``
   (the immediate publish is skipped); the scheduled sweeper recovers the row.
10. **Unauthenticated 401** — ``GET /hub`` with no token → TMF-shaped 401.
11. **Unbound-source 403** — the demo M2M client publishes under a ``source``
    it is not bound to (``urn:galaxy:product-ordering``) → TMF 403 (D10 /
    threat-model TM-01).

Configuration is resolved from CLI flags, then ``infra/cdk-outputs.dev.json``
(``Galaxy-dev-EventHub``: ``EventHubApiUrl``, ``DemoPublisherFunctionName``,
``DemoConsumerFunctionName``, ``DemoFaultsTableName``; ``Galaxy-dev-Identity``:
``M2MClientId``, ``UserPoolDomain``).

The API URL is guarded like the smoke test (TM-03): only https endpoints on
``*.execute-api.us-east-2.amazonaws.com`` are accepted; ``--allow-url``
overrides for local testing only.

Dependencies: Python 3.13 standard library only, except ``boto3`` which is
imported lazily for the AWS-side steps (lambda invoke, dynamodb fault flag,
cloudwatch logs, sqs resend, secrets manager). Run from a uv environment that
has boto3, e.g.::

    uv run --with boto3 python scripts/demo-event-hub.py

The operator token is the delivered admin user (``adminFullAccess`` covers
every hub operation; the ``eventOperator`` group is the binding the HLD asks
for, ready for assignment without admin). Provide it via ``--admin-token`` or
``GALAXY_DEMO_ADMIN_TOKEN``.

Exit codes:
    0 — the demo completed and every assertion passed
    1 — a demo step failed (assertion or unexpected HTTP status)
    2 — usage/config error (missing outputs, token refused, bad URL)
"""

from __future__ import annotations

import argparse
import json
import os
import re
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
EVENT_HUB_STACK = "Galaxy-dev-EventHub"
IDENTITY_STACK = "Galaxy-dev-Identity"

#: The deployed API base path (contract › servers; TMF688 v4).
API_BASE = "/tmf-api/event/v4"

#: The demo consumer's identity (queue name + dedupe key prefix + fault flag).
CONSUMER_ID = "demo-consumer"
FAULT_KEY = "demo-consumer-poison"
DELIVERY_QUEUE = "galaxy-eventhub-demo-consumer"

#: The hub's deterministic rule-name prefix (provisioning.rule_name_for:
#: ``galaxy-eventhub-<consumerId>``) — the fix-story rule-gone check targets
#: ``galaxy-eventhub-demo-consumer``.
RULE_PREFIX = "galaxy-eventhub-"

#: The fix-story event types (docs/demo/fix-event-hub-followups.md): the
#: m-0082 shape the registration query filters on, and the *different* query
#: the re-registration leg uses to prove clean reuse.
FIX_EVENT_TYPE_ORDER = "ProductOrderStateChangeEvent"
FIX_EVENT_TYPE_SPEC = "ProductSpecificationStateChangeEvent"

#: The delivered M2M client secret (read at run time for the 403 proof).
M2M_SECRET_NAME = "galaxy/dev/identity/m2m-client-secret"

#: TM-03 URL guard (same policy as scripts/smoke-test.mjs).
ALLOWED_HOST_PATTERN = "execute-api.us-east-2.amazonaws.com"

REQUEST_TIMEOUT_S = 15

#: Polling timeouts. The dead-letter flow is inherently slow: 5 failed receives
#: × the 60 s visibility timeout ≈ 5–6 min before the message dead-letters.
LOG_POLL_TIMEOUT_S = 240
LOG_POLL_INTERVAL_S = 5
DLQ_POLL_TIMEOUT_S = 900
DLQ_POLL_INTERVAL_S = 15
SWEEPER_POLL_TIMEOUT_S = 360


class DemoError(Exception):
    """A demo step failed (exit 1)."""


class ConfigError(Exception):
    """Usage/config problem (exit 2)."""


# ---------------------------------------------------------------------------
# Config resolution
# ---------------------------------------------------------------------------


def load_outputs() -> dict[str, Any]:
    """The EventHub + Identity stack outputs from the deploy outputs file."""
    if not OUTPUTS_FILE.exists():
        raise ConfigError(
            f"outputs file not found: {OUTPUTS_FILE}\n"
            f"Deploy first (npx cdk deploy Galaxy-dev-EventHub "
            f"--outputs-file infra/cdk-outputs.dev.json) or pass the CLI flags."
        )
    try:
        data = json.loads(OUTPUTS_FILE.read_text())
    except json.JSONDecodeError as exc:
        raise ConfigError(f"outputs file is not valid JSON: {exc}") from exc
    hub = data.get(EVENT_HUB_STACK)
    if not hub:
        raise ConfigError(
            f"outputs file has no '{EVENT_HUB_STACK}' stack — deploy it first."
        )
    identity = data.get(IDENTITY_STACK) or {}
    return {"hub": hub, "identity": identity}


def resolve_config(args: argparse.Namespace) -> dict[str, str]:
    outputs: dict[str, Any] = {"hub": {}, "identity": {}}
    if OUTPUTS_FILE.exists():
        try:
            outputs = load_outputs()
        except ConfigError:
            outputs = {"hub": {}, "identity": {}}  # CLI flags may cover everything.

    hub = outputs["hub"]
    identity = outputs["identity"]

    def pick(flag: str, key: str, label: str, source: dict[str, Any]) -> str:
        value = getattr(args, flag, None) or source.get(key)
        if not value:
            raise ConfigError(
                f"missing {label}: pass --{flag} or deploy so "
                f"{OUTPUTS_FILE.name} contains {key}."
            )
        return str(value)

    api_url = pick("api_url", "EventHubApiUrl", "event-hub API URL", hub)
    assert_allowed_url(api_url, args.allow_url)
    domain = pick("domain", "UserPoolDomain", "Cognito domain", identity)
    if ".amazoncognito.com" not in domain:
        domain = f"{domain}.auth.{args.region}.amazoncognito.com"
    return {
        "api_url": api_url.rstrip("/"),
        # The EventBridge custom bus (the fix-story rule-gone check needs it);
        # the stack output is authoritative, the default matches config.py.
        "event_bus": str(hub.get("EventBusName") or "galaxy-events"),
        "publisher_function": pick(
            "publisher_function",
            "DemoPublisherFunctionName",
            "demo publisher function",
            hub,
        ),
        "consumer_function": pick(
            "consumer_function",
            "DemoConsumerFunctionName",
            "demo consumer function",
            hub,
        ),
        "faults_table": pick(
            "faults_table", "DemoFaultsTableName", "demo faults table", hub
        ),
        "m2m_client_id": pick(
            "m2m_client_id", "M2MClientId", "M2M client id", identity
        ),
        "domain": domain,
        "region": args.region,
    }


def assert_allowed_url(url: str, allow_url: bool) -> None:
    if allow_url:
        print("  ! URL guard bypassed via --allow-url (local testing only)")
        return
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme != "https":
        raise ConfigError(
            f"TM-03 URL guard: only https:// URLs are accepted, got '{url}'."
        )
    host = parsed.hostname or ""
    if not host.endswith("." + ALLOWED_HOST_PATTERN) and host != ALLOWED_HOST_PATTERN:
        raise ConfigError(
            f"TM-03 URL guard: host '{host}' is not an API Gateway endpoint in "
            f"us-east-2 (*.{ALLOWED_HOST_PATTERN}). Pass --allow-url to override "
            f"(local testing only)."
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
        raise DemoError(f"could not reach {url}: {exc.reason}") from exc


def api_call(
    cfg: dict[str, str],
    method: str,
    path: str,
    *,
    token: str | None = None,
    body: Any | None = None,
    idempotency_key: str | None = None,
) -> tuple[int, Any, dict[str, str]]:
    """Call the event-hub API; return (status, parsed-body-or-raw, headers)."""
    url = cfg["api_url"] + path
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
    """Best-effort one-line summary of a TMF Error body."""
    if isinstance(body, dict):
        code = body.get("code")
        message = body.get("message")
        reason = body.get("reason")
        return " ".join(str(p) for p in (code, message, reason) if p)
    return str(body)[:200]


# ---------------------------------------------------------------------------
# Display helpers
# ---------------------------------------------------------------------------


def step(title: str) -> None:
    print(f"\n▶ {title}")


def ok(message: str) -> None:
    print(f"  ✓ {message}")


def fail(message: str) -> None:
    raise DemoError(message)


# ---------------------------------------------------------------------------
# AWS-side helpers (boto3 imported lazily — stdlib-only until first use)
# ---------------------------------------------------------------------------


def _boto(service: str, cfg: dict[str, str]) -> Any:
    try:
        import boto3
    except ImportError as exc:
        raise ConfigError(
            "boto3 is required for the AWS-side demo steps; run with "
            "'uv run --with boto3 python scripts/demo-event-hub.py'"
        ) from exc
    return boto3.client(service, region_name=cfg["region"])


def invoke_publisher(
    cfg: dict[str, str], event_type: str, subject: str, mode: str
) -> dict[str, Any]:
    """IAM-authenticated ``aws lambda invoke`` on the demo publisher (TM-02)."""
    lam = _boto("lambda", cfg)
    # The demo event type is order-scoped (its name contains "Order"), so the
    # hub boundary requires the ``orderid`` extension (publish.py rule 4); the
    # demo publisher takes it as input and stamps it on the envelope.
    payload = json.dumps(
        {"eventType": event_type, "subject": subject, "orderid": subject, "mode": mode}
    )
    resp = lam.invoke(
        FunctionName=cfg["publisher_function"],
        Payload=payload,
        InvocationType="RequestResponse",
    )
    if resp.get("FunctionError"):
        err = resp["Payload"].read().decode(errors="replace")
        fail(f"demo publisher invoke failed ({resp['FunctionError']}): {err[:300]}")
    result = json.loads(resp["Payload"].read())
    if not isinstance(result, dict) or "eventId" not in result:
        fail(f"demo publisher returned an unexpected result: {result!r:.200}")
    return result


def put_fault_flag(cfg: dict[str, str]) -> None:
    _boto("dynamodb", cfg).put_item(
        TableName=cfg["faults_table"], Item={"fault_key": {"S": FAULT_KEY}}
    )


def delete_fault_flag(cfg: dict[str, str]) -> None:
    _boto("dynamodb", cfg).delete_item(
        TableName=cfg["faults_table"], Key={"fault_key": {"S": FAULT_KEY}}
    )


def _resolve_consumer_log_group(logs: Any, function_name: str) -> str:
    """Resolve the consumer's CloudWatch log group.

    GalaxyPythonFunction gives each function a *custom* log group, so the
    default ``/aws/lambda/<fn>`` usually does not exist. Try the default
    first; otherwise find the custom group via the function's CDK base name
    (strip the trailing hash, e.g. ``…Function1A2B3C4D-2AbCdEfGhIjKl``).
    """
    default = f"/aws/lambda/{function_name}"
    # Try the default /aws/lambda/<fn> group — but only if it actually exists:
    # describe_log_groups returns an EMPTY list (not an error) for a missing
    # prefix, so the result must be inspected, not just the call.
    try:
        resp = logs.describe_log_groups(logGroupNamePrefix=default)
        for lg in resp.get("logGroups", []):
            if lg.get("logGroupName") == default:
                return default
    except Exception:  # noqa: S112 — fall through to the custom-group search
        pass
    # GalaxyPythonFunction gives each function a *custom* log group; find it via
    # the function's CDK base name (strip the trailing hash like
    # 1A2B3C4D-2AbCdEfGhIjKl) and take the non-/aws/lambda match.
    base = re.sub(r"[A-F0-9]{8}-[A-Za-z0-9]+$", "", function_name)
    if base:
        try:
            resp = logs.describe_log_groups(logGroupNamePrefix=base)
            for lg in resp.get("logGroups", []):
                name = lg.get("logGroupName", "")
                if not name.startswith("/aws/lambda/"):
                    return name
        except Exception:  # noqa: S112
            pass
    return default


def wait_for_consumer_log(
    cfg: dict[str, str],
    event_id: str,
    phrase: str,
    *,
    timeout_s: int = LOG_POLL_TIMEOUT_S,
    start_ms: int | None = None,
) -> bool:
    """Poll the consumer's log group for ``phrase`` on a line carrying ``event_id``.

    The ESM races the script for the delivery queue, so the script never
    receives from it — the consumer's CloudWatch Logs are the non-invasive
    observability surface (the spec's correlation scenarios).
    """
    logs = _boto("logs", cfg)
    log_group = _resolve_consumer_log_group(logs, cfg["consumer_function"])
    if start_ms is None:
        start_ms = int((time.time() - 120) * 1000)
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        try:
            resp = logs.filter_log_events(
                logGroupName=log_group,
                # Quote the id: CloudWatch tokenizes a bare hyphenated UUID and
                # matches nothing; the quoted form is an exact-phrase match.
                filterPattern=f'"{event_id}"',
                startTime=start_ms,
                limit=100,
            )
            for ev in resp.get("events", []):
                if phrase in ev.get("message", ""):
                    return True
        except Exception:  # noqa: S110, BLE001 — log group may not exist yet (the
            # consumer has never been invoked); keep polling rather than fail.
            pass
        time.sleep(LOG_POLL_INTERVAL_S)
    return False


def send_to_delivery_queue(cfg: dict[str, str], body: str) -> None:
    """Resend a captured message body to the delivery queue (dedupe-skip proof)."""
    sqs = _boto("sqs", cfg)
    url = sqs.get_queue_url(QueueName=DELIVERY_QUEUE)["QueueUrl"]
    sqs.send_message(QueueUrl=url, MessageBody=body)


def get_m2m_token(cfg: dict[str, str]) -> str:
    """The demo M2M client's access token (secret read from Secrets Manager)."""
    sm = _boto("secretsmanager", cfg)
    try:
        secret = sm.get_secret_value(SecretId=M2M_SECRET_NAME)["SecretString"]
    except Exception as exc:
        raise ConfigError(
            f"could not read {M2M_SECRET_NAME} from Secrets Manager: {exc}"
        ) from exc
    body = urllib.parse.urlencode(
        {
            "grant_type": "client_credentials",
            "client_id": cfg["m2m_client_id"],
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
        fail(
            f"M2M client-credentials grant failed (HTTP {status}): {raw.decode(errors='replace')[:300]}"
        )
    token = json.loads(raw).get("access_token")
    if not token:
        fail("M2M token response carried no access_token")
    return str(token)


# ---------------------------------------------------------------------------
# Demo steps
# ---------------------------------------------------------------------------


def step_register_listener(cfg: dict[str, str], token: str) -> str:
    step(
        "Register a listener — POST /hub (callback sqs:demo-consumer, query component=demo)"
    )
    status, body, _ = api_call(
        cfg,
        "POST",
        f"{API_BASE}/hub",
        token=token,
        body={"callback": f"sqs:{CONSUMER_ID}", "query": "component=demo"},
        idempotency_key=str(uuid.uuid4()),
    )
    if status == 201:
        reg = body if isinstance(body, dict) else {}
        reg_id = str(reg.get("id", "?"))
        ok(
            f"registered listener {reg_id} (consumerId={reg.get('consumerId', CONSUMER_ID)})"
        )
        return reg_id
    if status == 409:
        # One-active-per-consumer: a previous run registered demo-consumer.
        # Reuse the existing active registration (the demo is idempotent).
        status2, body2, _ = api_call(
            cfg, "GET", f"{API_BASE}/hub?state=active&limit=50", token=token
        )
        if status2 != 200 or not isinstance(body2, list):
            fail(
                f"GET /hub?state=active failed (HTTP {status2}): {tmf_error_detail(body2)}"
            )
        for reg in body2:
            if reg.get("consumerId") == CONSUMER_ID:
                reg_id = str(reg.get("id", "?"))
                ok(
                    f"listener already registered (reused {reg_id}, query={reg.get('query', '?')!r})"
                )
                return reg_id
        fail("409 AlreadyRegistered but no active demo-consumer registration found")
    fail(f"POST /hub returned HTTP {status} — expected 201: {tmf_error_detail(body)}")
    return ""  # unreachable (fail raises)


def publish_and_confirm_delivery(
    cfg: dict[str, str],
    event_type: str,
    subject: str,
    *,
    delivery_message: str,
) -> str:
    """Publish via the demo publisher and confirm the consumer processed it.

    Returns the event id. ``delivery_message`` completes the consumer's ✓
    line (Act 4: "delivery confirmed via consumer logs"; the fix-story's
    re-registration leg: "new query delivers").
    """
    result = invoke_publisher(cfg, event_type, subject, "normal")
    event_id = str(result["eventId"])
    published = result.get("published")
    if published is not True:
        fail(
            f"demo publisher reported published={published!r} — expected True (normal mode)"
        )
    ok(f"published event {event_id} via the hub boundary as urn:galaxy:demo")
    if not wait_for_consumer_log(cfg, event_id, "demo event processed"):
        fail(
            f"consumer did not process event {event_id} within {LOG_POLL_TIMEOUT_S}s "
            f"(no 'demo event processed' log line)"
        )
    ok(f"consumer processed event {event_id} ({delivery_message})")
    return event_id


def step_publish_deliver(cfg: dict[str, str], event_type: str, subject: str) -> str:
    step("Publish a matching event (mode=normal) and show delivery")
    return publish_and_confirm_delivery(
        cfg, event_type, subject, delivery_message="delivery confirmed via consumer logs"
    )


def step_poison_dead_letter(
    cfg: dict[str, str], token: str, event_type: str, subject: str
) -> tuple[str, str, Any]:
    step("Poison the consumer (fault flag) and drive the message to the dead-letter")
    put_fault_flag(cfg)
    ok(f"fault flag set ({FAULT_KEY}) — the consumer will release its claim and fail")
    result = invoke_publisher(cfg, event_type, subject, "normal")
    event_id = str(result["eventId"])
    ok(
        f"published poisoned event {event_id}; awaiting {5} failed receives → dead-letter "
        f"(~5–6 min: 5 × 60 s visibility)"
    )
    deadline = time.monotonic() + DLQ_POLL_TIMEOUT_S
    message: dict[str, Any] | None = None
    while time.monotonic() < deadline:
        status, body, _ = api_call(
            cfg, "GET", f"{API_BASE}/deadLetter?consumerId={CONSUMER_ID}", token=token
        )
        if status == 200 and isinstance(body, list):
            for msg in body:
                msg_body = msg.get("body")
                body_str = (
                    msg_body if isinstance(msg_body, str) else json.dumps(msg_body)
                )
                if event_id in body_str:
                    message = msg if isinstance(msg, dict) else {}
                    break
        if message:
            break
        elapsed = int(DLQ_POLL_TIMEOUT_S - (deadline - time.monotonic()))
        print(f"    … waiting for dead-letter ({elapsed}s elapsed)")
        time.sleep(DLQ_POLL_INTERVAL_S)
    if not message:
        fail(f"event {event_id} did not dead-letter within {DLQ_POLL_TIMEOUT_S}s")
    message_id = str(message.get("id") or message.get("messageId") or "?")
    ok(
        f"message dead-lettered (id={message_id}, "
        f"receiveCount={message.get('approximateReceiveCount', '?')})"
    )
    return event_id, message_id, message.get("body")


def step_inspect_dead_letter(cfg: dict[str, str], token: str, message_id: str) -> None:
    step("Inspect the dead-letter message — GET /deadLetter/{id}")
    status, body, _ = api_call(
        cfg, "GET", f"{API_BASE}/deadLetter/{message_id}", token=token
    )
    if status != 200:
        fail(
            f"GET /deadLetter/{message_id} returned HTTP {status}: {tmf_error_detail(body)}"
        )
    ok(
        f"inspected dead-letter {message_id} "
        f"(consumerId={body.get('consumerId', '?') if isinstance(body, dict) else '?'})"
    )


def step_fix_redrive(
    cfg: dict[str, str], token: str, event_id: str, message_id: str, dlq_body: Any
) -> None:
    step("Fix the consumer (delete the fault flag) and redrive")
    delete_fault_flag(cfg)
    ok(f"fault flag deleted ({FAULT_KEY}) — the consumer is 'fixed'")
    status, body, _ = api_call(
        cfg,
        "POST",
        f"{API_BASE}/deadLetter/{message_id}/redrive",
        token=token,
        idempotency_key=str(uuid.uuid4()),
    )
    if status != 200:
        fail(
            f"POST /deadLetter/{message_id}/redrive returned HTTP {status}: {tmf_error_detail(body)}"
        )
    ok(
        f"redriven (eventId={body.get('eventId', event_id) if isinstance(body, dict) else event_id})"
    )

    # The redriven message is reprocessed (the claim was released on fault).
    if not wait_for_consumer_log(cfg, event_id, "demo event processed"):
        fail(
            f"redriven event {event_id} was not reprocessed within {LOG_POLL_TIMEOUT_S}s"
        )
    ok(f"redriven event {event_id} reprocessed (no double effect)")

    # Dedupe skip: resend the same body; the claim exists → skip.
    if dlq_body is not None:
        body_str = dlq_body if isinstance(dlq_body, str) else json.dumps(dlq_body)
        start_ms = int(time.time() * 1000)
        send_to_delivery_queue(cfg, body_str)
        ok("resent the same message body to the delivery queue (dedupe-skip proof)")
        if not wait_for_consumer_log(
            cfg, event_id, "duplicate event skipped", start_ms=start_ms
        ):
            fail(
                f"redelivery of event {event_id} was not skipped within "
                f"{LOG_POLL_TIMEOUT_S}s (no 'duplicate event skipped' log line)"
            )
        ok("redelivery skipped — the dedupe claim exists (no double effect)")


def step_sweeper_demo(cfg: dict[str, str], event_type: str, subject: str) -> str:
    step(
        "sweeper-demo recovery — the immediate publish is skipped; the sweeper recovers"
    )
    result = invoke_publisher(cfg, event_type, subject, "sweeper-demo")
    event_id = str(result["eventId"])
    if result.get("published") is not False:
        fail(
            f"sweeper-demo mode reported published={result.get('published')!r} — expected False"
        )
    ok(f"published event {event_id} in sweeper-demo mode (row left unpublished)")
    print("    … awaiting the scheduled sweeper (rate(1 minute) + 60 s bounded delay)")
    if not wait_for_consumer_log(
        cfg, event_id, "demo event processed", timeout_s=SWEEPER_POLL_TIMEOUT_S
    ):
        fail(
            f"sweeper did not recover event {event_id} within {SWEEPER_POLL_TIMEOUT_S}s "
            f"(no 'demo event processed' log line)"
        )
    ok(f"sweeper recovered and published event {event_id} (consumer processed it)")
    return event_id


def step_unauthenticated_401(cfg: dict[str, str]) -> None:
    step("Unauthenticated hub call — GET /hub with no token (expect TMF 401)")
    status, body, _ = api_call(cfg, "GET", f"{API_BASE}/hub")  # no token
    if status != 401:
        fail(
            f"unauthenticated GET /hub returned HTTP {status} — expected 401: {tmf_error_detail(body)}"
        )
    if not isinstance(body, dict) or not body.get("code") or not body.get("reason"):
        fail(f"401 body is not TMF-shaped (non-empty code/reason): {body!r:.200}")
    ok(f"GET /hub without a token → 401: {tmf_error_detail(body)}")


def step_unbound_source_403(cfg: dict[str, str]) -> None:
    step(
        "Unbound-source publish — the demo M2M client publishes as product-ordering (expect TMF 403)"
    )
    token = get_m2m_token(cfg)
    ok("obtained the demo M2M token (bound to 'demo' only — D10)")
    correlation_id = str(uuid.uuid4())
    envelope = {
        "specversion": "1.0",
        "id": str(uuid.uuid4()),
        # A source the demo client is NOT bound to (D10 / threat-model TM-01).
        "source": "urn:galaxy:product-ordering",
        "type": "galaxy.product-ordering.ProductOrderStateChangeEvent",
        "subject": "demo-order-403",
        "datacontenttype": "application/json",
        "correlationid": correlation_id,
        "orderid": "demo-order-403",
        "data": {"correlationId": correlation_id, "state": "DEMO"},
    }
    status, body, _ = api_call(
        cfg, "POST", f"{API_BASE}/publish", token=token, body=envelope
    )
    if status != 403:
        fail(
            f"unbound-source publish returned HTTP {status} — expected 403 "
            f"(D10 binding): {tmf_error_detail(body)}"
        )
    ok(f"publish as product-ordering → 403: {tmf_error_detail(body)}")


# ---------------------------------------------------------------------------
# Fix-story legs (fix-event-hub-followups, deploy task 8.2)
#
# docs/demo/fix-event-hub-followups.md — the two guarantees the delivered
# event hub now has: registration is acknowledged only when delivery is
# verified active (the m-0082 case), and unregistration REMOVES the hub-owned
# rule (the m-0093 case). Run with --fix-story (~3 min, no dead-letter or
# sweeper waits).
# ---------------------------------------------------------------------------


def step_fix_clear_existing(cfg: dict[str, str], token: str) -> None:
    """Idempotency leg (doc › Setup): unregister the consumer's existing
    registration before registering the story's own, so a previous run's
    state never breaks a re-run."""
    status, body, _ = api_call(
        cfg, "GET", f"{API_BASE}/hub?state=active&limit=50", token=token
    )
    if status != 200 or not isinstance(body, list):
        fail(
            f"GET /hub?state=active failed (HTTP {status}): {tmf_error_detail(body)}"
        )
    for reg in body:
        if not isinstance(reg, dict) or reg.get("consumerId") != CONSUMER_ID:
            continue
        reg_id = str(reg.get("id", "?"))
        del_status, del_body, _ = api_call(
            cfg, "DELETE", f"{API_BASE}/hub/{reg_id}", token=token
        )
        if del_status not in (204, 404):
            fail(
                f"DELETE /hub/{reg_id} failed (HTTP {del_status}): "
                f"{tmf_error_detail(del_body)}"
            )
        ok(f"pre-existing registration {reg_id} unregistered (idempotent re-run)")


def step_fix_register(cfg: dict[str, str], token: str, event_type: str) -> str:
    """Register with an ``eventType`` filter; the 201 now means delivery is
    verified active (rule ENABLED + canary observed on the probe queue before
    the consumer target was attached). Returns the registration id."""
    status, body, _ = api_call(
        cfg,
        "POST",
        f"{API_BASE}/hub",
        token=token,
        body={"callback": f"sqs:{CONSUMER_ID}", "query": f"eventType={event_type}"},
        idempotency_key=str(uuid.uuid4()),
    )
    if status != 201:
        fail(
            f"POST /hub (query eventType={event_type}) returned HTTP {status} — "
            f"expected 201 (delivery verified active): {tmf_error_detail(body)}"
        )
    reg = body if isinstance(body, dict) else {}
    return str(reg.get("id", "?"))


def step_fix_unregister(cfg: dict[str, str], token: str, reg_id: str) -> None:
    status, body, _ = api_call(
        cfg, "DELETE", f"{API_BASE}/hub/{reg_id}", token=token
    )
    if status != 204:
        fail(
            f"DELETE /hub/{reg_id} returned HTTP {status} — expected 204: "
            f"{tmf_error_detail(body)}"
        )
    ok(f"unregistered listener {reg_id}")


def step_fix_rule_gone(cfg: dict[str, str]) -> None:
    """The bus carries NO rule for the registration — removed, not disabled
    (the m-0093 case). ``describe_rule`` must raise ResourceNotFoundException."""
    try:
        from botocore.exceptions import ClientError
    except ImportError as exc:
        raise ConfigError(
            "boto3 is required for the rule-gone check; run with "
            "'uv run --with boto3 python scripts/demo-event-hub.py --fix-story'"
        ) from exc
    events = _boto("events", cfg)
    rule_name = f"{RULE_PREFIX}{CONSUMER_ID}"
    try:
        events.describe_rule(Name=rule_name, EventBusName=cfg["event_bus"])
    except ClientError as exc:
        code = str(exc.response.get("Error", {}).get("Code", ""))
        if code == "ResourceNotFoundException":
            ok("no delivery rule left on the bus (ResourceNotFoundException)")
            return
        fail(f"describe_rule({rule_name}) failed unexpectedly: {exc}")
    fail(
        f"rule {rule_name} still exists on the bus — unregistration must REMOVE "
        f"the hub-owned rule, not disable it"
    )


def run_fix_story(cfg: dict[str, str], token: str) -> None:
    """The fix-story legs, end to end (docs/demo/fix-event-hub-followups.md)."""
    run_id = uuid.uuid4().hex[:8]

    # Idempotency (doc › Setup): clear any previous run's registration first.
    step_fix_clear_existing(cfg, token)

    # Leg 1 — register with an eventType filter: the m-0082 case.
    step(
        "Register with an eventType filter — the m-0082 case "
        f"(query eventType={FIX_EVENT_TYPE_ORDER})"
    )
    reg_id = step_fix_register(cfg, token, FIX_EVENT_TYPE_ORDER)
    ok(f"registered listener {reg_id} (delivery verified active)")

    # Leg 2 — publish a matching event immediately → delivered.
    step("Publish immediately → delivered")
    publish_and_confirm_delivery(
        cfg,
        FIX_EVENT_TYPE_ORDER,
        f"demo-order-{run_id}-fix",
        delivery_message="delivery confirmed via consumer logs",
    )

    # Leg 3 — unregister → the bus carries no leftover rule.
    step(f"Unregister → the bus carries no leftover rule (DELETE /hub/{reg_id})")
    step_fix_unregister(cfg, token, reg_id)
    step_fix_rule_gone(cfg)

    # Leg 4 — re-register with a different query → delivered.
    step(
        "Re-register with a different query → delivered "
        f"(query eventType={FIX_EVENT_TYPE_SPEC})"
    )
    reg_id_2 = step_fix_register(cfg, token, FIX_EVENT_TYPE_SPEC)
    ok(f"re-registered listener {reg_id_2} (different query)")
    publish_and_confirm_delivery(
        cfg,
        FIX_EVENT_TYPE_SPEC,
        f"demo-spec-{run_id}-fix",
        delivery_message="new query delivers",
    )

    # Cleanup (doc › Cleanup): the legs leave the consumer unregistered with
    # no rule on the bus — no cleanup needed between runs.
    step("Cleanup — unregister the re-registered listener (pristine environment)")
    step_fix_unregister(cfg, token, reg_id_2)
    ok(
        "the consumer is left unregistered with no rule on the bus "
        "(the probe queue drains itself within its 300 s retention)"
    )


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="demo-event-hub.py",
        description="Galaxy Act 4 demo: the event hub — register a listener, publish, "
        "deliver, poison → dead-letter, fix → redrive → dedupe skip, sweeper "
        "recovery, and the unauthenticated 401 / unbound-source 403 proofs. "
        "With --fix-story: the fix-event-hub-followups story instead — register "
        "with an eventType filter → publish immediately → delivered; unregister "
        "→ no rule left on the bus; re-register with a different query → "
        "delivered (~3 min, no dead-letter or sweeper waits).",
        epilog="Operator token: GALAXY_DEMO_ADMIN_TOKEN (the delivered admin user; "
        "adminFullAccess covers every hub operation). Config: CLI flags, else "
        "infra/cdk-outputs.dev.json (Galaxy-dev-EventHub + Galaxy-dev-Identity).",
    )
    parser.add_argument(
        "--fix-story",
        action="store_true",
        help="play only the fix-event-hub-followups story (docs/demo/"
        "fix-event-hub-followups.md): eventType-filtered registration → "
        "immediate delivery → unregister (rule GONE) → re-register with a "
        "different query → delivery. ~3 min; the default run plays Act 4.",
    )
    parser.add_argument(
        "--api-url", help="event-hub HTTP API URL (else EventHubApiUrl output)"
    )
    parser.add_argument(
        "--publisher-function",
        help="demo publisher function name (else DemoPublisherFunctionName)",
    )
    parser.add_argument(
        "--consumer-function",
        help="demo consumer function name (else DemoConsumerFunctionName)",
    )
    parser.add_argument(
        "--faults-table", help="demo faults table name (else DemoFaultsTableName)"
    )
    parser.add_argument(
        "--m2m-client-id", help="M2M client id (else M2MClientId output)"
    )
    parser.add_argument("--domain", help="Cognito domain (else UserPoolDomain output)")
    parser.add_argument(
        "--region", default="us-east-2", help="AWS region (default: us-east-2)"
    )
    parser.add_argument(
        "--admin-token", help="operator access token (else GALAXY_DEMO_ADMIN_TOKEN)"
    )
    parser.add_argument(
        "--allow-url",
        action="store_true",
        help="bypass the TM-03 URL guard (local testing only)",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if args.fix_story:
        print("Galaxy fix-story demo — the event hub (fix-event-hub-followups)")
    else:
        print("Galaxy Act 4 demo — the event hub (add-event-hub)")

    token = args.admin_token or os.environ.get("GALAXY_DEMO_ADMIN_TOKEN", "")
    if not token:
        print(
            "\nconfig error: an operator token is required — pass --admin-token or set "
            "GALAXY_DEMO_ADMIN_TOKEN (the delivered admin user; adminFullAccess covers "
            "every hub operation).",
            file=sys.stderr,
        )
        return 2

    try:
        cfg = resolve_config(args)
    except ConfigError as exc:
        print(f"\nconfig error: {exc}", file=sys.stderr)
        return 2
    print(f"  API:       {cfg['api_url']}")
    print(f"  publisher: {cfg['publisher_function']}")
    print(f"  consumer:  {cfg['consumer_function']}")

    if args.fix_story:
        try:
            run_fix_story(cfg, token)
        except DemoError as exc:
            print(f"\n✗ fix-story failed: {exc}", file=sys.stderr)
            return 1
        except ConfigError as exc:
            print(f"\nconfig error: {exc}", file=sys.stderr)
            return 2
        except (KeyboardInterrupt, EOFError):
            print("\ninterrupted.", file=sys.stderr)
            return 2
        print(
            "\n══ fix-story complete: register (eventType filter, delivery verified "
            "active) → publish immediately → delivered → unregister (rule GONE) → "
            "re-register (different query) → delivered → clean ✓"
        )
        return 0

    run_id = uuid.uuid4().hex[:8]
    event_type = "ProductOrderStateChangeEvent"

    try:
        step_register_listener(cfg, token)

        # 1. publish + delivery
        subject_1 = f"demo-order-{run_id}-a"
        step_publish_deliver(cfg, event_type, subject_1)

        # 2. poison → dead-letter → inspect
        subject_2 = f"demo-order-{run_id}-b"
        poison_event_id, message_id, dlq_body = step_poison_dead_letter(
            cfg, token, event_type, subject_2
        )
        step_inspect_dead_letter(cfg, token, message_id)

        # 3. fix → redrive → processed + dedupe skip
        step_fix_redrive(cfg, token, poison_event_id, message_id, dlq_body)

        # 4. sweeper-demo recovery
        subject_3 = f"demo-order-{run_id}-c"
        step_sweeper_demo(cfg, event_type, subject_3)

        # 5. security proofs
        step_unauthenticated_401(cfg)
        step_unbound_source_403(cfg)
    except DemoError as exc:
        print(f"\n✗ demo failed: {exc}", file=sys.stderr)
        return 1
    except ConfigError as exc:
        print(f"\nconfig error: {exc}", file=sys.stderr)
        return 2
    except (KeyboardInterrupt, EOFError):
        print("\ninterrupted.", file=sys.stderr)
        return 2

    print(
        "\n══ Act 4 complete: register → publish → deliver → poison → dead-letter → "
        "fix → redrive → dedupe skip → sweeper recovery → 401/403 ✓"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())

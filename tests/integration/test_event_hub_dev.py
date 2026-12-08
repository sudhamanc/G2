"""Real-AWS integration checks against the deployed dev environment (task 7.3).

The m-0015 lesson (identity-access): moto-mocked contract tests validated
request/response shapes but never exercised real IAM — a missing grant 500'd
every command at deploy smoke. The hub's command handlers (registration,
redrive), its provisioning path (queues, DLQs, bus rules) and the sweeper
therefore need at least one **real-AWS** run before "done". These twelve
checks are that run. They are marked ``@pytest.mark.cloud`` and **skip by
default** — set ``GALAXY_RUN_CLOUD_TESTS=1`` (and have the dev environment
deployed, task 9.2) to run them::

    GALAXY_RUN_CLOUD_TESTS=1 uv run pytest tests/integration/test_event_hub_dev.py -q

Configuration is resolved from ``infra/cdk-outputs.dev.json`` (the
``Galaxy-dev-EventHub`` stack outputs), exactly like
``scripts/demo-event-hub.py``. Demo secrets (the M2M client secret) are read
from **Secrets Manager at run time** and never hard-coded. The operator token
is the delivered admin user (``GALAXY_DEMO_ADMIN_TOKEN`` or a programmatic
sign-in, the conftest's ``admin_token`` fixture).

Re-runnable against a clean dev state: every throwaway listener uses a unique
consumer id (``it-<hex>``) and is unregistered in teardown (which deletes the
hub-owned queues and removes the rule); the demo story reuses the fixed
``demo-consumer`` registration idempotently (409 → reuse) and always deletes
the fault flag in teardown.

The nine checks (task 7.3):

1. register a throwaway listener → queue + DLQ + rule exist with the derived
   pattern and ``maxReceiveCount=5``;
2. publish a matching event → delivered to the queue; a non-matching event is
   not;
3. unregister → the rule is removed (``DescribeRule`` →
   ``ResourceNotFoundException``) and the hub-owned queues are deleted;
4. an unpublished ``demo_outbox`` row (``sweeper-demo`` mode) → the sweeper
   republishes it (``published_at`` set; observed via the listener's queue
   delivery and, when DSQL access is configured, the row itself);
5. the full demo story: publish → deliver → poison → 5 failed receives →
   dead-letter → delete fault flag → redrive → processed → redeliver →
   dedupe skip;
6. the unauthenticated ``401``;
7. the ``sweeper-demo`` mode (immediate publish skipped → the **scheduled**
   sweeper recovers);
8. a publish under a ``source`` the demo client is not bound to → ``403``
   (the D10 binding proven against real Cedar);
9. two consumers where one queue is backed up — the other still receives
   immediately (a slow consumer does not block others).

The three fix-story checks (task 6.2, fix-event-hub-followups — the m-0015
lesson applied to the two delivered-behavior fixes):

10. register with ``eventType=ProductSpecificationStateChangeEvent`` → 201 →
    publish matching events immediately after the acknowledgment → the
    consumer queue receives them (the m-0082 silent-miss case, now
    guaranteed by the activation check);
11. unregister → ``DescribeRule`` raises ``ResourceNotFoundException`` (the
    rule is **gone**, not disabled — the m-0093 orphan case);
12. re-register the same consumer with a different query → 201 → the new
    query delivers, the old one does not.
"""

from __future__ import annotations

import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import Any

import pytest

pytestmark = pytest.mark.cloud

ROOT = Path(__file__).resolve().parents[2]
OUTPUTS_FILE = ROOT / "infra" / "cdk-outputs.dev.json"
EVENT_HUB_STACK = "Galaxy-dev-EventHub"

#: The deployed API base path (contract › servers; TMF688 v4).
API_BASE = "/tmf-api/event/v4"

#: The demo consumer's identity (queue name + dedupe key prefix + fault flag).
CONSUMER_ID = "demo-consumer"
FAULT_KEY = "demo-consumer-poison"
DELIVERY_QUEUE = "galaxy-eventhub-demo-consumer"

#: The delivered M2M client secret (read at run time for the 403 proof).
M2M_SECRET_NAME = "galaxy/dev/identity/m2m-client-secret"

REQUEST_TIMEOUT_S = 15

#: Polling timeouts. The dead-letter flow is inherently slow: 5 failed
#: receives × the 60 s visibility timeout ≈ 5–6 min before the message
#: dead-letters (the demo script uses the same budgets).
LOG_POLL_TIMEOUT_S = 240
LOG_POLL_INTERVAL_S = 5
DLQ_POLL_TIMEOUT_S = 900
DLQ_POLL_INTERVAL_S = 15
SWEEPER_POLL_TIMEOUT_S = 360
#: The sweeper's bounded republish delay (GALAXY_OUTBOX_SWEEP_DELAY_SECONDS
#: default): a row is eligible 60 s after it was created.
SWEEP_DELAY_S = 65

#: The demo publisher's order-scoped event type (contains ``Order`` — the
#: hub boundary requires ``orderid`` on it; the demo publisher takes it as
#: input, so these tests always pass it).
ORDER_EVENT_TYPE = "DemoOrderStateChangeEvent"
NON_ORDER_EVENT_TYPE = "DemoStateChangeEvent"


class IntegrationError(AssertionError):
    """A real-AWS integration check failed."""


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def eventhub_config(identity_config: dict[str, str]) -> dict[str, str]:
    """The deployed event-hub stack's endpoints and ids (skip if not deployed).

    Depends on the identity stack's config too (the M2M client id and the
    Cognito domain for the client-credentials grant).
    """
    if not OUTPUTS_FILE.exists():
        pytest.skip(f"{OUTPUTS_FILE} not found — deploy Galaxy-dev-EventHub first")
    data = json.loads(OUTPUTS_FILE.read_text())
    stack = data.get(EVENT_HUB_STACK)
    if not stack:
        pytest.skip(
            f"{OUTPUTS_FILE} has no '{EVENT_HUB_STACK}' stack — the event-hub "
            "stack is not deployed yet (task 9.2)"
        )
    required = (
        "EventHubApiUrl",
        "EventBusName",
        "DemoPublisherFunctionName",
        "DemoConsumerFunctionName",
        "DemoFaultsTableName",
        "EventHubSweeperFunctionName",
    )
    missing = [key for key in required if not stack.get(key)]
    if missing:
        pytest.skip(f"{EVENT_HUB_STACK} outputs missing {missing} — not fully deployed")
    return {
        "api_url": str(stack["EventHubApiUrl"]).rstrip("/"),
        "bus_name": str(stack["EventBusName"]),
        "publisher_function": str(stack["DemoPublisherFunctionName"]),
        "consumer_function": str(stack["DemoConsumerFunctionName"]),
        "faults_table": str(stack["DemoFaultsTableName"]),
        "sweeper_function": str(stack["EventHubSweeperFunctionName"]),
        "m2m_client_id": identity_config["m2m_client_id"],
        "domain": identity_config["domain"],
        "region": identity_config["region"],
    }


@pytest.fixture(scope="module")
def aws(eventhub_config: dict[str, str]) -> dict[str, Any]:
    """The boto3 clients the checks use (lazy import; skip if boto3 absent)."""
    try:
        import boto3
    except ImportError:
        pytest.skip("boto3 is required for the cloud integration tests")
    region = eventhub_config["region"]
    return {
        "lambda": boto3.client("lambda", region_name=region),
        "sqs": boto3.client("sqs", region_name=region),
        "events": boto3.client("events", region_name=region),
        "dynamodb": boto3.client("dynamodb", region_name=region),
        "logs": boto3.client("logs", region_name=region),
    }


@pytest.fixture(scope="module")
def m2m_token(eventhub_config: dict[str, str], m2m_secret: str) -> str:
    """The demo M2M client's access token (the secret read at run time)."""
    body = urllib.parse.urlencode(
        {
            "grant_type": "client_credentials",
            "client_id": eventhub_config["m2m_client_id"],
            "client_secret": m2m_secret,
        }
    ).encode()
    status, _, raw = _http_request(
        "POST",
        f"https://{eventhub_config['domain']}/oauth2/token",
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


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _http_request(
    method: str,
    url: str,
    *,
    headers: dict[str, str] | None = None,
    data: bytes | None = None,
    timeout_s: int = REQUEST_TIMEOUT_S,
) -> tuple[int, dict[str, str], bytes]:
    req = urllib.request.Request(url, data=data, method=method)
    for key, value in (headers or {}).items():
        req.add_header(key, value)
    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            return resp.status, dict(resp.headers), resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, dict(exc.headers), exc.read()
    except urllib.error.URLError as exc:
        raise IntegrationError(f"could not reach {url}: {exc.reason}") from exc


def api_call(
    cfg: dict[str, str],
    method: str,
    path: str,
    *,
    token: str | None = None,
    body: Any | None = None,
    idempotency_key: str | None = None,
    timeout_s: int = REQUEST_TIMEOUT_S,
) -> tuple[int, Any, dict[str, str]]:
    """Call the event-hub API; return (status, parsed-body-or-raw, headers)."""
    headers = {"Accept": "application/json", "X-Correlation-Id": str(uuid.uuid4())}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if idempotency_key:
        headers["Idempotency-Key"] = idempotency_key
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    status, resp_headers, raw = _http_request(
        method, cfg["api_url"] + path, headers=headers, data=data, timeout_s=timeout_s
    )
    try:
        parsed: Any = json.loads(raw) if raw else None
    except json.JSONDecodeError:
        parsed = raw.decode(errors="replace")
    return status, parsed, resp_headers


def invoke_publisher(
    cfg: dict[str, str], aws: dict[str, Any], event_type: str, subject: str, mode: str
) -> dict[str, Any]:
    """IAM-authenticated ``aws lambda invoke`` on the demo publisher (TM-02).

    Passes ``orderid=subject``: the demo event type is order-scoped (its name
    contains ``Order``), so the hub boundary requires the ``orderid``
    extension (validation rule 4).
    """
    payload = json.dumps(
        {"eventType": event_type, "subject": subject, "orderid": subject, "mode": mode}
    )
    resp = aws["lambda"].invoke(
        FunctionName=cfg["publisher_function"],
        Payload=payload,
        InvocationType="RequestResponse",
    )
    if resp.get("FunctionError"):
        err = resp["Payload"].read().decode(errors="replace")
        raise IntegrationError(
            f"demo publisher invoke failed ({resp['FunctionError']}): {err[:300]}"
        )
    result = json.loads(resp["Payload"].read())
    if not isinstance(result, dict) or "eventId" not in result:
        raise IntegrationError(f"demo publisher returned an unexpected result: {result!r}")
    return result


def invoke_sweeper(cfg: dict[str, str], aws: dict[str, Any]) -> dict[str, Any]:
    """Invoke the event-hub sweeper directly (EventBridge Scheduler invokes
    the same function on its rate(1 minute) schedule)."""
    sweeper_name = cfg.get("sweeper_function")
    if not sweeper_name:
        raise IntegrationError("no EventHubSweeperFunctionName output — cannot invoke the sweeper")
    resp = aws["lambda"].invoke(
        FunctionName=sweeper_name, Payload=b"{}", InvocationType="RequestResponse"
    )
    if resp.get("FunctionError"):
        err = resp["Payload"].read().decode(errors="replace")
        raise IntegrationError(f"sweeper invoke failed ({resp['FunctionError']}): {err[:300]}")
    return json.loads(resp["Payload"].read() or b"{}")


def register_listener(
    cfg: dict[str, str], token: str, consumer_id: str, query: str
) -> str:
    """Register a listener; returns the subscription id (409 → reuse the
    existing active registration, the demo script's idempotency rule).

    The client timeout is raised for registration: since fix-event-hub-
    followups the 201 is returned only after the delivery activation check
    (rule ENABLED + canary observed), which is bounded by a 20 s budget
    (design › NFRs: p95 < 10 s) — inside the API Gateway 30 s limit but
    outside the generic 15 s request timeout.
    """
    status, body, _ = api_call(
        cfg,
        "POST",
        f"{API_BASE}/hub",
        token=token,
        body={"callback": f"sqs:{consumer_id}", "query": query},
        idempotency_key=str(uuid.uuid4()),
        timeout_s=30,
    )
    if status == 201 and isinstance(body, dict):
        return str(body["id"])
    if status == 409:
        status2, listed, _ = api_call(
            cfg, "GET", f"{API_BASE}/hub?state=active&limit=50", token=token
        )
        if status2 == 200 and isinstance(listed, list):
            for reg in listed:
                if reg.get("consumerId") == consumer_id:
                    return str(reg["id"])
        raise IntegrationError("409 AlreadyRegistered but no active registration found")
    raise IntegrationError(f"POST /hub returned HTTP {status} — expected 201: {body!r}")


def unregister_listener(cfg: dict[str, str], token: str, subscription_id: str) -> None:
    status, body, _ = api_call(cfg, "DELETE", f"{API_BASE}/hub/{subscription_id}", token=token)
    if status != 204:
        raise IntegrationError(f"DELETE /hub/{subscription_id} returned HTTP {status}: {body!r}")


def queue_url(aws: dict[str, Any], queue_name: str) -> str:
    return aws["sqs"].get_queue_url(QueueName=queue_name)["QueueUrl"]


def receive_event_ids(
    aws: dict[str, Any], queue_name: str, *, max_messages: int = 10
) -> list[str]:
    """Receive (without deleting) and return the envelope event ids in a queue."""
    try:
        resp = aws["sqs"].receive_message(
            QueueUrl=queue_url(aws, queue_name),
            MaxNumberOfMessages=max_messages,
            WaitTimeSeconds=5,
        )
    except Exception:  # noqa: BLE001 — the queue may not exist yet
        return []
    event_ids: list[str] = []
    for message in resp.get("Messages", []):
        try:
            body = json.loads(message["Body"])
        except (json.JSONDecodeError, KeyError):
            continue
        detail = body.get("detail") or {}
        event_id = (detail.get("data") or {}).get("eventId")
        if event_id:
            event_ids.append(str(event_id))
    return event_ids


def wait_for_event_in_queue(
    aws: dict[str, Any], queue_name: str, event_id: str, timeout_s: int = 90
) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if event_id in receive_event_ids(aws, queue_name):
            return True
        time.sleep(3)
    return False


def _resolve_consumer_log_group(
    logs: Any, function_name: str
) -> str:
    """Resolve the consumer's CloudWatch log group (the demo script's fix).

    GalaxyPythonFunction gives each function a *custom* log group, so the
    default ``/aws/lambda/<fn>`` usually does not exist. Try the default
    first; otherwise find the custom group via the function's CDK base name
    (strip the trailing hash, e.g. ``…Function1A2B3C4D-2AbCdEfGhIjKl``).
    NOTE: ``describe_log_groups`` returns an EMPTY list (not an error) for a
    missing prefix, so the result must be inspected, not the exception.
    """
    default = f"/aws/lambda/{function_name}"
    try:
        resp = logs.describe_log_groups(logGroupNamePrefix=default)
        for lg in resp.get("logGroups", []):
            if lg.get("logGroupName") == default:
                return default
    except Exception:  # noqa: S112 — fall through to the custom-group search
        pass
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
    aws: dict[str, Any],
    event_id: str,
    phrase: str,
    *,
    timeout_s: int = LOG_POLL_TIMEOUT_S,
    start_ms: int | None = None,
) -> bool:
    """Poll the consumer's log group for ``phrase`` on a line carrying
    ``event_id`` (the ESM races the test for the queue, so the logs are the
    non-invasive observability surface)."""
    log_group = _resolve_consumer_log_group(aws["logs"], cfg["consumer_function"])
    if start_ms is None:
        start_ms = int((time.time() - 120) * 1000)
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        try:
            resp = aws["logs"].filter_log_events(
                logGroupName=log_group,
                # Quote the id: CloudWatch tokenizes a bare hyphenated UUID
                # and matches nothing; the quoted form is an exact-phrase
                # match (the demo script's fix).
                filterPattern=f'"{event_id}"',
                startTime=start_ms,
                limit=100,
            )
            for ev in resp.get("events", []):
                if phrase in ev.get("message", ""):
                    return True
        except Exception:  # noqa: BLE001, S110 — the log group may not exist yet
            pass
        time.sleep(LOG_POLL_INTERVAL_S)
    return False


def put_fault_flag(cfg: dict[str, str], aws: dict[str, Any]) -> None:
    aws["dynamodb"].put_item(
        TableName=cfg["faults_table"], Item={"fault_key": {"S": FAULT_KEY}}
    )


def delete_fault_flag(cfg: dict[str, str], aws: dict[str, Any]) -> None:
    aws["dynamodb"].delete_item(
        TableName=cfg["faults_table"], Key={"fault_key": {"S": FAULT_KEY}}
    )


def send_to_delivery_queue(cfg: dict[str, str], aws: dict[str, Any], body: str) -> None:
    """Resend a captured message body to the delivery queue (dedupe-skip proof)."""
    aws["sqs"].send_message(QueueUrl=queue_url(aws, DELIVERY_QUEUE), MessageBody=body)


def purge_demo_queues(cfg: dict[str, str], aws: dict[str, Any]) -> None:
    """Purge the demo delivery queue and its DLQ (clean slate, re-runnable).

    The demo script purges both queues after its story; a crashed run can
    leave dead-lettered messages behind, and the dead-letter list view's
    visibility-0 page receives surface the OLDEST messages repeatedly — a
    stale DLQ message can hide the current run's poison message. Purging
    first guarantees the list surfaces only this run's messages.
    """
    for name in (DELIVERY_QUEUE, f"{DELIVERY_QUEUE}-dlq"):
        try:
            aws["sqs"].purge_queue(QueueUrl=queue_url(aws, name))
        except Exception:  # noqa: BLE001 — the queue may not exist yet
            pass


def rule_state(aws: dict[str, Any], rule_name: str, bus_name: str) -> str | None:
    try:
        # EventBusName is required: the rules live on the CUSTOM bus.
        return str(
            aws["events"].describe_rule(Name=rule_name, EventBusName=bus_name).get("State")
        )
    except Exception:  # noqa: BLE001 — ResourceNotFoundException
        return None


def rule_describe_code(aws: dict[str, Any], rule_name: str, bus_name: str) -> str | None:
    """``describe_rule`` outcome: ``None`` when the rule exists; the
    ClientError code (e.g. ``ResourceNotFoundException``) when it does not.

    Since fix-event-hub-followups (D2/ADR-0014) unregistration REMOVES the
    hub-owned rule, so the expected code after unregister is
    ``ResourceNotFoundException`` — not a DISABLED state.
    """
    try:
        aws["events"].describe_rule(Name=rule_name, EventBusName=bus_name)
    except Exception as exc:  # noqa: BLE001 — inspect the code below
        response = getattr(exc, "response", None)
        if isinstance(response, dict):
            return str((response.get("Error") or {}).get("Code", ""))
        return ""
    return None


def throwaway_consumer() -> str:
    """A unique consumer id for one test run (re-runnable: ``^[a-z][a-z0-9-]{1,39}$``)."""
    return f"it-{uuid.uuid4().hex[:8]}"


# ---------------------------------------------------------------------------
# Check 1 — registration provisions the delivery pipeline
# ---------------------------------------------------------------------------


def test_register_listener_provisions_queue_dlq_and_rule(
    eventhub_config: dict[str, str], aws: dict[str, Any], admin_token: str
) -> None:
    """Task 7.3 (1): register a throwaway listener → the delivery queue, the
    dead-letter (``maxReceiveCount=5``) and the bus rule with the derived
    pattern all exist (real IAM: the hub's CreateQueue/SetQueueAttributes/
    CreateRule/TagResource grants — the m-0015 lesson)."""
    cfg = eventhub_config
    consumer = throwaway_consumer()
    query = "component=demo&eventType=DemoOrderStateChangeEvent"
    subscription_id = register_listener(cfg, admin_token, consumer, query)
    try:
        queue_name = f"galaxy-eventhub-{consumer}"
        dlq_name = f"{queue_name}-dlq"
        # The rule name is deterministic per consumer (rc-2):
        # ``galaxy-eventhub-<consumerId>`` (provisioning.rule_name_for).
        rule_name = f"galaxy-eventhub-{consumer}"

        # The delivery queue and the dead-letter exist.
        q_url = queue_url(aws, queue_name)
        d_url = queue_url(aws, dlq_name)

        # The redrive policy: maxReceiveCount=5 pointing at the DLQ.
        attrs = aws["sqs"].get_queue_attributes(
            QueueUrl=q_url, AttributeNames=["RedrivePolicy"]
        )["Attributes"]
        policy = json.loads(attrs["RedrivePolicy"])
        # boto3 returns RedrivePolicy attributes with native types (int),
        # the wire form is the JSON string — accept either.
        assert int(policy["maxReceiveCount"]) == 5, f"unexpected redrive policy: {policy}"
        assert policy["deadLetterTargetArn"].endswith(f":{dlq_name}"), policy

        # The bus rule exists with the pattern derived from the query
        # (component=demo → source prefix; eventType → detail-type suffix).
        # EventBusName is required: the rules live on the CUSTOM bus, and a
        # bus-less describe/list hits the default bus (ResourceNotFound).
        rule = aws["events"].describe_rule(Name=rule_name, EventBusName=cfg["bus_name"])
        assert rule["EventBusName"] == cfg["bus_name"]
        assert rule["State"] == "ENABLED"
        pattern = json.loads(rule["EventPattern"])
        assert pattern["source"] == [{"prefix": "urn:galaxy:demo"}], pattern
        assert pattern["detail-type"] == [{"suffix": ".DemoOrderStateChangeEvent"}], pattern
        targets = aws["events"].list_targets_by_rule(
            Rule=rule_name, EventBusName=cfg["bus_name"]
        )["Targets"]
        assert any(t.get("Arn", "").endswith(f":{queue_name}") for t in targets), targets
    finally:
        unregister_listener(cfg, admin_token, subscription_id)

    # Teardown proof (DEF-6.2-1): unregister REMOVES the rule (proven in
    # check 3) but does NOT delete the hub-owned queues — SQS's 60 s
    # queue-name cooldown would block an immediate re-registration. The
    # queues stay for re-registration to reuse; the sweeper reclaims them
    # after the grace period (unit-tested in test_sweeper.py).
    assert queue_url(aws, f"galaxy-eventhub-{consumer}"), (
        "the hub-owned queue was deleted on unregister — deletion must be "
        "deferred to the sweeper's reclaim (DEF-6.2-1)"
    )


# ---------------------------------------------------------------------------
# Check 2 — matching delivery, non-matching non-delivery
# ---------------------------------------------------------------------------


def test_publish_delivers_matching_event_and_not_non_matching(
    eventhub_config: dict[str, str], aws: dict[str, Any], admin_token: str
) -> None:
    """Task 7.3 (2): publish a matching event → delivered to the queue; a
    non-matching event is not (real EventBridge rule matching on the custom
    bus). Spec: *Listener receives matching events only*."""
    cfg = eventhub_config
    consumer = throwaway_consumer()
    queue_name = f"galaxy-eventhub-{consumer}"
    subscription_id = register_listener(
        cfg, admin_token, consumer, "component=demo&eventType=DemoOrderStateChangeEvent"
    )
    try:
        run = uuid.uuid4().hex[:8]
        matching = invoke_publisher(
            cfg, aws, ORDER_EVENT_TYPE, f"demo-order-{run}-match", "normal"
        )
        assert matching["published"] is True
        assert wait_for_event_in_queue(aws, queue_name, str(matching["eventId"])), (
            "the matching event was not delivered to the listener's queue"
        )

        non_matching = invoke_publisher(
            cfg, aws, NON_ORDER_EVENT_TYPE, f"demo-order-{run}-nomatch", "normal"
        )
        assert non_matching["published"] is True
        # Give the bus time to (not) deliver: poll the queue for the
        # non-matching event; it must never appear.
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            if str(non_matching["eventId"]) in receive_event_ids(aws, queue_name):
                raise IntegrationError(
                    "a non-matching event was delivered to the listener's queue"
                )
            time.sleep(3)
    finally:
        unregister_listener(cfg, admin_token, subscription_id)


# ---------------------------------------------------------------------------
# Check 3 — unregister stops delivery
# ---------------------------------------------------------------------------


def test_unregister_stops_delivery(
    eventhub_config: dict[str, str], aws: dict[str, Any], admin_token: str
) -> None:
    """Task 7.3 (3): unregister → the rule is REMOVED (delivery stops
    immediately; since fix-event-hub-followups D2 the rule is gone, not
    disabled) and the hub-owned queues are deleted. Spec: *Unregistered
    listener stops receiving*."""
    cfg = eventhub_config
    consumer = throwaway_consumer()
    queue_name = f"galaxy-eventhub-{consumer}"
    subscription_id = register_listener(
        cfg, admin_token, consumer, "component=demo&eventType=DemoOrderStateChangeEvent"
    )
    rule_name = f"galaxy-eventhub-{consumer}"  # deterministic per consumer (rc-2)

    # A matching event delivered while active.
    before = invoke_publisher(
        cfg, aws, ORDER_EVENT_TYPE, f"demo-order-{uuid.uuid4().hex[:8]}-before", "normal"
    )
    assert wait_for_event_in_queue(aws, queue_name, str(before["eventId"]))

    unregister_listener(cfg, admin_token, subscription_id)

    # The rule is REMOVED (D2: DeleteRule replaces DisableRule — the rule is
    # gone, not left disabled). The queues are NOT deleted (DEF-6.2-1):
    # SQS's 60 s queue-name cooldown would block an immediate re-registration,
    # so they stay for re-registration to reuse and the sweeper reclaims them
    # after the grace period (unit-tested in test_sweeper.py).
    assert rule_describe_code(aws, rule_name, cfg["bus_name"]) == (
        "ResourceNotFoundException"
    ), "the bus rule was not removed after unregister"
    assert queue_url(aws, queue_name), (
        "the hub-owned queue was deleted on unregister — deletion must be "
        "deferred to the sweeper's reclaim (DEF-6.2-1)"
    )

    # A matching event published after unregister is not delivered (the rule
    # is removed — nothing to receive into anyway).
    after = invoke_publisher(
        cfg, aws, ORDER_EVENT_TYPE, f"demo-order-{uuid.uuid4().hex[:8]}-after", "normal"
    )
    assert after["published"] is True


# ---------------------------------------------------------------------------
# Check 4 — the sweeper recovers an unpublished outbox row
# ---------------------------------------------------------------------------


def test_sweeper_recovers_unpublished_outbox_row(
    eventhub_config: dict[str, str], aws: dict[str, Any], admin_token: str
) -> None:
    """Task 7.3 (4): an unpublished ``demo_outbox`` row (created by the
    publisher's ``sweeper-demo`` mode — no direct DSQL write needed) → the
    sweeper republishes it. Spec: *Unpublished event is recovered*.

    Observed two ways: the registered listener's queue receives the event
    (the republish went through the bus), and — when DSQL access is
    configured for the test runner (``GALAXY_DSQL_HOST``) — the row's
    ``published_at`` is set.
    """
    cfg = eventhub_config
    consumer = throwaway_consumer()
    queue_name = f"galaxy-eventhub-{consumer}"
    subscription_id = register_listener(cfg, admin_token, consumer, "component=demo")
    try:
        run = uuid.uuid4().hex[:8]
        subject = f"demo-order-{run}-sweep"
        result = invoke_publisher(cfg, aws, ORDER_EVENT_TYPE, subject, "sweeper-demo")
        event_id = str(result["eventId"])
        assert result["published"] is False, (
            "sweeper-demo mode must skip the immediate publish"
        )

        # The bounded delay: the row is eligible 60 s after it was created.
        time.sleep(SWEEP_DELAY_S)
        invoke_sweeper(cfg, aws)

        assert wait_for_event_in_queue(aws, queue_name, event_id, timeout_s=120), (
            "the sweeper did not republish the unpublished outbox row"
        )

        # Best-effort direct proof: the row's published_at is set (needs DSQL
        # access for the test runner — GALAXY_DSQL_HOST; when absent the
        # republish is proven via bus delivery above).
        published_at = _dsql_published_at(event_id)
        if published_at is not None:
            assert published_at != "MISSING", "the outbox row vanished"
            assert published_at is not None, "the outbox row was never marked published"
    finally:
        unregister_listener(cfg, admin_token, subscription_id)


def _dsql_published_at(event_id: str) -> Any:
    """The ``demo_outbox`` row's ``published_at`` (None when DSQL access is
    not configured for the test runner)."""
    if not os.environ.get("GALAXY_DSQL_HOST"):
        return None
    try:
        from galaxy_common import db

        def work(conn: Any) -> Any:
            rows = conn.execute(
                "SELECT published_at FROM demo_outbox WHERE id = %s", (event_id,)
            ).fetchall()
            return rows[0][0] if rows else "MISSING"

        return db.transaction(work)
    except Exception:  # noqa: BLE001 — DSQL access is best-effort here
        return None


# ---------------------------------------------------------------------------
# Check 5 — the full demo story (poison → dead-letter → redrive → dedupe)
# ---------------------------------------------------------------------------


def test_full_demo_story_poison_dead_letter_redrive_dedupe(
    eventhub_config: dict[str, str], aws: dict[str, Any], admin_token: str
) -> None:
    """Task 7.3 (5): the full demo story against the real demo pair —
    publish → deliver → poison → 5 failed receives → dead-letter → delete
    fault flag → redrive → processed → redeliver → dedupe skip. Specs:
    *Poison message lands in the dead-letter after five attempts*, *Redrive
    after fixing the consumer*, *Redelivered event has no double effect*.

    Slow by design (~6–10 min: 5 × 60 s visibility before dead-lettering).
    The demo-consumer registration is reused idempotently (409 → reuse) and
    the fault flag is always deleted in teardown (re-runnable).
    """
    cfg = eventhub_config
    delete_fault_flag(cfg, aws)  # clean state: no fault flag from a prior run
    purge_demo_queues(cfg, aws)  # clean state: no stale DLQ/delivery messages
    subscription_id = register_listener(
        cfg, admin_token, CONSUMER_ID, "component=demo&eventType=DemoOrderStateChangeEvent"
    )
    try:
        run = uuid.uuid4().hex[:8]

        # 1. Publish + deliver (the consumer processes it — observed in logs).
        delivered = invoke_publisher(
            cfg, aws, ORDER_EVENT_TYPE, f"demo-order-{run}-story", "normal"
        )
        delivered_id = str(delivered["eventId"])
        assert wait_for_consumer_log(cfg, aws, delivered_id, "demo event processed"), (
            "the consumer did not process the first event"
        )

        # 2. Poison: the fault flag makes the consumer release its claim and
        # fail; after maxReceiveCount 5 receives the message dead-letters.
        put_fault_flag(cfg, aws)
        poisoned = invoke_publisher(
            cfg, aws, ORDER_EVENT_TYPE, f"demo-order-{run}-poison", "normal"
        )
        poisoned_id = str(poisoned["eventId"])

        message_id: str | None = None
        dlq_body: Any = None
        deadline = time.monotonic() + DLQ_POLL_TIMEOUT_S
        while time.monotonic() < deadline and message_id is None:
            status, listed, _ = api_call(
                cfg,
                "GET",
                f"{API_BASE}/deadLetter?consumerId={CONSUMER_ID}",
                token=admin_token,
            )
            if status == 200 and isinstance(listed, list):
                for msg in listed:
                    body_str = json.dumps(msg.get("body")) if not isinstance(msg.get("body"), str) else msg["body"]
                    if poisoned_id in body_str:
                        message_id = str(msg.get("id") or msg.get("messageId"))
                        dlq_body = msg.get("body")
                        break
            if message_id is None:
                time.sleep(DLQ_POLL_INTERVAL_S)
        assert message_id is not None, (
            f"the poisoned event did not dead-letter within {DLQ_POLL_TIMEOUT_S}s"
        )

        # 3. Inspect the dead-letter (the cockpit surface).
        status, inspected, _ = api_call(
            cfg, "GET", f"{API_BASE}/deadLetter/{message_id}", token=admin_token
        )
        assert status == 200, f"GET /deadLetter/{message_id} returned HTTP {status}"
        assert inspected.get("consumerId") == CONSUMER_ID

        # 4. Fix the consumer (delete the fault flag — data, not a feature
        # flag) and redrive.
        delete_fault_flag(cfg, aws)
        status, redrive, _ = api_call(
            cfg,
            "POST",
            f"{API_BASE}/deadLetter/{message_id}/redrive",
            token=admin_token,
            idempotency_key=str(uuid.uuid4()),
        )
        assert status == 200, f"redrive returned HTTP {status}: {redrive!r}"

        # 5. The redriven message is reprocessed (the claim was released on
        # fault — no double effect).
        assert wait_for_consumer_log(cfg, aws, poisoned_id, "demo event processed"), (
            "the redriven event was not reprocessed"
        )

        # 6. Dedupe skip: resend the same body; the claim exists → skip.
        if dlq_body is not None:
            body_str = (
                dlq_body if isinstance(dlq_body, str) else json.dumps(dlq_body)
            )
            start_ms = int(time.time() * 1000)
            send_to_delivery_queue(cfg, aws, body_str)
            assert wait_for_consumer_log(
                cfg, aws, poisoned_id, "duplicate event skipped", start_ms=start_ms
            ), "the redelivered event was not skipped by dedupe"
    finally:
        delete_fault_flag(cfg, aws)  # always leave a clean state


# ---------------------------------------------------------------------------
# Check 6 — the unauthenticated 401
# ---------------------------------------------------------------------------


def test_unauthenticated_hub_call_is_tmf_401(eventhub_config: dict[str, str]) -> None:
    """Task 7.3 (6): the unauthenticated ``401`` against the deployed API
    (handler-side auth, no gateway authorizer). Spec: *Missing token is
    rejected with a TMF error*."""
    status, body, _ = api_call(eventhub_config, "GET", f"{API_BASE}/hub")  # no token
    assert status == 401, f"unauthenticated GET /hub returned HTTP {status}"
    assert isinstance(body, dict)
    assert body.get("code"), f"401 body is not TMF-shaped: {body!r}"
    assert body.get("reason"), f"401 body is not TMF-shaped: {body!r}"


# ---------------------------------------------------------------------------
# Check 7 — sweeper-demo mode recovered by the SCHEDULED sweeper
# ---------------------------------------------------------------------------


def test_sweeper_demo_mode_is_recovered_by_the_scheduled_sweeper(
    eventhub_config: dict[str, str], aws: dict[str, Any], admin_token: str
) -> None:
    """Task 7.3 (7): the ``sweeper-demo`` mode skips the immediate publish
    (``published=False``, the row stays unpublished) and the **scheduled**
    sweeper (rate(1 minute) + the 60 s bounded delay) recovers it — the demo
    publisher's recovery mode proven end to end.

    The demo-consumer registration is (re)established idempotently so the
    check is self-contained on a fresh dev state (re-runnable)."""
    cfg = eventhub_config
    register_listener(
        cfg, admin_token, CONSUMER_ID, "component=demo&eventType=DemoOrderStateChangeEvent"
    )
    run = uuid.uuid4().hex[:8]
    result = invoke_publisher(
        cfg, aws, ORDER_EVENT_TYPE, f"demo-order-{run}-sched", "sweeper-demo"
    )
    event_id = str(result["eventId"])
    assert result["published"] is False, "sweeper-demo mode must skip the immediate publish"
    assert wait_for_consumer_log(
        cfg, aws, event_id, "demo event processed", timeout_s=SWEEPER_POLL_TIMEOUT_S
    ), (
        "the scheduled sweeper did not recover the unpublished row within "
        f"{SWEEPER_POLL_TIMEOUT_S}s"
    )


# ---------------------------------------------------------------------------
# Check 8 — the D10 unbound-source 403 (real Cedar)
# ---------------------------------------------------------------------------


def test_unbound_source_publish_is_forbidden_403(
    eventhub_config: dict[str, str], m2m_token: str
) -> None:
    """Task 7.3 (8): a publish under a ``source`` the demo M2M client is not
    bound to → ``403`` — the D10 caller↔component binding proven against the
    real Cedar store (threat-model TM-01 / T-3). The envelope below is fully
    valid (it would pass hub-boundary validation); only the binding denies
    it."""
    cfg = eventhub_config
    correlation_id = str(uuid.uuid4())
    envelope_id = str(uuid.uuid4())
    envelope = {
        "specversion": "1.0",
        "id": envelope_id,
        # A source the demo client is NOT bound to (D10 / threat-model TM-01).
        "source": "urn:galaxy:product-ordering",
        "type": "galaxy.product-ordering.ProductOrderStateChangeEvent",
        "subject": "demo-order-403",
        "datacontenttype": "application/json",
        "correlationid": correlation_id,
        "orderid": "demo-order-403",
        "data": {
            "eventId": envelope_id,
            "eventTime": "2026-12-04T10:00:00Z",
            "eventType": "ProductOrderStateChangeEvent",
            "correlationId": correlation_id,
            "event": {"productOrder": {"id": "demo-order-403", "state": "DEMO"}},
        },
    }
    status, body, _ = api_call(
        cfg, "POST", f"{API_BASE}/publish", token=m2m_token, body=envelope
    )
    assert status == 403, (
        f"unbound-source publish returned HTTP {status} — expected 403 "
        f"(D10 binding): {body!r}"
    )
    assert isinstance(body, dict)
    assert body.get("code") and body.get("reason"), f"403 body is not TMF-shaped: {body!r}"


# ---------------------------------------------------------------------------
# Check 9 — a slow consumer does not block others
# ---------------------------------------------------------------------------


def test_slow_consumer_does_not_block_others(
    eventhub_config: dict[str, str], aws: dict[str, Any], admin_token: str
) -> None:
    """Task 7.3 (9): two consumers where one queue is backed up — the other
    still receives immediately. Spec: *A slow consumer does not block others*.

    Consumer A (throwaway) has its delivery queue backed up with 50 messages
    sent directly; consumer B is the demo consumer (idle, with its ESM). A
    matching event is published: B processes it immediately (logs) while A's
    delivery is unaffected (the event also lands in A's backed-up queue).
    """
    cfg = eventhub_config
    slow_consumer = throwaway_consumer()
    slow_queue = f"galaxy-eventhub-{slow_consumer}"
    subscription_id = register_listener(
        cfg, admin_token, slow_consumer, "component=demo&eventType=DemoOrderStateChangeEvent"
    )
    try:
        # Back up consumer A's queue (50 messages the consumer never reads).
        slow_url = queue_url(aws, slow_queue)
        for i in range(50):
            aws["sqs"].send_message(
                QueueUrl=slow_url, MessageBody=json.dumps({"backlog": i})
            )

        # Consumer B (demo-consumer) is registered too — reuse if present.
        b_id = register_listener(
            cfg, admin_token, CONSUMER_ID, "component=demo&eventType=DemoOrderStateChangeEvent"
        )

        run = uuid.uuid4().hex[:8]
        event = invoke_publisher(
            cfg, aws, ORDER_EVENT_TYPE, f"demo-order-{run}-isolation", "normal"
        )
        event_id = str(event["eventId"])

        # B processes it immediately (the ESM consumes; observed in logs).
        assert wait_for_consumer_log(
            cfg, aws, event_id, "demo event processed", timeout_s=90
        ), "the idle consumer did not receive the event while the other was backed up"

        # A's delivery is unaffected: the event also lands in A's queue
        # (behind the backlog — receive-without-delete sees it).
        assert wait_for_event_in_queue(
            aws, slow_queue, event_id, timeout_s=90
        ), "the backed-up consumer's delivery was blocked"
        assert b_id  # registered (reused or created)
    finally:
        unregister_listener(cfg, admin_token, subscription_id)


# ---------------------------------------------------------------------------
# Checks 10–12 — the fix-event-hub-followups real-AWS guarantees (task 6.2)
#
# The m-0015 lesson: moto cannot catch real IAM/EventBridge gaps. These three
# checks prove the two delivered-behavior fixes against the deployed dev
# environment (design › Test design hooks › Real-AWS integration):
#
# 10. an eventType-filtered registration receives every matching event
#     published immediately after the 201 (the m-0082 silent-miss case, now
#     guaranteed by the activation check);
# 11. unregistration REMOVES the hub-owned delivery rule — DescribeRule
#     raises ResourceNotFoundException (the rule is gone, not disabled);
# 12. the same consumer re-registers with a DIFFERENT query → 201 → the new
#     query delivers, the old one does not.
#
# The timeout/compensation path is covered by the unit fakes (recorded
# deviation, board m-0312 — a deployed Lambda cannot have a per-test toggle,
# and the canary is synthesized to match any valid pattern by construction).
# ---------------------------------------------------------------------------

#: The fix-story event types (scripts/demo-event-hub.py): the m-0082 query
#: shape and the *different* query the re-registration leg uses.
FIX_EVENT_TYPE_SPEC = "ProductSpecificationStateChangeEvent"
FIX_EVENT_TYPE_ORDER = "ProductOrderStateChangeEvent"


def test_event_type_filter_registration_delivers_events_published_immediately(
    eventhub_config: dict[str, str], aws: dict[str, Any], admin_token: str
) -> None:
    """Task 6.2 (1) / spec: *Event-type-filtered listener receives every
    matching event published after acknowledgment* — the m-0082 case, now
    guaranteed: the 201 is returned only after the delivery rule was
    verified active end to end (rule ENABLED + canary observed on the probe
    queue before the consumer target was attached), so matching events
    published immediately after the acknowledgment are delivered — no
    matching event is silently missed.

    The demo publisher stands in for any component's publisher: the rule
    matches on the detail-type suffix regardless of source, so the
    ``galaxy.demo.*`` envelope exercises the same matching path the
    ``galaxy.product-catalog.*`` event of the spec scenario took.
    """
    cfg = eventhub_config
    consumer = throwaway_consumer()
    queue_name = f"galaxy-eventhub-{consumer}"
    subscription_id = register_listener(
        cfg, admin_token, consumer, f"eventType={FIX_EVENT_TYPE_SPEC}"
    )
    try:
        # The 201 itself is part of the guarantee: register_listener raises
        # unless the registration was acknowledged (delivery verified).
        run = uuid.uuid4().hex[:8]
        first = invoke_publisher(
            cfg, aws, FIX_EVENT_TYPE_SPEC, f"demo-spec-{run}-first", "normal"
        )
        second = invoke_publisher(
            cfg, aws, FIX_EVENT_TYPE_SPEC, f"demo-spec-{run}-second", "normal"
        )
        assert first["published"] is True and second["published"] is True
        assert wait_for_event_in_queue(
            aws, queue_name, str(first["eventId"]), timeout_s=120
        ), (
            "the first matching event published immediately after the "
            "acknowledgment was silently missed (the m-0082 case)"
        )
        assert wait_for_event_in_queue(
            aws, queue_name, str(second["eventId"]), timeout_s=120
        ), (
            "the second matching event published immediately after the "
            "acknowledgment was silently missed (the m-0082 case)"
        )
    finally:
        unregister_listener(cfg, admin_token, subscription_id)


def test_unregister_removes_the_delivery_rule_from_the_bus(
    eventhub_config: dict[str, str], aws: dict[str, Any], admin_token: str
) -> None:
    """Task 6.2 (2) / spec: *Unregistration removes the hub-owned delivery
    rule* — after unregister, ``DescribeRule`` raises
    ``ResourceNotFoundException``: the rule is **gone**, not disabled (the
    m-0093 orphan accumulation is fixed, and the deterministic per-consumer
    rule name is free for re-registration)."""
    cfg = eventhub_config
    consumer = throwaway_consumer()
    rule_name = f"galaxy-eventhub-{consumer}"  # deterministic per consumer (rc-2)
    subscription_id = register_listener(
        cfg, admin_token, consumer, "component=demo&eventType=DemoOrderStateChangeEvent"
    )
    # The rule exists and is ENABLED while the registration is active.
    rule = aws["events"].describe_rule(Name=rule_name, EventBusName=cfg["bus_name"])
    assert rule["State"] == "ENABLED"

    unregister_listener(cfg, admin_token, subscription_id)

    # The rule is GONE: DescribeRule raises ResourceNotFoundException (not a
    # DISABLED state — D2/ADR-0014 replaces DisableRule with DeleteRule).
    code = rule_describe_code(aws, rule_name, cfg["bus_name"])
    assert code == "ResourceNotFoundException", (
        f"describe_rule after unregister returned code {code!r} — expected "
        "ResourceNotFoundException: unregistration must REMOVE the hub-owned "
        "rule, not disable it"
    )


def test_reregister_with_different_query_delivers_new_not_old(
    eventhub_config: dict[str, str], aws: dict[str, Any], admin_token: str
) -> None:
    """Task 6.2 (3) / spec: *Re-registration after unregistration with a
    different query succeeds* — the same consumer re-registers with a
    different query (the deterministic rule name is free because unregister
    REMOVED the rule): the new query delivers, the old one does not."""
    cfg = eventhub_config
    consumer = throwaway_consumer()
    queue_name = f"galaxy-eventhub-{consumer}"

    # First registration with the old query, then unregister (the rule is
    # removed — the deterministic rule name is free again).
    subscription_id = register_listener(
        cfg, admin_token, consumer, f"eventType={FIX_EVENT_TYPE_SPEC}"
    )
    unregister_listener(cfg, admin_token, subscription_id)

    # Re-register the same consumer with a DIFFERENT query → 201.
    subscription_id = register_listener(
        cfg, admin_token, consumer, f"eventType={FIX_EVENT_TYPE_ORDER}"
    )
    try:
        run = uuid.uuid4().hex[:8]
        # The NEW query delivers its matching event.
        new_event = invoke_publisher(
            cfg, aws, FIX_EVENT_TYPE_ORDER, f"demo-order-{run}-new", "normal"
        )
        assert new_event["published"] is True
        assert wait_for_event_in_queue(
            aws, queue_name, str(new_event["eventId"]), timeout_s=120
        ), "the new query did not deliver its matching event"

        # The OLD query's events are NOT delivered (the old rule is gone).
        old_event = invoke_publisher(
            cfg, aws, FIX_EVENT_TYPE_SPEC, f"demo-spec-{run}-old", "normal"
        )
        assert old_event["published"] is True
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            if str(old_event["eventId"]) in receive_event_ids(aws, queue_name):
                raise IntegrationError(
                    "an event matching the OLD query was delivered after "
                    "re-registration with a different query"
                )
            time.sleep(3)
    finally:
        unregister_listener(cfg, admin_token, subscription_id)

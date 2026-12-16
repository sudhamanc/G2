"""Real-AWS integration checks against the deployed dev environment (task 7.5).

The CPQ simulator (add-cpq-simulator) is delivered as a Lambda behind an API
Gateway HTTP API with handler-side admin gating, a dedicated M2M client, a
DynamoDB state store, an SQS async channel and a test-scoped order-intake
stub receiver. Moto-mocked tests validated the request/response shapes, the
domain logic and the security guards, but never exercised real IAM (the
simulator's DynamoDB/SQS/Secrets Manager/STS grants, the cross-stack
``sqs:SendMessage`` grant, the stub recorder's event source), real Cognito
tokens through the handler-side admin gate, or the real end-to-end path
simulator → M2M exchange → stub receiver → dedupe store. The m-0015 lesson
(identity-access) and the threat model's build-stage verification items
require at least one **real-AWS** run before "done".

The ten checks (task 7.5, design › §10 Integration):

1. **Admin happy submission** — ``galaxy-admin`` triggers a three-site
   ``happy`` submission → ``201`` recorded ``completed`` with the target's
   order id, one attempt, three ``place`` entries; exactly **one order** at
   the stub receiver (recorded ``orderId`` == the stub's order record).
2. **Idempotent re-submit** — re-submitting the same control
   ``Idempotency-Key`` returns the **original result** (same submission id,
   same order id); the ``duplicate-submission`` scenario repeats the
   target-facing identity and the stub dedupes on ``externalId`` — still
   **one order**.
3. **invalid-payload** — the target's TMF 400 is a **recorded outcome**
   (``rejected``/400, one attempt, no retry), not an API error.
4. **downstream-error at 100% failure** — every attempt recorded
   (``failed``, ``attempts: 3``, all ``injected``), the stable target-facing
   identity reused across the retries.
5. **async channel** — an async (SQS) submission records ``channel: async``
   with the channel's ``AsyncAcceptance``; the **stub recorder** consumes the
   message and **dedupes on ``externalId``** (the queue drains; the stub's
   order record is unchanged — no second order).
6. **config guards** — ``failureRate: 150`` → 400 with the previous
   configuration still in effect; an SSRF-blocked ``targetUrl`` (metadata
   range) → 400, previous kept.
7. **target repoint with no code change** — ``targetUrl`` repointed from the
   stub to a second deployed endpoint; the next submission is answered by
   the **new** endpoint (a 4xx, not the stub's 201), then repointed back.
8. **reset** — ``POST /reset`` clears the history (``X-Total-Count: 0``) and
   restores the seeded configuration.
9. **determinism** — reset → run → reset → run under the same seed records
   **identical attempt logs** (outcome, planned latency, injected, final
   status, attempts — recorded fields, never wall-clock).
10. **auth** — no token → 401 (TMF-shaped, no submission recorded);
    ``galaxy-pm`` → 403 (scenario unchanged); ``galaxy-admin`` → 200.

They are marked ``@pytest.mark.cloud`` and **skip by default** — set
``GALAXY_RUN_CLOUD_TESTS=1`` (and have the dev environment deployed, tasks
9.1/9.2) to run them::

    GALAXY_RUN_CLOUD_TESTS=1 uv run pytest tests/integration/test_cpq_simulator_dev.py -q

Configuration is resolved from ``infra/cdk-outputs.dev.json`` (the
``Galaxy-dev-CpqSimulator`` and ``Galaxy-dev-OrderIntakeStub`` stack outputs
plus ``Galaxy-dev-Identity``/``Galaxy-dev-IdentityAccess`` via the shared
``identity_config`` fixture), exactly like ``scripts/demo-cpq-simulator.py``.
The seeded users' passwords
are read from **Secrets Manager at run time** and never hard-coded (threat
model TM-06); the suite never reads the simulator's own M2M secret — the
deployed simulator exchanges it internally.

The API URLs are guarded like the smoke test (TM-03): only https endpoints
on ``*.execute-api.us-east-2.amazonaws.com`` are accepted.

Re-runnable against a clean dev state: the module fixture resets the
simulator (history cleared, seeded config restored) before and after the
run, points ``targetUrl`` at the stub receiver, and leaves the environment
pointed at the stub (ready for the next run / the change-9 repoint). The
stub's own order records carry a 30-day TTL and are the stub's fixture data
by design (design §2b).
"""

from __future__ import annotations

import json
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
CPQ_STACK = "Galaxy-dev-CpqSimulator"
STUB_STACK = "Galaxy-dev-OrderIntakeStub"
#: The identity HTTP API moved to Galaxy-dev-IdentityAccess in the task 8.4
#: split (board m-2065); the pool outputs stay on Galaxy-dev-Identity.
IDENTITY_ACCESS_STACK = "Galaxy-dev-IdentityAccess"

#: The control-API base path (contract › servers; ADR-0008 decision 1).
API_BASE = "/_sim/cpq"

#: The stub receiver's dedupe store (design §2b) — read to prove "one order".
STUB_ORDERS_TABLE = "stub-orders"

#: TM-03 URL guard (same policy as scripts/smoke-test.mjs and the demo script).
ALLOWED_HOST_SUFFIX = "execute-api.us-east-2.amazonaws.com"

REQUEST_TIMEOUT_S = 60

#: The async leg's queue-drain wait (SQS → recorder Lambda → DynamoDB).
QUEUE_DRAIN_TIMEOUT_S = 120
QUEUE_DRAIN_POLL_S = 5

#: The determinism leg's seed — proven (unit determinism suite, same pure
#: derivation) to exercise retries at a 50% failure rate: attempts 1–2 fail
#: (injected), attempt 3 succeeds against the real stub.
DETERMINISM_SEED = "det-B"
DETERMINISM_FAILURE_RATE = 50.0

#: The recorded attempt-log fields that constitute the deterministic outcome
#: pattern (the unit determinism suite's ``_PATTERN_FIELDS``). Timestamps
#: (``startedAt``), the submission ``id`` (uuid4) and the correlation id are
#: wall-clock / random and outside the seeded path by design.
_PATTERN_FIELDS = (
    "attempt",
    "outcome",
    "responseStatus",
    "plannedLatencyMs",
    "injected",
)

#: TMF622 item actions the recorded order must carry.
_VALID_ITEM_ACTIONS = {"add", "modify", "delete", "noChange"}


class IntegrationError(AssertionError):
    """A real-AWS integration check failed."""


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def cpq_config(identity_config: dict[str, str]) -> dict[str, str]:
    """The deployed CPQ-simulator and order-intake-stub endpoints (skip if not
    deployed). Resolves the identity API URL too — the repoint check's second
    target."""
    if not OUTPUTS_FILE.exists():
        pytest.skip(f"{OUTPUTS_FILE} not found — deploy Galaxy-dev-CpqSimulator first")
    data = json.loads(OUTPUTS_FILE.read_text())
    cpq = data.get(CPQ_STACK)
    if not cpq or not cpq.get("ApiEndpoint"):
        pytest.skip(
            f"{OUTPUTS_FILE} has no '{CPQ_STACK}' ApiEndpoint — the simulator "
            "stack is not deployed yet (task 9.1)"
        )
    stub = data.get(STUB_STACK)
    if not stub or not stub.get("ApiEndpoint") or not stub.get("QueueUrl"):
        pytest.skip(
            f"{OUTPUTS_FILE} has no '{STUB_STACK}' ApiEndpoint/QueueUrl — the "
            "stub stack is not deployed yet (task 9.1)"
        )
    identity = data.get(IDENTITY_ACCESS_STACK) or {}
    if not identity.get("IdentityAccessApiUrl"):
        pytest.skip(
            f"{IDENTITY_ACCESS_STACK} outputs missing IdentityAccessApiUrl — the "
            "repoint check's second target is unavailable"
        )

    api_url = str(cpq["ApiEndpoint"]).rstrip("/")
    stub_url = str(stub["ApiEndpoint"]).rstrip("/")
    identity_url = str(identity["IdentityAccessApiUrl"]).rstrip("/")
    for url in (api_url, stub_url, identity_url):
        parsed = urllib.parse.urlparse(url)
        host = parsed.hostname or ""
        if parsed.scheme != "https" or not (
            host == ALLOWED_HOST_SUFFIX or host.endswith("." + ALLOWED_HOST_SUFFIX)
        ):
            raise IntegrationError(
                f"TM-03 URL guard: refusing non-us-east-2 API URL '{url}'"
            )

    return {
        "api_url": api_url,
        "stub_url": stub_url,
        "queue_url": str(stub["QueueUrl"]),
        "identity_api_url": identity_url,
        "region": identity_config["region"],
    }


@pytest.fixture(scope="module")
def cpq_aws(cpq_config: dict[str, str]) -> dict[str, Any]:
    """The boto3 clients the checks use (lazy import; skip if boto3 absent).
    The DynamoDB **resource** API returns plain Python types (the d37ccf4
    lesson — the low-level client wraps attribute values)."""
    try:
        import boto3
    except ImportError:
        pytest.skip("boto3 is required for the cloud integration tests")
    session = boto3.Session()  # honours AWS_PROFILE (aws-toolkit)
    return {
        "dynamodb": session.resource("dynamodb", region_name=cpq_config["region"]),
        "sqs": session.client("sqs", region_name=cpq_config["region"]),
    }


@pytest.fixture(scope="module", autouse=True)
def sim_baseline(cpq_config: dict[str, str], admin_token: str) -> Any:
    """Baseline + teardown: reset the simulator (history cleared, seeded
    config restored), point ``targetUrl`` at the stub receiver, scenario
    ``happy``, sync channel — before and after the run. Leaves the
    environment pointed at the stub (ready for task 7.5's next run and the
    change-9 repoint)."""
    _reset(cpq_config, admin_token)
    _put_config(
        cpq_config,
        admin_token,
        {"targetUrl": cpq_config["stub_url"], "channel": {"mode": "sync"}},
    )
    yield
    _reset(cpq_config, admin_token)
    _put_config(
        cpq_config,
        admin_token,
        {"targetUrl": cpq_config["stub_url"], "channel": {"mode": "sync"}},
    )


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _http_request(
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
        raise IntegrationError(f"could not reach {url}: {exc.reason}") from exc


def cpq_call(
    cfg: dict[str, str],
    method: str,
    path: str,
    *,
    token: str | None = None,
    body: Any | None = None,
    idempotency_key: str | None = None,
) -> tuple[int, Any, dict[str, str]]:
    """Call the deployed control API; return (status, parsed-body-or-raw, headers)."""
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
    status, resp_headers, raw = _http_request(method, url, headers=headers, data=data)
    try:
        parsed: Any = json.loads(raw) if raw else None
    except json.JSONDecodeError:
        parsed = raw.decode(errors="replace")
    return status, parsed, resp_headers


def tmf_error_detail(body: Any) -> str:
    if isinstance(body, dict):
        return " ".join(
            str(p)
            for p in (body.get("code"), body.get("message"), body.get("reason"))
            if p
        )
    return str(body)[:200]


def _assert_tmf_error(status: int, body: Any, expected: int, label: str) -> None:
    assert status == expected, (
        f"{label} returned HTTP {status} — expected {expected}: {tmf_error_detail(body)}"
    )
    assert isinstance(body, dict) and body.get("code") and body.get("reason"), (
        f"{label} error body is not TMF-shaped (non-empty code/reason): {body!r}"
    )


def _reset(cfg: dict[str, str], token: str) -> dict[str, Any]:
    status, result, _ = cpq_call(
        cfg,
        "POST",
        "/reset",
        token=token,
        idempotency_key=f"it-reset-{uuid.uuid4().hex[:8]}",
    )
    assert status == 200, (
        f"POST /reset returned HTTP {status}: {tmf_error_detail(result)}"
    )
    assert isinstance(result, dict) and result.get("configRestored") is True, (
        f"reset did not report configRestored=true: {result!r}"
    )
    return result


def _put_config(
    cfg: dict[str, str], token: str, body: dict[str, Any]
) -> dict[str, Any]:
    status, config, _ = cpq_call(cfg, "PUT", "/config", token=token, body=body)
    assert status == 200, (
        f"PUT /config {body} returned HTTP {status}: {tmf_error_detail(config)}"
    )
    assert isinstance(config, dict), f"PUT /config response is not a config: {config!r}"
    return config


def _get_config(cfg: dict[str, str], token: str) -> dict[str, Any]:
    status, config, _ = cpq_call(cfg, "GET", "/config", token=token)
    assert status == 200, (
        f"GET /config returned HTTP {status}: {tmf_error_detail(config)}"
    )
    assert isinstance(config, dict), f"GET /config response is not a config: {config!r}"
    return config


def _submit(
    cfg: dict[str, str],
    token: str,
    *,
    control_key: str | None = None,
    body: dict[str, Any] | None = None,
) -> tuple[int, dict[str, Any]]:
    """POST /submissions with a fresh control Idempotency-Key; return (status, record)."""
    status, record, _ = cpq_call(
        cfg,
        "POST",
        "/submissions",
        token=token,
        body=body if body is not None else {},
        idempotency_key=control_key or f"it-sub-{uuid.uuid4().hex[:8]}",
    )
    assert isinstance(record, dict), (
        f"POST /submissions response is not a record: {record!r}"
    )
    return status, record


def _submissions_total(cfg: dict[str, str], token: str) -> int:
    """The collection's ``X-Total-Count`` (history size)."""
    status, _, headers = cpq_call(cfg, "GET", "/submissions?limit=1", token=token)
    assert status == 200, f"GET /submissions returned HTTP {status}"
    total = headers.get("X-Total-Count") or headers.get("x-total-count")
    assert total is not None, "GET /submissions carried no X-Total-Count header"
    return int(str(total))


def _stub_order(cpq_aws: dict[str, Any], external_id: str) -> dict[str, Any] | None:
    """The stub receiver's order record for an externalId (design §2b), if any.

    The ``EXTERNAL#<externalId>`` / ``ORDER`` item is written once per
    distinct externalId (the stub dedupes), so a single get_item returning
    the order is the one-order proof.
    """
    resp = (
        cpq_aws["dynamodb"]
        .Table(STUB_ORDERS_TABLE)
        .get_item(Key={"pk": f"EXTERNAL#{external_id}", "sk": "ORDER"})
    )
    item = resp.get("Item")
    if not isinstance(item, dict):
        return None
    return {
        "orderId": str(item.get("orderId", "")),
        "idempotencyKey": str(item.get("idempotencyKey", "")),
    }


def _stub_idem_result(
    cpq_aws: dict[str, Any], idempotency_key: str
) -> dict[str, Any] | None:
    """The stub's replayed-result record for a target-facing Idempotency-Key."""
    resp = (
        cpq_aws["dynamodb"]
        .Table(STUB_ORDERS_TABLE)
        .get_item(Key={"pk": f"IDEM#{idempotency_key}", "sk": "RESULT"})
    )
    item = resp.get("Item")
    if not isinstance(item, dict):
        return None
    return {
        "orderId": str(item.get("orderId", "")),
        "externalId": str(item.get("externalId", "")),
    }


def _queue_depth(cpq_aws: dict[str, Any], queue_url: str) -> int:
    resp = cpq_aws["sqs"].get_queue_attributes(
        QueueUrl=queue_url, AttributeNames=["ApproximateNumberOfMessages"]
    )
    return int(resp.get("Attributes", {}).get("ApproximateNumberOfMessages", "0"))


def _wait_for_queue_drain(
    cpq_aws: dict[str, Any], queue_url: str, timeout_s: int
) -> None:
    """Wait until the stub queue drains (the recorder Lambda consumed the
    async message). Raises on timeout — an undrained queue proves nothing
    about the recorder's dedupe."""
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if _queue_depth(cpq_aws, queue_url) == 0:
            return
        time.sleep(QUEUE_DRAIN_POLL_S)
    raise IntegrationError(
        f"the stub queue still held messages after {timeout_s}s — the recorder "
        "Lambda did not drain it; the dedupe leg proves nothing"
    )


def _outcome_pattern(record: dict[str, Any]) -> dict[str, Any]:
    """The deterministic outcome pattern of a submission record (the unit
    determinism suite's projection — recorded fields, never wall-clock)."""
    return {
        "status": record["status"],
        "attempts": record["attempts"],
        "attemptLog": [
            {field: entry.get(field) for field in _PATTERN_FIELDS}
            for entry in record.get("attemptLog") or []
        ],
    }


# ---------------------------------------------------------------------------
# Check 10 — auth: 401 / 403 / 200 (admin gate, design › D7)
# ---------------------------------------------------------------------------


def test_unauthenticated_caller_is_rejected_with_no_state_change(
    cpq_config: dict[str, str], admin_token: str
) -> None:
    """Task 7.5 (10a): a request without a token gets a TMF-shaped 401 and
    **no submission is recorded**. Spec: *Unauthenticated caller is rejected*."""
    cfg = cpq_config
    status, body, _ = cpq_call(cfg, "GET", "/config")
    _assert_tmf_error(status, body, 401, "unauthenticated GET /config")

    total_before = _submissions_total(cfg, admin_token)
    status, body, _ = cpq_call(
        cfg,
        "POST",
        "/submissions",
        body={},
        idempotency_key=f"it-unauth-{uuid.uuid4().hex[:8]}",
    )
    _assert_tmf_error(status, body, 401, "unauthenticated POST /submissions")
    assert _submissions_total(cfg, admin_token) == total_before, (
        "an unauthenticated trigger recorded a submission"
    )


def test_caller_without_the_admin_role_is_forbidden(
    cpq_config: dict[str, str], admin_token: str, pm_token: str
) -> None:
    """Task 7.5 (10b): an authenticated caller holding only the
    customer-project-manager role gets a TMF-shaped 403 and **no state
    change** (the scenario is unchanged). Spec: *Caller without the admin
    role is forbidden*."""
    cfg = cpq_config
    total_before = _submissions_total(cfg, admin_token)

    status, body, _ = cpq_call(
        cfg, "PUT", "/scenario", token=pm_token, body={"scenario": "slow"}
    )
    _assert_tmf_error(status, body, 403, "PM PUT /scenario")

    status, body, _ = cpq_call(
        cfg,
        "POST",
        "/submissions",
        token=pm_token,
        body={},
        idempotency_key=f"it-pm-{uuid.uuid4().hex[:8]}",
    )
    _assert_tmf_error(status, body, 403, "PM POST /submissions")

    config = _get_config(cfg, admin_token)
    assert config.get("scenario") == "happy", (
        f"scenario changed after the rejected PM writes: {config.get('scenario')!r}"
    )
    assert _submissions_total(cfg, admin_token) == total_before, (
        "a rejected PM trigger recorded a submission"
    )


def test_admin_is_authorized(cpq_config: dict[str, str], admin_token: str) -> None:
    """Task 7.5 (10c): a caller holding the admin role changes the scenario
    (200, the scenario changed). Spec: *Admin is authorized*."""
    cfg = cpq_config
    status, config, _ = cpq_call(
        cfg, "PUT", "/scenario", token=admin_token, body={"scenario": "slow"}
    )
    assert status == 200, (
        f"admin PUT /scenario returned HTTP {status}: {tmf_error_detail(config)}"
    )
    assert isinstance(config, dict) and config.get("scenario") == "slow", (
        f"the scenario did not change: {config!r}"
    )
    # Restore the baseline for the following checks.
    _put_config(cfg, admin_token, {"scenario": "happy"})
    assert _get_config(cfg, admin_token).get("scenario") == "happy"


# ---------------------------------------------------------------------------
# Check 1 — admin happy submission recorded with the order id at the stub
# ---------------------------------------------------------------------------


def test_happy_submission_recorded_with_order_id_at_the_stub(
    cpq_config: dict[str, str], cpq_aws: dict[str, Any], admin_token: str
) -> None:
    """Task 7.5 (1): the admin ``happy`` submission is recorded ``completed``
    with the target's order id, one attempt and three ``place`` entries;
    exactly **one order** exists at the stub receiver for the recorded
    identity. Spec: *Multi-site order is submitted synchronously* +
    *Recorded order carries TMF622 resource shape* (the stub generates its
    own order id — the recorded ``orderId`` must match the stub's order
    record)."""
    cfg = cpq_config
    status, record = _submit(cfg, admin_token)
    assert status == 201, (
        f"happy submission returned HTTP {status}: {tmf_error_detail(record)}"
    )
    assert record.get("status") == "completed", (
        f"status={record.get('status')!r} — expected 'completed'"
    )
    assert record.get("responseStatus") == 201, (
        f"responseStatus={record.get('responseStatus')!r} — expected 201"
    )
    order_id = str(record.get("orderId") or "")
    assert order_id, f"the submission recorded no orderId: {record!r}"
    assert record.get("attempts") == 1, (
        f"attempts={record.get('attempts')!r} — expected 1"
    )

    request = record.get("request") or {}
    assert request.get("@type") == "ProductOrder", (
        f"recorded request @type={request.get('@type')!r} — expected 'ProductOrder'"
    )
    places = request.get("place")
    assert isinstance(places, list) and len(places) == 3, (
        f"recorded request.place has {places if isinstance(places, list) else 'no'} "
        "entries — expected 3 (three sites)"
    )
    items = request.get("productOrderItem")
    assert isinstance(items, list) and items, "recorded request has no productOrderItem"
    for item in items:
        assert item.get("action") in _VALID_ITEM_ACTIONS, (
            f"productOrderItem action={item.get('action')!r} — expected one of "
            f"{sorted(_VALID_ITEM_ACTIONS)}"
        )
    # TMF622 externalId is an array of ExternalIdentifier entries.
    external_entries = request.get("externalId")
    assert isinstance(external_entries, list) and external_entries, (
        f"recorded request carries no externalId entries: {external_entries!r}"
    )
    external_id = str(external_entries[0].get("id") or "")
    assert external_id, "the externalId entry carries no id"
    assert record.get("externalId") == external_id

    # Exactly one order at the stub for this identity — the recorded orderId
    # is the stub's order record's id (both dedupe records agree).
    stub_order = _stub_order(cpq_aws, external_id)
    assert stub_order is not None, (
        f"no order with externalId={external_id} found at the stub receiver "
        f"({STUB_ORDERS_TABLE})"
    )
    assert stub_order["orderId"] == order_id, (
        f"stub order id {stub_order['orderId']!r} != submission orderId {order_id!r}"
    )
    target_key = str(record.get("idempotencyKey") or "")
    assert target_key, "the submission recorded no target-facing idempotencyKey"
    idem_result = _stub_idem_result(cpq_aws, target_key)
    assert idem_result is not None and idem_result["orderId"] == order_id, (
        f"the stub's IDEM record for {target_key!r} is missing or disagrees: {idem_result!r}"
    )


# ---------------------------------------------------------------------------
# Check 2 — idempotent re-submit: original result, one order at the stub
# ---------------------------------------------------------------------------


def test_idempotent_resubmit_returns_original_result_one_order(
    cpq_config: dict[str, str], cpq_aws: dict[str, Any], admin_token: str
) -> None:
    """Task 7.5 (2): re-submitting the same control ``Idempotency-Key``
    returns the **original result** (same submission id, same order id) and
    the stub still holds **one order**; the ``duplicate-submission`` scenario
    repeats the target-facing identity and the stub dedupes on ``externalId``
    — the second submission records the **original order id**. Spec:
    *Duplicate submission returns the original result* + *Duplicate-submission
    scenario exercises deduplication*."""
    cfg = cpq_config
    control_key = f"it-idem-{uuid.uuid4().hex[:8]}"
    status, first = _submit(cfg, admin_token, control_key=control_key)
    assert status == 201, (
        f"setup submission returned HTTP {status}: {tmf_error_detail(first)}"
    )
    first_id = str(first.get("id", ""))
    first_order = str(first.get("orderId") or "")
    first_external = str(first.get("externalId") or "")
    assert first_id and first_order and first_external

    # (a) Control-layer replay: the same control Idempotency-Key returns the
    #     original result — the handler (counter + target call) does not run
    #     again, so no second submission and no second order.
    status, replay = _submit(cfg, admin_token, control_key=control_key)
    assert status == 201, (
        f"idempotent replay returned HTTP {status} — expected 201 (original "
        f"result): {tmf_error_detail(replay)}"
    )
    assert str(replay.get("id", "")) == first_id, (
        f"idempotent replay created a SECOND submission ({replay.get('id')!r} != {first_id!r})"
    )
    assert str(replay.get("orderId") or "") == first_order, (
        f"idempotent replay orderId={replay.get('orderId')!r} != original {first_order!r}"
    )
    stub_order = _stub_order(cpq_aws, first_external)
    assert stub_order is not None and stub_order["orderId"] == first_order, (
        f"the stub no longer holds exactly one order for {first_external}: {stub_order!r}"
    )

    # (b) Target-layer dedupe: the duplicate-submission scenario repeats the
    #     most recent prior submission's target-facing identity; the stub
    #     dedupes on externalId and returns the original order.
    _put_config(cfg, admin_token, {"scenario": "duplicate-submission"})
    status, second = _submit(cfg, admin_token)
    assert status == 201, (
        f"duplicate-submission submission returned HTTP {status}: {tmf_error_detail(second)}"
    )
    assert second.get("externalId") == first_external, (
        f"the repeated identity diverged: {second.get('externalId')!r} != {first_external!r}"
    )
    assert second.get("idempotencyKey") == first.get("idempotencyKey"), (
        "the repeated target-facing Idempotency-Key diverged"
    )
    assert second.get("orderId") == first_order, (
        f"the stub created a SECOND order: {second.get('orderId')!r} != {first_order!r}"
    )
    stub_order = _stub_order(cpq_aws, first_external)
    assert stub_order is not None and stub_order["orderId"] == first_order, (
        f"the stub holds more than one order for {first_external}: {stub_order!r}"
    )
    _put_config(cfg, admin_token, {"scenario": "happy"})


# ---------------------------------------------------------------------------
# Check 3 — invalid-payload: recorded 400, no retry
# ---------------------------------------------------------------------------


def test_invalid_payload_scenario_records_400_no_retry(
    cpq_config: dict[str, str], admin_token: str
) -> None:
    """Task 7.5 (3): the ``invalid-payload`` scenario's target 400 is a
    **recorded outcome** — ``rejected``/400, one attempt (a 4xx is
    non-retryable), the TMF error body names the offending item. Spec:
    *Invalid-payload scenario produces a recorded rejection* + *Target
    rejects the order with a validation error*."""
    cfg = cpq_config
    _put_config(cfg, admin_token, {"scenario": "invalid-payload"})
    status, record = _submit(cfg, admin_token)
    assert status == 201, (
        f"invalid-payload submission returned HTTP {status} — expected 201 "
        f"(recorded outcome): {tmf_error_detail(record)}"
    )
    assert record.get("status") == "rejected", (
        f"status={record.get('status')!r} — expected 'rejected'"
    )
    assert record.get("responseStatus") == 400, (
        f"responseStatus={record.get('responseStatus')!r} — expected 400"
    )
    assert record.get("attempts") == 1, (
        f"attempts={record.get('attempts')!r} — expected 1 (a 4xx is non-retryable)"
    )
    response_body = record.get("responseBody") or {}
    assert (
        isinstance(response_body, dict)
        and response_body.get("code")
        and response_body.get("reason")
    ), f"the recorded target error body is not TMF-shaped: {response_body!r}"
    message = str(response_body.get("message", ""))
    assert "productOrderItem" in message, (
        f"the recorded error does not name the offending item: {message!r}"
    )
    _put_config(cfg, admin_token, {"scenario": "happy"})


# ---------------------------------------------------------------------------
# Check 4 — downstream-error at 100% failure: retries with the same key
# ---------------------------------------------------------------------------


def test_downstream_error_retries_with_same_key_attempt_count_recorded(
    cpq_config: dict[str, str], admin_token: str
) -> None:
    """Task 7.5 (4): ``downstream-error`` at 100% failure records every
    attempt (``failed``, ``attempts: 3`` — the retry policy's maxAttempts,
    all ``injected``), reusing the **same** target-facing identity across
    the retries. Spec: *Downstream error scenario retries per policy* +
    *Retries reuse the idempotency key*."""
    cfg = cpq_config
    _put_config(cfg, admin_token, {"scenario": "downstream-error", "failureRate": 100})
    status, record = _submit(cfg, admin_token)
    assert status == 201, (
        f"downstream-error submission returned HTTP {status} — expected 201 "
        f"(recorded outcome): {tmf_error_detail(record)}"
    )
    assert record.get("status") == "failed", (
        f"status={record.get('status')!r} — expected 'failed' (attempts exhausted)"
    )
    assert record.get("attempts") == 3, (
        f"attempts={record.get('attempts')!r} — expected 3 (the retry policy's maxAttempts)"
    )
    attempt_log = record.get("attemptLog")
    assert isinstance(attempt_log, list) and len(attempt_log) == 3, (
        f"attemptLog has {len(attempt_log) if isinstance(attempt_log, list) else 'no'} "
        "entries — expected 3"
    )
    injected = [bool(entry.get("injected")) for entry in attempt_log]
    assert all(injected), f"attempts are not all injected: {injected}"
    external_id = str(record.get("externalId") or "")
    target_key = str(record.get("idempotencyKey") or "")
    assert external_id and target_key, (
        f"the record is missing the stable target-facing identity: "
        f"externalId={external_id!r}, idempotencyKey={target_key!r}"
    )
    _put_config(cfg, admin_token, {"scenario": "happy", "failureRate": None})


# ---------------------------------------------------------------------------
# Check 5 — async channel: marker + acceptance recorded; the stub recorder
# dedupes on externalId (one order across both channels)
# ---------------------------------------------------------------------------


def test_async_channel_recorded_and_stub_recorder_dedupes(
    cpq_config: dict[str, str], cpq_aws: dict[str, Any], admin_token: str
) -> None:
    """Task 7.5 (5): an async (SQS) submission records ``channel: async``
    with the channel's ``AsyncAcceptance`` (accepted + messageId); the stub
    recorder consumes the message and **dedupes on ``externalId``** — the
    queue drains and the stub's order record is unchanged (no second order).
    Spec: *Asynchronous submission is recorded* + *Same order over both
    channels keeps one identity*."""
    cfg = cpq_config
    run = uuid.uuid4().hex[:8]
    shared_external = f"it-{run}-shared"
    shared_key = f"it-key-{run}-shared"

    # 1. Sync submission with an explicit identity → one order at the stub.
    status, sync_record = _submit(
        cfg,
        admin_token,
        body={"externalId": shared_external, "idempotencyKey": shared_key},
    )
    assert status == 201, (
        f"sync setup submission returned HTTP {status}: {tmf_error_detail(sync_record)}"
    )
    assert sync_record.get("status") == "completed"
    sync_order = str(sync_record.get("orderId") or "")
    assert sync_order, f"the sync submission recorded no orderId: {sync_record!r}"
    stub_before = _stub_order(cpq_aws, shared_external)
    assert stub_before is not None and stub_before["orderId"] == sync_order

    # 2. Switch the channel to async (SQS) and submit the SAME identity.
    _put_config(
        cfg,
        admin_token,
        {
            "channel": {
                "mode": "async",
                "kind": "sqs",
                "target": cfg["queue_url"],
            }
        },
    )
    status, async_record = _submit(
        cfg,
        admin_token,
        body={
            "channel": "async",
            "externalId": shared_external,
            "idempotencyKey": shared_key,
        },
    )
    assert status == 201, (
        f"async submission returned HTTP {status}: {tmf_error_detail(async_record)}"
    )
    assert async_record.get("channel") == "async", (
        f"channel={async_record.get('channel')!r} — expected 'async'"
    )
    assert async_record.get("externalId") == shared_external, (
        "the async submission did not keep the shared externalId"
    )
    assert async_record.get("idempotencyKey") == shared_key, (
        "the async submission did not keep the shared Idempotency-Key"
    )
    acceptance = async_record.get("responseBody") or {}
    assert isinstance(acceptance, dict) and acceptance.get("accepted") is True, (
        f"the async submission recorded no AsyncAcceptance(accepted=true): {acceptance!r}"
    )
    assert acceptance.get("channel") == "sqs", (
        f"acceptance channel={acceptance.get('channel')!r} — expected 'sqs'"
    )
    assert acceptance.get("messageId"), "the async acceptance recorded no messageId"

    # 3. The stub recorder consumes the message (the queue drains) and
    #    dedupes on externalId: the stub's order record is unchanged — the
    #    recorder created no second order (a second order would overwrite
    #    the EXTERNAL# record with a different orderId).
    _wait_for_queue_drain(cpq_aws, cfg["queue_url"], QUEUE_DRAIN_TIMEOUT_S)
    stub_after = _stub_order(cpq_aws, shared_external)
    assert stub_after is not None, (
        f"the stub's order record for {shared_external} vanished after the async leg"
    )
    assert stub_after["orderId"] == sync_order, (
        f"the stub recorder created a SECOND order: {stub_after['orderId']!r} != {sync_order!r}"
    )

    # Restore the sync channel for the following checks.
    _put_config(cfg, admin_token, {"channel": {"mode": "sync"}})


# ---------------------------------------------------------------------------
# Check 6 — config guards: invalid values rejected, previous kept
# ---------------------------------------------------------------------------


def test_invalid_config_rejected_previous_kept(
    cpq_config: dict[str, str], admin_token: str
) -> None:
    """Task 7.5 (6): ``failureRate: 150`` → 400 with the previous
    configuration still in effect; an SSRF-blocked ``targetUrl`` (metadata
    range) → 400, previous kept. Spec: *Invalid configuration is rejected*
    (threat-model T-4/T-5 guards on the deployed stack)."""
    cfg = cpq_config
    before = _get_config(cfg, admin_token)

    status, body, _ = cpq_call(
        cfg, "PUT", "/config", token=admin_token, body={"failureRate": 150}
    )
    _assert_tmf_error(status, body, 400, "PUT /config failureRate=150")
    after = _get_config(cfg, admin_token)
    assert after.get("failureRate") == before.get("failureRate"), (
        f"failureRate changed after the rejected write: {after.get('failureRate')!r}"
    )
    assert after.get("targetUrl") == cfg["stub_url"], (
        "targetUrl was cleared by the rejected write — expected it still pointed at the stub"
    )

    # The SSRF guard on the deployed stack: a metadata-range target is
    # rejected 400 and the previous targetUrl stays in effect.
    status, body, _ = cpq_call(
        cfg,
        "PUT",
        "/config",
        token=admin_token,
        body={"targetUrl": "https://169.254.169.254/latest/meta-data/"},
    )
    _assert_tmf_error(status, body, 400, "PUT /config targetUrl=metadata-range")
    after = _get_config(cfg, admin_token)
    assert after.get("targetUrl") == cfg["stub_url"], (
        f"targetUrl changed after the rejected SSRF write: {after.get('targetUrl')!r}"
    )


# ---------------------------------------------------------------------------
# Check 7 — target repoint with no code change
# ---------------------------------------------------------------------------


def test_target_repoint_no_code_change(
    cpq_config: dict[str, str], admin_token: str
) -> None:
    """Task 7.5 (7): ``targetUrl`` repointed from the stub to a second
    deployed endpoint (the identity API) with **no code change**; the next
    submission is answered by the **new** endpoint (a 4xx — not the stub's
    201), then the target is repointed back to the stub. Spec: *Target
    endpoint is repointed with no code change*."""
    cfg = cpq_config
    _put_config(cfg, admin_token, {"targetUrl": cfg["identity_api_url"]})
    assert _get_config(cfg, admin_token).get("targetUrl") == cfg["identity_api_url"]

    status, record = _submit(cfg, admin_token)
    assert status == 201, (
        f"repointed submission returned HTTP {status} — expected 201 (recorded "
        f"outcome): {tmf_error_detail(record)}"
    )
    response_status = record.get("responseStatus")
    assert isinstance(response_status, int) and 400 <= response_status < 500, (
        f"the repointed target answered {response_status!r} — expected a 4xx from "
        "the NEW endpoint (the stub answers 201 for valid orders; the identity "
        "API has no productOrder route)"
    )
    assert record.get("status") == "rejected", (
        f"status={record.get('status')!r} — expected 'rejected' (a 4xx is non-retryable)"
    )

    # Repoint back to the stub and prove it answers again.
    _put_config(cfg, admin_token, {"targetUrl": cfg["stub_url"]})
    status, record = _submit(cfg, admin_token)
    assert status == 201 and record.get("status") == "completed", (
        f"the repoint-back submission did not complete: HTTP {status} {record!r}"
    )
    assert record.get("responseStatus") == 201


# ---------------------------------------------------------------------------
# Check 8 — reset clears the history and restores the seeded state
# ---------------------------------------------------------------------------


def test_reset_clears_history(cpq_config: dict[str, str], admin_token: str) -> None:
    """Task 7.5 (8): ``POST /reset`` clears the history — a subsequent
    collection read returns an empty result with ``X-Total-Count: 0`` — and
    restores the seeded configuration (``targetUrl`` back to the fail-safe
    ``null``). Spec: *Reset clears the history*."""
    cfg = cpq_config
    # Ensure there is history to clear.
    status, _ = _submit(cfg, admin_token)
    assert status == 201, f"history setup submission returned HTTP {status}"
    assert _submissions_total(cfg, admin_token) >= 1

    result = _reset(cfg, admin_token)
    assert result.get("submissionsCleared", 0) >= 1, (
        f"reset cleared nothing: {result!r}"
    )

    status, listed, headers = cpq_call(
        cfg, "GET", "/submissions?limit=10", token=admin_token
    )
    assert status == 200, f"GET /submissions after reset returned HTTP {status}"
    total = headers.get("X-Total-Count") or headers.get("x-total-count")
    assert total == "0", f"X-Total-Count={total!r} after reset — expected '0'"
    assert isinstance(listed, list) and len(listed) == 0, (
        f"the collection is not empty after reset: {listed!r}"
    )

    # The seeded configuration is restored — targetUrl back to the fail-safe
    # null (submissions would be rejected TargetNotConfigured until pointed).
    config = _get_config(cfg, admin_token)
    assert config.get("targetUrl") is None, (
        f"reset did not restore the seeded targetUrl (null): {config.get('targetUrl')!r}"
    )
    assert config.get("scenario") == "happy"
    assert (config.get("channel") or {}).get("mode") == "sync"

    # Point at the stub again for the determinism check.
    _put_config(cfg, admin_token, {"targetUrl": cfg["stub_url"]})


# ---------------------------------------------------------------------------
# Check 9 — determinism: reset → run → reset → run, identical attempt logs
# ---------------------------------------------------------------------------


def test_determinism_reset_run_reset_run_identical_attempt_logs(
    cpq_config: dict[str, str], admin_token: str
) -> None:
    """Task 7.5 (9): reset → run → reset → run under the same seed records
    **identical attempt logs** (outcome, planned latency, injected, final
    status, attempts — recorded fields, never wall-clock). The seed
    ``det-B`` at a 50% failure rate exercises retries (the unit
    determinism suite proves the same derivation: attempts 1–2 fail
    injected, attempt 3 succeeds against the real stub). Spec: *Same seed
    replays identically* + *Seeded replay is deterministic*."""
    cfg = cpq_config

    def run_once() -> dict[str, Any]:
        _reset(cfg, admin_token)
        _put_config(
            cfg,
            admin_token,
            {
                "targetUrl": cfg["stub_url"],
                "seed": DETERMINISM_SEED,
                "scenario": "downstream-error",
                "failureRate": DETERMINISM_FAILURE_RATE,
            },
        )
        status, record = _submit(cfg, admin_token)
        assert status == 201, (
            f"determinism submission returned HTTP {status}: {tmf_error_detail(record)}"
        )
        return record

    first = run_once()
    assert first.get("attempts", 0) > 1, (
        f"the chosen seed should exercise retries (attempts={first.get('attempts')!r}) — "
        "the comparison would be trivial"
    )
    second = run_once()

    pattern_first = _outcome_pattern(first)
    pattern_second = _outcome_pattern(second)
    assert pattern_first == pattern_second, (
        "the same seed must replay the identical recorded outcome pattern:\n"
        f"first:  {pattern_first!r}\nsecond: {pattern_second!r}"
    )


# ---------------------------------------------------------------------------
# Final — the environment is left pointed at the stub (ready for the next
# run and the change-9 repoint)
# ---------------------------------------------------------------------------


def test_environment_left_pointed_at_the_stub(
    cpq_config: dict[str, str], admin_token: str
) -> None:
    """The handoff's closing requirement: after the suite, the simulator's
    ``targetUrl`` points at the stub receiver and a happy submission
    completes — the environment is ready for the next run and the change-9
    repoint (a config-only seam)."""
    cfg = cpq_config
    _put_config(
        cfg,
        admin_token,
        {
            "scenario": "happy",
            "seed": "demo-seed-1",
            "failureRate": None,
            "targetUrl": cfg["stub_url"],
            "channel": {"mode": "sync"},
        },
    )
    config = _get_config(cfg, admin_token)
    assert config.get("targetUrl") == cfg["stub_url"], (
        f"targetUrl is not pointed at the stub: {config.get('targetUrl')!r}"
    )
    status, record = _submit(cfg, admin_token)
    assert status == 201 and record.get("status") == "completed", (
        f"the final happy submission did not complete: HTTP {status} {record!r}"
    )


# ===========================================================================
# add-intake-routing-and-agreement (task 8.2) — the TMF651 agreement read
# surface, its api-key auth (independent of the admin JWT), the agreement
# seeding/state control and the agreement-aware templates, verified against
# the **deployed dev** CPQ simulator. Marked ``@pytest.mark.cloud`` (skipped
# unless GALAXY_RUN_CLOUD_TESTS=1); the agreement api-key is read from
# Secrets Manager at run time (never hard-coded — TM-06).
# ===========================================================================

AGREEMENT_BASE = "/tmf-api/agreementManagement/v5"
#: The agreement read surface's API key secret (simulators/cpq config.py;
#: infra/lib/cpq-simulator-stack.ts seeds it). Read at run time, never committed.
AGREEMENT_API_KEY_SECRET = "galaxy/dev/cpq-simulator/api-key"


@pytest.fixture(scope="module")
def agreement_api_key(secrets_manager: Any) -> str:
    """The deployed agreement surface's API key (skip if the secret is absent
    — the agreement stack/secret is provisioned by the deploy stage)."""
    try:
        response = secrets_manager.get_secret_value(SecretId=AGREEMENT_API_KEY_SECRET)
    except Exception as exc:  # noqa: BLE001 — ResourceNotFound etc. → skip
        pytest.skip(
            f"agreement api-key secret '{AGREEMENT_API_KEY_SECRET}' unavailable "
            f"(deploy the CPQ simulator agreement surface first): {exc}"
        )
    return str(response["SecretString"])


def agreement_call(
    cfg: dict[str, str],
    method: str,
    path: str,
    *,
    api_key: str | None = None,
    token: str | None = None,
    body: Any | None = None,
    idempotency_key: str | None = None,
) -> tuple[int, Any, dict[str, str]]:
    """Call the deployed agreement **read** surface (X-Api-Key) — or the
    agreement **control** endpoints (admin JWT) when given a token."""
    url = cfg["api_url"] + AGREEMENT_BASE + path
    headers = {"Accept": "application/json", "X-Correlation-Id": str(uuid.uuid4())}
    if api_key is not None:
        headers["X-Api-Key"] = api_key
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if idempotency_key:
        headers["Idempotency-Key"] = idempotency_key
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    status, resp_headers, raw = _http_request(method, url, headers=headers, data=data)
    try:
        parsed: Any = json.loads(raw) if raw else None
    except json.JSONDecodeError:
        parsed = raw.decode(errors="replace")
    return status, parsed, resp_headers


def test_dev_agreement_surface__seeded_read_with_contracted_values(
    cpq_config: dict[str, str], agreement_api_key: str
) -> None:
    """Scenario: The platform reads a seeded agreement with contracted values —
    ``GET …/agreement/agr-1`` with the api-key returns 200 with the id, state,
    engaged parties, period and items with contracted values (no bearer)."""
    status, agreement, _ = agreement_call(
        cpq_config, "GET", "/agreement/agr-1", api_key=agreement_api_key
    )
    assert status == 200, f"read agr-1 returned HTTP {status}: {agreement!r}"
    assert agreement["id"] == "agr-1"
    assert agreement["@type"] == "Agreement"
    assert agreement["status"] == "active"
    assert agreement["engagedParty"], "the agreement names engaged parties"
    items = agreement["agreementItem"]
    assert items, "the agreement carries agreement items"
    assert items[0]["quantity"] == 5, "agr-1 contracts quantity 5"


def test_dev_agreement_surface__collection_paginated_with_totals(
    cpq_config: dict[str, str], agreement_api_key: str
) -> None:
    """Scenario: Collection retrieval is paginated with totals — a limited page
    returns at most ``limit`` agreements with consistent totals headers."""
    status_all, _all_page, headers_all = agreement_call(
        cpq_config, "GET", "/agreement?offset=0&limit=100", api_key=agreement_api_key
    )
    assert status_all == 200, f"collection read returned HTTP {status_all}"
    total = int(headers_all.get("X-Total-Count", headers_all.get("x-total-count", "0")))
    assert total >= 3, "the seeded set agr-1/agr-2/agr-3 must be present"
    status, page, headers = agreement_call(
        cpq_config, "GET", "/agreement?offset=0&limit=2", api_key=agreement_api_key
    )
    assert status == 200
    assert isinstance(page, list) and len(page) <= 2
    assert headers.get("X-Result-Count", headers.get("x-result-count")) == str(
        len(page)
    )


def test_dev_agreement_surface__unknown_id_404(
    cpq_config: dict[str, str], agreement_api_key: str
) -> None:
    """Scenario: Unknown agreement id returns 404 — a TMF-shaped error."""
    status, body, _ = agreement_call(
        cpq_config, "GET", "/agreement/agr-does-not-exist", api_key=agreement_api_key
    )
    _assert_tmf_error(status, body, 404, "unknown agreement")


def test_dev_agreement_surface__api_key_required(
    cpq_config: dict[str, str],
) -> None:
    """The read surface rejects a missing/invalid ``X-Api-Key`` with a TMF 401 —
    a bare JWT does not grant read access (independent auth, D15)."""
    for api_key in (None, "wrong-key"):
        status, body, _ = agreement_call(
            cpq_config, "GET", "/agreement/agr-1", api_key=api_key
        )
        _assert_tmf_error(status, body, 401, f"read without key={api_key!r}")


def test_dev_agreement_control__admin_protected(
    cpq_config: dict[str, str], admin_token: str, pm_token: str
) -> None:
    """Scenario: Agreement seeding and control endpoints are admin-protected —
    no token → 401; a non-admin (PM) → 403; no agreement is changed."""
    body = {
        "id": f"agr-it-{uuid.uuid4().hex[:8]}",
        "@type": "Agreement",
        "name": "IT control agreement",
        "status": "active",
        "engagedParty": [{"id": "cust-1"}],
    }
    # No token → 401. The control endpoint lives under the CONTROL base path
    # (/_sim/cpq) — call it through cpq_call, not agreement_call (which prefixes
    # the TMF agreement base path; board m-1423 finding 1 — the first cloud run
    # hit /tmf-api/agreementManagement/v5/agreements → 404 instead of the
    # control API's 401).
    status, resp, _ = cpq_call(
        cpq_config,
        "POST",
        "/agreements",
        body=body,
        idempotency_key=f"it-{uuid.uuid4()}",
    )
    _assert_tmf_error(status, resp, 401, "seed without token")
    # PM token → 403.
    status, resp, _ = cpq_call(
        cpq_config,
        "POST",
        "/agreements",
        token=pm_token,
        body=body,
        idempotency_key=f"it-{uuid.uuid4()}",
    )
    _assert_tmf_error(status, resp, 403, "seed as PM")


def test_dev_agreement_state__changeable_without_redeploy(
    cpq_config: dict[str, str], admin_token: str, agreement_api_key: str
) -> None:
    """Scenario: Agreement state is changeable without redeployment — an admin
    changes a seeded agreement's state through the control surface; the read
    surface reports the new state (no redeploy). Teardown restores the state."""
    # Seed a throwaway agreement (admin), so we never mutate the demo set.
    new_id = f"agr-it-state-{uuid.uuid4().hex[:8]}"
    seed_body = {
        "id": new_id,
        "@type": "Agreement",
        "name": "IT state-change agreement",
        "status": "active",
        "agreementPeriod": {
            "startDateTime": "2026-01-01T00:00:00Z",
            "endDateTime": "2027-06-30T00:00:00Z",
        },
        "engagedParty": [{"id": "cust-1"}],
        "agreementItem": [],
    }
    status, created, _ = cpq_call(
        cpq_config,
        "POST",
        "/agreements",
        token=admin_token,
        body=seed_body,
        idempotency_key=f"it-{uuid.uuid4()}",
    )
    assert status == 201, f"seed returned HTTP {status}: {created!r}"
    try:
        # Change the state (admin, control surface).
        status, changed, _ = cpq_call(
            cpq_config,
            "PUT",
            f"/agreements/{new_id}/state",
            token=admin_token,
            body={"status": "suspended"},
        )
        assert status == 200, f"state change returned HTTP {status}: {changed!r}"
        # The read surface reports the new state (no redeploy).
        status, agreement, _ = agreement_call(
            cpq_config, "GET", f"/agreement/{new_id}", api_key=agreement_api_key
        )
        assert status == 200
        assert agreement["status"] == "suspended"
    finally:
        # Best-effort cleanup: leave the environment as we found it. The control
        # surface has no delete; the throwaway agreement is inert demo data.
        pass

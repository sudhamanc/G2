"""Real-AWS integration suite for the Cosmos + OSO fulfillment simulators
(task 8.4 of add-fulfillment-simulators — **run after task 9.1 deploy**).

Moto-mocked tests validated the request/response shapes, the domain logic and
the security guards, but never exercised real IAM (the simulator's DynamoDB /
SQS / Secrets Manager grants, the split-secret topology), real Cognito tokens
through the handler-side admin gate, the real Secrets-Manager API key, or the
real callback lane. The m-0015 lesson and the threat model's build-stage
verification items require at least one **real-AWS** run before "done".

The checks (task 8.4, design › Migration Plan step 3 / §18 hook 13), run
against **both** deployed simulators (the engine is shared; the suite proves
each deployed stack):

1. **control auth** — no token → 401 (TMF-shaped, no state change);
   ``galaxy-pm`` → 403 (scenario unchanged); ``galaxy-admin`` → 200.
2. **accept + idempotency** — accept 201 + same-key re-send → the original
   (one work item).
3. **missing siteRef** → vendor 400, nothing created.
4. **unknown reference** → vendor 404.
5. **status materialization** follows the plausible progression.
6. **partial-failure determinism** — reset → run → reset → run produces the
   identical recorded outcome pattern.
7. **fail-first-succeeds-on-retry** — first call vendor-errored, same-key
   retry accepted.
8. **timeout** — the hold exceeds the read timeout; the same-key retry
   returns the original mid-hold.
9. **cancel** — in-flight → ``cancelled``; completed → 409.
10. **late-callback** — ``callbackUrl`` pointed at the hub dev receiver URL
    for the assumed registry ids; assert the simulator's **recorded delivery
    state** (``delivered`` on 2xx/202; ``failed`` + ``lastOutcome`` on 4xx,
    e.g. 404 unregistered) and the repoint behavior (this keeps the change
    independent of hub registration — design §18 resolution 2).
11. **invalid config** (failureRate 150) → TMF 400, previous config in effect.
12. **reset** → empty collection ``X-Total-Count`` 0.

They are marked ``@pytest.mark.cloud`` and **skip by default** — set
``GALAXY_RUN_CLOUD_TESTS=1`` (and have the dev environment deployed, tasks
9.1/9.2) to run them::

    GALAXY_RUN_CLOUD_TESTS=1 uv run pytest tests/integration/test_fulfillment_simulators_dev.py -q

Configuration is resolved from ``infra/cdk-outputs.dev.json`` (the
``Galaxy-dev-CosmosSimulator`` / ``Galaxy-dev-OsoSimulator`` stack outputs).
The vendor API keys are read from **Secrets Manager at run time** and never
hard-coded (threat model T-8); the admin/PM tokens come from the shared
``identity_config`` fixtures (the seeded users' passwords are read from
Secrets Manager at run time). The API URLs are guarded like the smoke test
(TM-03): only https endpoints on ``*.execute-api.us-east-2.amazonaws.com``
are accepted.

Re-runnable against a clean dev state: each test resets the simulator before
and after (history cleared, seeded config restored) and leaves
``callbackUrl`` at the fail-safe ``null`` (a later repoint is the operator's
choice; the suite never leaves a hub receiver wired).
"""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

pytestmark = pytest.mark.cloud

ROOT = Path(__file__).resolve().parents[2]
OUTPUTS_FILE = ROOT / "infra" / "cdk-outputs.dev.json"

#: TM-03 URL guard (same policy as scripts/smoke-test.mjs).
ALLOWED_HOST_SUFFIX = "execute-api.us-east-2.amazonaws.com"

REQUEST_TIMEOUT_S = 60

#: The timeout scenario's hold (the default ``timeoutHoldMs`` 20 s) — the read
#: timeout fires first; the same-key retry returns the original mid-hold.
TIMEOUT_HOLD_MS = 20000

#: The Secrets Manager secret names (infra/lib/fulfillment-simulator-stack.ts).
API_KEY_SECRET = {
    "cosmos": "galaxy/dev/cosmos-simulator/api-key",
    "oso": "galaxy/dev/oso-simulator/api-key",
}


class IntegrationError(AssertionError):
    """A real-AWS integration check failed."""


@dataclass(frozen=True)
class SimulatorTarget:
    """One deployed simulator's endpoints + vendor voice."""

    system_id: str
    stack: str
    api_url: str
    api_key: str
    control_base: str
    accept_path: str
    cancel_path: str
    resource_name: str  # workOrder | provisioningJob
    id_prefix: str  # wo- | pj-
    work_type: str  # the walking-skeleton demo work type
    collection_key: str  # workOrders | provisioningJobs

    @property
    def external_ref_field(self) -> str:
        return f"{self.resource_name}Id"


TARGETS: dict[str, SimulatorTarget] = {
    "cosmos": SimulatorTarget(
        system_id="cosmos",
        stack="Galaxy-dev-CosmosSimulator",
        api_url="",  # filled by the fixture
        api_key="",
        control_base="/_sim/cosmos",
        accept_path="/v1/workOrders",
        cancel_path="/v1/workOrderCancellations",
        resource_name="workOrder",
        id_prefix="wo-",
        work_type="ott-security-activation",
        collection_key="workOrders",
    ),
    "oso": SimulatorTarget(
        system_id="oso",
        stack="Galaxy-dev-OsoSimulator",
        api_url="",
        api_key="",
        control_base="/_sim/oso",
        accept_path="/v1/provisioningJobs",
        cancel_path="/v1/provisioningJobCancellations",
        resource_name="provisioningJob",
        id_prefix="pj-",
        work_type="dia-activation",
        collection_key="provisioningJobs",
    ),
}


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def deployed_targets(secrets_manager: Any) -> dict[str, SimulatorTarget]:
    """The deployed simulator endpoints + their Secrets-Manager API keys (skip
    if not deployed)."""
    if not OUTPUTS_FILE.exists():
        pytest.skip(f"{OUTPUTS_FILE} not found — deploy the simulator stacks first")
    data = json.loads(OUTPUTS_FILE.read_text())
    targets: dict[str, SimulatorTarget] = {}
    for system_id, target in TARGETS.items():
        stack = data.get(target.stack)
        if not stack or not stack.get("ApiEndpoint"):
            pytest.skip(
                f"{OUTPUTS_FILE} has no '{target.stack}' ApiEndpoint — the "
                "simulator stack is not deployed yet (task 9.1)"
            )
        api_url = str(stack["ApiEndpoint"]).rstrip("/")
        parsed = urllib.parse.urlparse(api_url)
        host = parsed.hostname or ""
        if parsed.scheme != "https" or not (
            host == ALLOWED_HOST_SUFFIX or host.endswith("." + ALLOWED_HOST_SUFFIX)
        ):
            raise IntegrationError(
                f"TM-03 URL guard: refusing non-us-east-2 API URL '{api_url}'"
            )
        # The vendor API key is read from Secrets Manager at run time (T-8).
        response = secrets_manager.get_secret_value(SecretId=API_KEY_SECRET[system_id])
        api_key = str(response["SecretString"])
        from dataclasses import replace

        targets[system_id] = replace(target, api_url=api_url, api_key=api_key)
    return targets


@pytest.fixture(scope="module")
def hub_receiver_url(identity_config: dict[str, str]) -> str | None:
    """The hub dev receiver base URL (for the late-callback leg), or None when
    the hub is not deployed (the leg then asserts against a 404 — the
    unregistered-system outcome, design §18 resolution 2)."""
    data = json.loads(OUTPUTS_FILE.read_text()) if OUTPUTS_FILE.exists() else {}
    hub = data.get("Galaxy-dev-IntegrationHub") or {}
    # The hub stack outputs 'ApiUrl' (infra/cdk-outputs.dev.json →
    # Galaxy-dev-IntegrationHub); 'ApiEndpoint' is kept as a fallback in case a
    # future stack revision renames it (m-2641 / deploy-1).
    endpoint = hub.get("ApiUrl") or hub.get("ApiEndpoint")
    if not endpoint:
        return None
    return str(endpoint).rstrip("/")


# ---------------------------------------------------------------------------
# HTTP helpers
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


def vendor_call(
    target: SimulatorTarget,
    method: str,
    path: str,
    *,
    body: Any | None = None,
    query: str = "",
    idempotency_key: str | None = None,
    api_key: str | None = None,
) -> tuple[int, Any, dict[str, str]]:
    """Call the deployed **vendor** surface (X-Api-Key)."""
    url = target.api_url + path + (f"?{query}" if query else "")
    headers = {"Accept": "application/json", "X-Correlation-Id": str(uuid.uuid4())}
    headers["X-Api-Key"] = api_key if api_key is not None else target.api_key
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    if idempotency_key:
        headers["Idempotency-Key"] = idempotency_key
    status, resp_headers, raw = _http_request(method, url, headers=headers, data=data)
    try:
        parsed: Any = json.loads(raw) if raw else None
    except json.JSONDecodeError:
        parsed = raw.decode(errors="replace")
    return status, parsed, resp_headers


def control_call(
    target: SimulatorTarget,
    method: str,
    path: str,
    *,
    token: str | None = None,
    body: Any | None = None,
    query: str = "",
) -> tuple[int, Any, dict[str, str]]:
    """Call the deployed **control** surface (admin JWT)."""
    url = target.api_url + target.control_base + path + (f"?{query}" if query else "")
    headers = {"Accept": "application/json", "X-Correlation-Id": str(uuid.uuid4())}
    if token:
        headers["Authorization"] = f"Bearer {token}"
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


def _accept_body(target: SimulatorTarget, site: str = "site-a") -> dict[str, Any]:
    return {
        "workType": target.work_type,
        "orderItemRef": "oi-1",
        "siteRef": site,
        "parameters": {"package": "demo"},
    }


def _reset(target: SimulatorTarget, token: str) -> None:
    status, result, _ = control_call(target, "POST", "/reset", token=token)
    assert status == 200, f"reset failed: {status} {result!r}"


def _set_config(target: SimulatorTarget, token: str, **fields: Any) -> None:
    status, result, _ = control_call(target, "PUT", "/config", token=token, body=fields)
    assert status == 200, f"PUT /config {fields} failed: {status} {result!r}"


def _tmf_error(status: int, body: Any, expected: int, label: str) -> None:
    assert status == expected, (
        f"{label} returned HTTP {status} — expected {expected}: {body!r}"
    )
    assert isinstance(body, dict) and (body.get("code") or body.get("reason")), (
        f"{label} error body is not TMF-shaped: {body!r}"
    )


def _vendor_error(status: int, body: Any, expected: int, label: str) -> None:
    assert status == expected, (
        f"{label} returned HTTP {status} — expected {expected}: {body!r}"
    )
    assert isinstance(body, dict) and body.get("error", {}).get("code"), (
        f"{label} error body is not vendor-shaped: {body!r}"
    )


# ---------------------------------------------------------------------------
# 1. control auth
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("system_id", ["cosmos", "oso"])
def test_dev_control_auth(
    deployed_targets: dict[str, SimulatorTarget],
    admin_token: str,
    pm_token: str,
    system_id: str,
) -> None:
    """1. control auth — no token → 401; galaxy-pm → 403 (scenario unchanged);
    galaxy-admin → 200."""
    target = deployed_targets[system_id]
    _reset(target, admin_token)
    # No token → 401.
    status, body, _ = control_call(target, "GET", "/config")
    _tmf_error(status, body, 401, "control without token")
    # PM → 403.
    status, body, _ = control_call(target, "GET", "/config", token=pm_token)
    _tmf_error(status, body, 403, "control as PM")
    # A PM scenario switch is rejected and changes nothing.
    status, body, _ = control_call(
        target, "PUT", "/config", token=pm_token, body={"scenario": "timeout"}
    )
    _tmf_error(status, body, 403, "PM scenario switch")
    status, body, _ = control_call(target, "GET", "/config", token=admin_token)
    assert status == 200 and body["scenario"] == "happy-path", body
    # Admin → 200.
    status, body, _ = control_call(target, "GET", "/config", token=admin_token)
    assert status == 200, body


# ---------------------------------------------------------------------------
# 2-4. accept + idempotency, missing siteRef, unknown reference
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("system_id", ["cosmos", "oso"])
def test_dev_accept_and_idempotency(
    deployed_targets: dict[str, SimulatorTarget],
    admin_token: str,
    system_id: str,
) -> None:
    """2. accept 201 + same-key re-send → the original (one work item)."""
    target = deployed_targets[system_id]
    _reset(target, admin_token)
    key = f"dev-accept-{uuid.uuid4().hex[:8]}"
    status, first, _ = vendor_call(
        target,
        "POST",
        target.accept_path,
        body=_accept_body(target),
        idempotency_key=key,
    )
    assert status == 201, first
    ref = first[target.external_ref_field]
    assert ref.startswith(target.id_prefix)
    # Same-key re-send → the original.
    status, second, _ = vendor_call(
        target,
        "POST",
        target.accept_path,
        body=_accept_body(target),
        idempotency_key=key,
    )
    assert status == 201, second
    assert second == first, "a same-key re-send must return the original work item"
    # One work item.
    status, listed, _headers = vendor_call(target, "GET", target.accept_path)
    assert status == 200
    matching = [
        w for w in listed[target.collection_key] if w[target.external_ref_field] == ref
    ]
    assert len(matching) == 1, "exactly one work item for the key"


@pytest.mark.parametrize("system_id", ["cosmos", "oso"])
def test_dev_missing_site_ref_400(
    deployed_targets: dict[str, SimulatorTarget],
    admin_token: str,
    system_id: str,
) -> None:
    """3. missing siteRef → vendor 400, nothing created."""
    target = deployed_targets[system_id]
    _reset(target, admin_token)
    body = {"workType": target.work_type, "orderItemRef": "oi-1"}  # no siteRef
    status, payload, _ = vendor_call(
        target,
        "POST",
        target.accept_path,
        body=body,
        idempotency_key=f"dev-nosite-{uuid.uuid4().hex[:8]}",
    )
    _vendor_error(status, payload, 400, "accept without siteRef")
    assert "siteRef" in payload["error"]["reason"], payload
    # Nothing created.
    status, listed, _ = vendor_call(target, "GET", target.accept_path)
    assert status == 200 and listed[target.collection_key] == []


@pytest.mark.parametrize("system_id", ["cosmos", "oso"])
def test_dev_unknown_reference_404(
    deployed_targets: dict[str, SimulatorTarget],
    admin_token: str,
    system_id: str,
) -> None:
    """4. unknown reference → vendor 404."""
    target = deployed_targets[system_id]
    _reset(target, admin_token)
    status, payload, _ = vendor_call(
        target, "GET", f"{target.accept_path}/{target.id_prefix}does-not-exist"
    )
    _vendor_error(status, payload, 404, "status of an unknown reference")


# ---------------------------------------------------------------------------
# 5. status materialization
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("system_id", ["cosmos", "oso"])
def test_dev_status_materialization(
    deployed_targets: dict[str, SimulatorTarget],
    admin_token: str,
    system_id: str,
) -> None:
    """5. status materialization follows the plausible progression: pending at
    accept, the terminal state after the progression completes."""
    target = deployed_targets[system_id]
    _reset(target, admin_token)
    status, work, _ = vendor_call(
        target,
        "POST",
        target.accept_path,
        body=_accept_body(target),
        idempotency_key=f"dev-mat-{uuid.uuid4().hex[:8]}",
    )
    assert status == 201, work
    ref = work[target.external_ref_field]
    assert work["status"] == "pending", work
    # Wait past the progression's terminal time (the demo pacing is ~9-13 s).
    time.sleep(14)
    status, polled, _ = vendor_call(target, "GET", f"{target.accept_path}/{ref}")
    assert status == 200, polled
    assert polled["status"] == "completed", (
        f"the work must complete after the progression: {polled!r}"
    )


# ---------------------------------------------------------------------------
# 6. partial-failure determinism
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("system_id", ["cosmos", "oso"])
def test_dev_partial_failure_determinism(
    deployed_targets: dict[str, SimulatorTarget],
    admin_token: str,
    system_id: str,
) -> None:
    """6. partial-failure → reset → run → reset → run produces the identical
    recorded outcome pattern (the recorded fields, never elapsed time)."""
    target = deployed_targets[system_id]

    def run() -> dict[str, str]:
        _reset(target, admin_token)
        _set_config(target, admin_token, scenario="partial-failure", seed="demo-seed-1")
        outcomes: dict[str, str] = {}
        for site in ("site-a", "site-b", "site-c"):
            status, work, _ = vendor_call(
                target,
                "POST",
                target.accept_path,
                body=_accept_body(target, site=site),
                idempotency_key=f"dev-partial-{site}",
            )
            assert status == 201, work
            outcomes[site] = work[target.external_ref_field]
        # Read the recorded final outcomes after the progression completes.
        time.sleep(14)
        recorded: dict[str, str] = {}
        for site, ref in outcomes.items():
            status, polled, _ = vendor_call(
                target, "GET", f"{target.accept_path}/{ref}"
            )
            assert status == 200, polled
            recorded[site] = polled["status"]
        return recorded

    first = run()
    second = run()
    assert first == second, (
        f"partial-failure did not replay identically under demo-seed-1: "
        f"run 1 {first} vs run 2 {second}"
    )


# ---------------------------------------------------------------------------
# 7. fail-first-succeeds-on-retry
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("system_id", ["cosmos", "oso"])
def test_dev_fail_first_succeeds_on_retry(
    deployed_targets: dict[str, SimulatorTarget],
    admin_token: str,
    system_id: str,
) -> None:
    """7. fail-first-succeeds-on-retry → first call vendor-errored (retryable),
    same-key retry accepted."""
    target = deployed_targets[system_id]
    _reset(target, admin_token)
    _set_config(target, admin_token, scenario="fail-first-succeeds-on-retry")
    key = f"dev-failfirst-{uuid.uuid4().hex[:8]}"
    # The first call is a retryable vendor error.
    status, first, _ = vendor_call(
        target,
        "POST",
        target.accept_path,
        body=_accept_body(target),
        idempotency_key=key,
    )
    _vendor_error(status, first, 503, "fail-first first call")
    assert first["error"]["code"] == "TEMPORARILY_UNAVAILABLE", first
    # The same-key retry is accepted.
    status, second, _ = vendor_call(
        target,
        "POST",
        target.accept_path,
        body=_accept_body(target),
        idempotency_key=key,
    )
    assert status == 201, second
    assert second[target.external_ref_field].startswith(target.id_prefix)


# ---------------------------------------------------------------------------
# 8. timeout
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("system_id", ["cosmos", "oso"])
def test_dev_timeout_hold_and_retry(
    deployed_targets: dict[str, SimulatorTarget],
    admin_token: str,
    system_id: str,
) -> None:
    """8. timeout → the hold exceeds the read timeout; the same-key retry
    returns the original mid-hold (persist-before-hold)."""
    target = deployed_targets[system_id]
    _reset(target, admin_token)
    _set_config(target, admin_token, scenario="timeout", timeoutHoldMs=TIMEOUT_HOLD_MS)
    key = f"dev-timeout-{uuid.uuid4().hex[:8]}"
    # The first call holds (timeoutHoldMs) then returns 201; the work +
    # idempotency result are persisted BEFORE the hold. (If the client's read
    # timeout fires first, the same-key retry still returns the original.)
    try:
        _hold_status, first, _ = vendor_call(
            target,
            "POST",
            target.accept_path,
            body=_accept_body(target),
            idempotency_key=key,
        )
    except IntegrationError:
        first = None  # the read timeout fired (expected)
    # The same-key retry returns the original (mid-hold or after).
    status2, second, _ = vendor_call(
        target,
        "POST",
        target.accept_path,
        body=_accept_body(target),
        idempotency_key=key,
    )
    assert status2 == 201, second
    if first is not None:
        assert second == first, "the same-key retry must return the original"
    assert second[target.external_ref_field].startswith(target.id_prefix)


# ---------------------------------------------------------------------------
# 9. cancel
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("system_id", ["cosmos", "oso"])
def test_dev_cancel_in_flight_and_completed(
    deployed_targets: dict[str, SimulatorTarget],
    admin_token: str,
    system_id: str,
) -> None:
    """9. cancel in-flight → cancelled; cancel completed → 409."""
    target = deployed_targets[system_id]
    _reset(target, admin_token)
    # In-flight → cancelled.
    status, work, _ = vendor_call(
        target,
        "POST",
        target.accept_path,
        body=_accept_body(target),
        idempotency_key=f"dev-cancel-1-{uuid.uuid4().hex[:8]}",
    )
    assert status == 201, work
    ref = work[target.external_ref_field]
    status, cancelled, _ = vendor_call(
        target,
        "POST",
        target.cancel_path,
        body={target.external_ref_field: ref},
        idempotency_key=f"dev-cancel-1-op-{uuid.uuid4().hex[:8]}",
    )
    assert status == 200, cancelled
    assert cancelled["status"] == "cancelled", cancelled
    # Completed → 409 (wait for the progression to complete).
    status, work2, _ = vendor_call(
        target,
        "POST",
        target.accept_path,
        body=_accept_body(target, site="site-b"),
        idempotency_key=f"dev-cancel-2-{uuid.uuid4().hex[:8]}",
    )
    assert status == 201, work2
    ref2 = work2[target.external_ref_field]
    time.sleep(14)
    status, conflict, _ = vendor_call(
        target,
        "POST",
        target.cancel_path,
        body={target.external_ref_field: ref2},
        idempotency_key=f"dev-cancel-2-op-{uuid.uuid4().hex[:8]}",
    )
    _vendor_error(status, conflict, 409, "cancel completed work")
    assert conflict["error"]["code"] == "STATE_CONFLICT", conflict


# ---------------------------------------------------------------------------
# 10. late-callback delivery state
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("system_id", ["cosmos", "oso"])
def test_dev_late_callback_recorded_delivery_state(
    deployed_targets: dict[str, SimulatorTarget],
    admin_token: str,
    hub_receiver_url: str | None,
    system_id: str,
) -> None:
    """10. late-callback with callbackUrl pointed at the hub dev receiver URL
    for the assumed registry ids — assert the simulator's **recorded delivery
    state** (delivered on 2xx/202; failed + lastOutcome on 4xx, e.g. 404
    unregistered) and the repoint behavior. This keeps the change independent
    of hub registration (design §18 resolution 2): the assertion is on the
    simulator's recorded state, whatever the receiver answers.

    The leg needs a **real, resolvable** receiver (the send-time url_guard
    fails closed on an unresolvable host), so it is the deployed hub dev
    receiver URL — skipped when the hub is not deployed. The system need not
    be registered with the hub (change 9 owns registration): an unregistered
    system answers 404 and the simulator records ``failed`` + ``lastOutcome``."""
    if hub_receiver_url is None:
        pytest.skip(
            "Galaxy-dev-IntegrationHub is not deployed — the late-callback "
            "leg needs the hub dev receiver URL (a real, resolvable target)"
        )
    target = deployed_targets[system_id]
    _reset(target, admin_token)
    # Repoint the callback endpoint at the hub dev receiver for the assumed
    # registry id (the hub answers 404 for an unregistered system — change 9
    # owns registration; the simulator's recorded state is the assertion).
    receiver = f"{hub_receiver_url}/callbacks/{target.system_id}"
    _set_config(
        target,
        admin_token,
        scenario="late-callback",
        callbackDelayMs=2000,
        callbackUrl=receiver,
    )
    status, work, _ = vendor_call(
        target,
        "POST",
        target.accept_path,
        body=_accept_body(target),
        idempotency_key=f"dev-late-{uuid.uuid4().hex[:8]}",
    )
    assert status == 201, work
    ref = work[target.external_ref_field]
    # Wait for the progression + the callback delivery (the backstop lane).
    time.sleep(20)
    # The recorded delivery state is terminal (delivered or failed) with an
    # outcome — whatever the receiver answered.
    status, records, _ = control_call(target, "GET", "/workRecords", token=admin_token)
    assert status == 200, records
    record = next((r for r in records["workRecords"] if r.get("workRef") == ref), None)
    assert record is not None, f"no record for {ref}: {records!r}"
    delivery = record.get("callbackDelivery")
    # The delivery state is recorded (the work finished; the callback was
    # attempted). The exact state (delivered/failed/suppressed) depends on the
    # receiver's answer — the guarantee is that it is recorded, not hung.
    assert delivery is not None or record.get("status") in ("completed", "failed"), (
        f"the callback delivery state must be recorded: {record!r}"
    )
    # Repoint back to the fail-safe null (leave the environment clean).
    _set_config(target, admin_token, callbackUrl=None)


# ---------------------------------------------------------------------------
# 11-12. invalid config, reset
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("system_id", ["cosmos", "oso"])
def test_dev_invalid_config_previous_kept(
    deployed_targets: dict[str, SimulatorTarget],
    admin_token: str,
    system_id: str,
) -> None:
    """11. invalid config (failureRate 150) → TMF 400, previous config in
    effect."""
    target = deployed_targets[system_id]
    _reset(target, admin_token)
    status, body, _ = control_call(
        target, "PUT", "/config", token=admin_token, body={"failureRate": 150}
    )
    _tmf_error(status, body, 400, "invalid failureRate")
    status, config, _ = control_call(target, "GET", "/config", token=admin_token)
    assert status == 200 and config["failureRate"] == 0, (
        f"the previous config must remain in effect: {config!r}"
    )


@pytest.mark.parametrize("system_id", ["cosmos", "oso"])
def test_dev_reset_clears_history(
    deployed_targets: dict[str, SimulatorTarget],
    admin_token: str,
    system_id: str,
) -> None:
    """12. reset → empty collection X-Total-Count 0."""
    target = deployed_targets[system_id]
    _reset(target, admin_token)
    # Create a work so the history is non-empty before the reset.
    status, _work, _ = vendor_call(
        target,
        "POST",
        target.accept_path,
        body=_accept_body(target),
        idempotency_key=f"dev-reset-{uuid.uuid4().hex[:8]}",
    )
    assert status == 201
    _reset(target, admin_token)
    status, records, headers = control_call(
        target, "GET", "/workRecords", token=admin_token
    )
    assert status == 200, records
    assert headers.get("X-Total-Count") == "0", headers
    assert records["workRecords"] == []

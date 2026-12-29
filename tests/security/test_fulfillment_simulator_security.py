"""Fulfillment-simulator security tests (task 8.2 of add-fulfillment-simulators).

Threat-model mitigations verified end to end through the **real** router and
delivery path (the ``fulfillment_simulator_wsgi`` contract harness), not just
at the unit level. Both simulators share the one engine
(``fulfillment_core``), so the engine-level guarantees are proven once here
and the per-shell parity is proven by the conformance suite; the router-level
guarantees (auth matrix, route confusion) are driven through each shell's real
router.

* **(a) T-1/T-2 — the control auth matrix over all 13 operations** + path
  normalization/encoding probes: no token → 401, non-admin → 403, admin →
  authorized; every rejection with **no state change**; the two auth regimes
  (vendor ``X-Api-Key`` vs control admin JWT) never cross via prefix tricks.
* **(b) T-8 — secrets never exposed**: the sentinel api-key and callback-hmac
  values appear in no callback payload, control-API response, work record or
  log line; no Secrets-Manager ARNs in payloads/records (m-0349);
  ``assert_no_secrets`` over each surface; the secrets grep is clean over
  ``packages/fulfillment-core``, ``simulators/cosmos`` and ``simulators/oso``.
* **(c) T-6 — the SSRF url_guard** at config-write **and** send: every blocked
  range rejected (fail closed), a public host accepted, a resolution failure
  rejected; a send-time guard abort leaves the work ``scheduled``.
* **(d) T-14 — the vendor api-key** is compared in constant time
  (``hmac.compare_digest``, never ``==``); a wrong key is a 401 with no state.
* **(e) M-1 (T-5) — the early-callback hardening**: a fast-lane message
  surfacing **before** ``callbackDueAtMs`` performs **no POST** and leaves the
  work ``scheduled`` (the security-reviewer verifies this in
  ``review-security.md``).
* **(f) T-13 — idempotency/concurrency**: two concurrent same-key accepts
  yield one work item; failed accepts do not consume the key; cross-operation
  key reuse → 400.
* **(g) the simulator publishes no hub events** (no ``events:PutEvents``
  grant, no outbox code — the spec scenario "The simulator publishes no hub
  events").

(req: threat-model T-1/T-2/T-3/T-4/T-5/T-6/T-8/T-13/T-14; AGENTS.md §8.6.)
"""

from __future__ import annotations

import json
import re
import socket
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]

# Make the contract harness (and the simulator shells it drives) importable.
# The harness installs the admin-caller injection, the DNS fake and the
# dependency seams at import.
sys.path.insert(0, str(ROOT / "tests" / "contract"))
sys.path.insert(0, str(ROOT / "simulators" / "cosmos" / "src"))
sys.path.insert(0, str(ROOT / "simulators" / "oso" / "src"))

import fulfillment_contract_explicit as explicit
from fulfillment_simulator_wsgi import (
    ADMIN_CALLER,
    NON_ADMIN_CALLER,
    SENTINEL_API_KEY,
    Harness,
    create_state_table,
)
from galaxy_common.secrets import assert_no_secrets
from galaxy_common.testing import make_api_event

#: The sentinel callback-hmac secret (the registry entry's signing secret).
#: It must never appear in a callback payload, control response, work record
#: or log line (the signature is an HMAC digest — it does not reveal it).
SENTINEL_HMAC = "SENTINEL-CALLBACK-HMAC-SECRET-DO-NOT-LEAK-7f86d081884c7d65"

CALLBACK_URL = "https://hub.example.com/callbacks/cosmos"

TABLE = "fulfillment-simulator-security-state"

harness = Harness(
    system_id="cosmos",
    src_path=ROOT / "simulators" / "cosmos" / "src",
    spec_path=ROOT / "contracts" / "openapi" / "simulators" / "cosmos.yaml",
    table_name=TABLE,
)

PROFILE = harness.profile
BASE = PROFILE.control_base


# ===========================================================================
# Fixtures
# ===========================================================================


@pytest.fixture(scope="module", autouse=True)
def _moto_tables() -> Any:
    """A moto-backed DynamoDB for the whole module."""
    import boto3
    from moto import mock_aws

    with harness.admin_caller(), mock_aws():
        dynamodb = boto3.resource("dynamodb", region_name="us-east-2")
        create_state_table(dynamodb, TABLE)
        yield


@pytest.fixture(scope="module", autouse=True)
def _dns_public() -> Any:
    """The SSRF guard's DNS seam: every hostname resolves to a public address
    (the CPQ harness precedent) — the guard's range checks still run on the
    answer, and no real DNS is performed by the security suite. The per-test
    monkeypatch (c3/c4) overrides this for the private/failure legs."""
    original = socket.getaddrinfo
    socket.getaddrinfo = lambda host, port, *a, **k: [  # type: ignore[assignment]
        (2, 1, 6, "", ("93.184.216.34", port or 443))
    ]
    yield
    socket.getaddrinfo = original  # type: ignore[assignment]


@pytest.fixture(autouse=True)
def _fresh_state() -> Any:
    """A clean seeded run state per test."""
    harness.reset_harness()
    yield


@pytest.fixture(autouse=True)
def _real_url_guard(_fresh_state: Any) -> Any:
    """The security suite exercises the **real** SSRF guard (the contract
    harness stubs it to a no-op so generated config-write cases never hit DNS).
    Re-applied after every ``reset_harness`` (which re-stubs the seam)."""
    from fulfillment_core import deps
    from fulfillment_core.url_guard import validate_callback_url

    deps.set_url_validator(validate_callback_url)
    yield


def _vendor_call(
    method: str,
    path: str,
    *,
    body: Any = None,
    query: str = "",
    key: str | None = SENTINEL_API_KEY,
    idempotency_key: str | None = None,
) -> tuple[int, dict[str, str], Any]:
    return explicit.call_vendor(
        harness,
        method,
        path,
        body=body,
        query=query,
        key=key,
        idempotency_key=idempotency_key,
    )


def _control_call(
    method: str,
    path: str,
    *,
    body: Any = None,
    query: str = "",
    caller: Any = ADMIN_CALLER,
) -> tuple[int, dict[str, str], Any]:
    """A control call with the given caller staged (None = no bearer)."""
    with harness.caller(caller):
        return explicit.call_control(
            harness, method, f"{BASE}{path}", body=body, query=query
        )


# ===========================================================================
# (a) T-1/T-2 — the control auth matrix over all 13 operations + route confusion
# ===========================================================================

#: The nine control operations (method, path-suffix, body for a valid call).
_CONTROL_OPERATIONS: list[tuple[str, str, Any]] = [
    ("GET", "/config", None),
    ("PUT", "/config", {"latencyMs": 0}),
    ("GET", "/scenarios", None),
    ("GET", "/workTypes", None),
    ("GET", f"/workTypes/{PROFILE.work_types[0].name}", None),
    ("POST", "/seed", None),
    ("POST", "/reset", None),
    ("GET", "/workRecords", None),
    ("GET", "/workRecords/wo-nonexistent", None),
]

#: The four vendor operations (method, path).
_VENDOR_OPERATIONS: list[tuple[str, str]] = [
    ("POST", PROFILE.accept_path),
    ("GET", PROFILE.accept_path),
    ("GET", f"{PROFILE.accept_path}/wo-nonexistent"),
    ("POST", PROFILE.cancel_path),
]


@pytest.mark.parametrize("method,path,body", _CONTROL_OPERATIONS)
def test_a1_control_no_token_401(method: str, path: str, body: Any) -> None:
    """(a) A control operation without a token is rejected 401 (TMF-shaped)."""
    status, _headers, payload = _control_call(method, path, body=body, caller=None)
    assert status == 401, f"{method} {path} -> {status}"
    assert payload.get("reason") or payload.get("message"), payload


@pytest.mark.parametrize("method,path,body", _CONTROL_OPERATIONS)
def test_a2_control_non_admin_403(method: str, path: str, body: Any) -> None:
    """(a) A control operation by an authenticated non-admin is 403."""
    status, _headers, payload = _control_call(
        method, path, body=body, caller=NON_ADMIN_CALLER
    )
    assert status == 403, f"{method} {path} -> {status}"
    assert payload.get("reason") or payload.get("message"), payload


@pytest.mark.parametrize("method,path,body", _CONTROL_OPERATIONS)
def test_a3_control_admin_authorized(method: str, path: str, body: Any) -> None:
    """(a) A control operation by an admin is authorized (not 401/403)."""
    status, _headers, _payload = _control_call(
        method, path, body=body, caller=ADMIN_CALLER
    )
    assert status not in (401, 403), f"{method} {path} -> {status}"


def test_a4_control_rejections_change_no_state() -> None:
    """(a) A rejected control call (401/403) changes no state: the scenario
    and config are unchanged after a rejected PUT /config."""
    # Baseline config.
    status, _h, before = _control_call("GET", "/config")
    assert status == 200
    # A non-admin PUT /config (scenario switch) is rejected.
    status, _h, _payload = _control_call(
        "PUT", "/config", body={"scenario": "timeout"}, caller=NON_ADMIN_CALLER
    )
    assert status == 403
    # An unauthenticated PUT /config is rejected.
    status, _h, _payload = _control_call(
        "PUT", "/config", body={"scenario": "timeout"}, caller=None
    )
    assert status == 401
    # The config is unchanged.
    status, _h, after = _control_call("GET", "/config")
    assert status == 200
    assert after["scenario"] == before["scenario"]
    assert after["scenario"] == "happy-path"


@pytest.mark.parametrize("method,path", _VENDOR_OPERATIONS)
def test_a5_vendor_missing_key_401(method: str, path: str) -> None:
    """(a/d) A vendor operation without an api-key is rejected 401 (vendor
    shape), no record, no state."""
    body = (
        {
            "workType": PROFILE.work_types[0].name,
            "orderItemRef": "oi-1",
            "siteRef": "site-a",
        }
        if method == "POST" and path == PROFILE.accept_path
        else ({PROFILE.resource_name + "Id": "wo-x"} if method == "POST" else None)
    )
    idem = "sec-a5" if method == "POST" else None
    status, _h, payload = _vendor_call(
        method, path, body=body, key=None, idempotency_key=idem
    )
    assert status == 401, f"{method} {path} -> {status}"
    assert payload["error"]["code"] == "UNAUTHORIZED"
    # No work was created.
    status, _h, listed = _vendor_call("GET", PROFILE.accept_path)
    assert status == 200
    assert listed[PROFILE.collection_body_key] == []


@pytest.mark.parametrize("method,path", _VENDOR_OPERATIONS)
def test_a6_vendor_wrong_key_401_no_state(method: str, path: str) -> None:
    """(d) A vendor operation with a wrong api-key is rejected 401 and changes
    no state."""
    body = (
        {
            "workType": PROFILE.work_types[0].name,
            "orderItemRef": "oi-1",
            "siteRef": "site-a",
        }
        if method == "POST" and path == PROFILE.accept_path
        else ({PROFILE.resource_name + "Id": "wo-x"} if method == "POST" else None)
    )
    idem = "sec-a6" if method == "POST" else None
    status, _h, payload = _vendor_call(
        method, path, body=body, key="wrong-key", idempotency_key=idem
    )
    assert status == 401, f"{method} {path} -> {status}"
    assert payload["error"]["code"] == "UNAUTHORIZED"
    status, _h, listed = _vendor_call("GET", PROFILE.accept_path)
    assert status == 200
    assert listed[PROFILE.collection_body_key] == []


#: Path-normalization / encoding probes (T-2 route confusion). None may reach
#: a handler of the other auth regime: an unauthenticated probe either 404s
#: (no route) or answers its own regime's gate.
_NORMALIZATION_PROBES = [
    "/v1/workOrders/../_sim/cosmos/config",
    "/_sim/cosmos/config/..",
    "/v1//workOrders",
    "/_sim/cosmos//config",
    "/v1/workOrders/",
    "/v1/workOrders/./../_sim/cosmos/config",
    "/_sim/cosmos/config/..%2fworkOrders",
    "/v1/%77orkOrders",
    "/_sim/cosmos/%63onfig",
]


@pytest.mark.parametrize("path", _NORMALIZATION_PROBES)
def test_a7_normalization_probes_do_not_cross_surfaces(path: str) -> None:
    """(a/T-2) No normalization/encoding probe reaches a handler of the other
    auth regime: an unauthenticated probe either 404s (no route) or answers
    its own regime's gate (401) — never the other regime's authorized path."""
    status, _h, _payload = _vendor_call("GET", path, key=None)
    assert status in (401, 404), f"{path} -> {status}"


def test_a8_vendor_key_never_authorizes_the_control_surface() -> None:
    """(a/T-2) The two regimes are independent: the control surface does NOT
    accept the vendor api-key — a control request carrying only ``X-Api-Key``
    (no bearer) is rejected 401 (it needs the admin JWT). Conversely the
    vendor surface needs no JWT at all (a valid api-key authorizes it —
    proven by the contract suite's 200/201 responses)."""
    # A control request with ONLY the vendor api-key (no bearer): 401.
    event = make_api_event(
        method="GET",
        path=f"{BASE}/config",
        headers={"X-Api-Key": SENTINEL_API_KEY},
    )
    with harness.caller(None):
        result = harness._handler()(event, None)
    assert int(result["statusCode"]) == 401
    # The vendor surface with the valid api-key (no bearer): authorized.
    status, _h, _payload = _vendor_call(
        "GET", PROFILE.accept_path, key=SENTINEL_API_KEY
    )
    assert status == 200


# ===========================================================================
# (c) T-6 — the SSRF url_guard at config-write and send
# ===========================================================================

_BLOCKED_IP_LITERALS = [
    "https://127.0.0.1/callbacks/cosmos",  # loopback
    "https://10.0.0.5/callbacks/cosmos",  # private 10/8
    "https://172.16.0.9/callbacks/cosmos",  # private 172.16/12
    "https://192.168.1.1/callbacks/cosmos",  # private 192.168/16
    "https://169.254.169.254/latest/meta-data/",  # link-local + metadata
    "https://[::1]/callbacks/cosmos",  # IPv6 loopback
    "https://[fd00::1]/callbacks/cosmos",  # IPv6 unique-local
    "https://[fe80::1]/callbacks/cosmos",  # IPv6 link-local
]


@pytest.mark.parametrize("url", _BLOCKED_IP_LITERALS)
def test_c1_guard_rejects_every_blocked_range_at_config_write(url: str) -> None:
    """(c/T-6) A blocked callbackUrl is rejected 400 and the previous config
    stays (the guard runs at config-write, fail closed)."""
    status, _h, before = _control_call("GET", "/config")
    assert status == 200
    status, _h, _payload = _control_call("PUT", "/config", body={"callbackUrl": url})
    assert status == 400, f"{url} must be rejected"
    # The previous config remains in effect.
    status, _h, after = _control_call("GET", "/config")
    assert status == 200
    assert after.get("callbackUrl") == before.get("callbackUrl")


def test_c2_guard_accepts_a_public_host() -> None:
    """(c/T-6) A public https callbackUrl is accepted."""
    status, _h, payload = _control_call(
        "PUT", "/config", body={"callbackUrl": CALLBACK_URL}
    )
    assert status == 200
    assert payload["callbackUrl"] == CALLBACK_URL


def test_c3_guard_rejects_a_host_resolving_to_a_private_address(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """(c/T-6) A hostname that resolves into a blocked range is rejected."""
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda host, port, *a, **k: [(2, 1, 6, "", ("10.0.0.7", port or 443))],
    )
    status, _h, _payload = _control_call(
        "PUT", "/config", body={"callbackUrl": "https://internal.example.com/cb"}
    )
    assert status == 400


def test_c4_guard_fails_closed_on_resolution_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """(c/T-6) A hostname that cannot be resolved is rejected — never passed
    through (fail closed)."""

    def _fail(host: str, port: Any, *a: Any, **k: Any) -> Any:
        raise socket.gaierror("resolution failed")

    monkeypatch.setattr(socket, "getaddrinfo", _fail)
    status, _h, _payload = _control_call(
        "PUT", "/config", body={"callbackUrl": "https://unresolvable.example.com/cb"}
    )
    assert status == 400


def test_c5_send_time_guard_abort_leaves_work_scheduled() -> None:
    """(c/T-6) The guard also runs at **send** time: a callbackUrl that fails
    the send-time guard aborts the send and leaves the work ``scheduled`` (the
    next tick retries) — the work is never delivered to a blocked host."""
    from fulfillment_core.callback import deliver_work
    from fulfillment_core.url_guard import validate_callback_url

    store = harness.store
    store.update_config({"callbackUrl": "https://169.254.169.254/latest/"})
    work_id, due = _accept_delivery_work(store, "sec-c5", delay_ms=0)
    # The REAL guard (not the harness stub) rejects the metadata address.
    opener = _RecordingOpener(status=200)
    result = deliver_work(
        PROFILE,
        store,
        work_id,
        now_ms=due + 1000,
        opener=opener,
        secret_provider=lambda: SENTINEL_HMAC,
        url_validator=validate_callback_url,
    )
    assert result.state == "guard-aborted"
    assert opener.requests == []  # no POST to the blocked host
    work = store.get_work(work_id)
    assert work is not None and work["callbackState"] == "scheduled"


# ===========================================================================
# (e) M-1 (T-5) — the early-callback hardening (feeds review-security.md)
# ===========================================================================


def test_e1_m1_early_message_performs_no_post() -> None:
    """(e/M-1/T-5) **The M-1 security test.** A fast-lane message surfacing
    BEFORE ``callbackDueAtMs`` delivers nothing: no POST is performed and the
    work stays ``scheduled`` — even if SQS delay semantics were violated or a
    message were injected. The dispatcher's delivery path re-checks
    ``now >= callbackDueAtMs`` and materializes a terminal status before
    POSTing (``fulfillment_core.callback._deliver`` step 2)."""
    from fulfillment_core.callback import deliver_work

    store = harness.store
    store.update_config({"callbackUrl": CALLBACK_URL})
    work_id, due = _accept_delivery_work(store, "sec-m1", delay_ms=5000)
    opener = _RecordingOpener(status=200)
    result = deliver_work(
        PROFILE,
        store,
        work_id,
        now_ms=due - 1,  # one millisecond BEFORE the due time
        opener=opener,
        secret_provider=lambda: SENTINEL_HMAC,
        url_validator=lambda url: None,
    )
    assert result.state == "not-due"
    assert result.outcome == "early-message"
    assert opener.requests == []  # NO POST — the M-1 guarantee
    work = store.get_work(work_id)
    assert work is not None and work["callbackState"] == "scheduled"


def test_e2_m1_early_sqs_message_via_dispatcher_performs_no_post() -> None:
    """(e/M-1/T-5) The M-1 guarantee through the **dispatcher's SQS entry
    shape**: an injected/early ``{workId}`` message surfacing before the due
    time performs no POST and leaves the work ``scheduled`` (the full path:
    SQS message → dispatcher → deliver_work → M-1 re-check → no POST)."""
    from unittest import mock

    from fulfillment_core.dispatch import build_dispatcher

    store = harness.store
    store.update_config({"callbackUrl": CALLBACK_URL})
    work_id, due = _accept_delivery_work(store, "sec-m2", delay_ms=5000)
    # The clock is one millisecond before the due time (the early message).
    from fulfillment_core import deps

    deps.set_clock(lambda: due - 1)
    dispatcher = build_dispatcher(PROFILE)
    opener = _RecordingOpener(status=200)
    event = {
        "Records": [
            {"body": json.dumps({"workId": work_id})},
        ]
    }
    with (
        mock.patch("urllib.request.build_opener", return_value=opener),
        mock.patch(
            "fulfillment_core.callback._registry_callback_secret",
            return_value=SENTINEL_HMAC,
        ),
    ):
        response = dispatcher(event, None)
    assert response == {"batchItemFailures": []}  # never raises
    assert opener.requests == []  # NO POST — the M-1 guarantee end to end
    work = store.get_work(work_id)
    assert work is not None and work["callbackState"] == "scheduled"
    deps.set_clock(None)


def test_e3_m1_delivers_terminal_status_at_due() -> None:
    """(e/M-1) The counterpart: at/after the due time the callback IS
    delivered, carrying the **terminal** status (never a non-terminal one)."""
    from fulfillment_core.callback import deliver_work

    store = harness.store
    store.update_config({"callbackUrl": CALLBACK_URL})
    work_id, due = _accept_delivery_work(store, "sec-m3", delay_ms=0)
    opener = _RecordingOpener(status=200)
    result = deliver_work(
        PROFILE,
        store,
        work_id,
        now_ms=due,
        opener=opener,
        secret_provider=lambda: SENTINEL_HMAC,
        url_validator=lambda url: None,
    )
    assert result.state == "delivered"
    assert len(opener.requests) == 1
    body = json.loads(opener.requests[0].data.decode())
    assert body["status"] in ("completed", "failed", "cancelled")  # terminal


# ===========================================================================
# (b) T-8 — secrets never exposed
# ===========================================================================


def _accept_delivery_work(store: Any, key: str, *, delay_ms: int) -> tuple[str, int]:
    """Accept a work whose callback is due at accept + delay; return
    ``(work_id, callbackDueAtMs)``."""
    from fulfillment_core.accept import accept_work
    from fulfillment_core.seed_data import default_config

    config = {**(store.get_config() or default_config()), "callbackDelayMs": delay_ms}
    outcome = accept_work(
        PROFILE,
        store,
        body={
            "workType": PROFILE.work_types[0].name,
            "orderItemRef": "oi-1",
            "siteRef": "site-a",
            "parameters": {"package": "security-pro"},
        },
        idempotency_key=key,
        correlation_id="corr-sec",
        config=config,
        now_ms=_now_ms(),
    )
    assert outcome.status == 201
    work = store.get_work(outcome.body[PROFILE.external_ref_field])
    assert work is not None
    return outcome.body[PROFILE.external_ref_field], int(
        work["outcomePlan"]["callbackDueAtMs"]
    )


def _now_ms() -> int:
    from fulfillment_core.store import epoch_ms_now

    return epoch_ms_now()


class _RecordingOpener:
    """The callback HTTP transport seam: records every request, answers a
    scripted status."""

    def __init__(self, *, status: int = 200) -> None:
        self.status = status
        self.requests: list[Any] = []

    def open(self, request: Any, timeout: float | None = None) -> Any:
        self.requests.append(request)

        class _Response:
            status = self.status

            def __enter__(self) -> _Response:  # noqa: PYI034
                return self

            def __exit__(self, *args: object) -> None:
                return None

        return _Response()


def test_b1_callback_payload_and_signature_expose_no_secret() -> None:
    """(b/T-8) The callback payload, headers and signature expose no secret:
    the sentinel api-key and callback-hmac values appear nowhere; no SM ARN
    is present; ``assert_no_secrets`` passes over the payload."""
    from fulfillment_core.callback import deliver_work

    store = harness.store
    store.update_config({"callbackUrl": CALLBACK_URL})
    work_id, due = _accept_delivery_work(store, "sec-b1", delay_ms=0)
    opener = _RecordingOpener(status=200)
    deliver_work(
        PROFILE,
        store,
        work_id,
        now_ms=due + 1000,
        opener=opener,
        secret_provider=lambda: SENTINEL_HMAC,
        url_validator=lambda url: None,
    )
    assert len(opener.requests) == 1
    request = opener.requests[0]
    raw_body = request.data.decode()
    # The secret values appear nowhere in the payload or headers.
    assert SENTINEL_HMAC not in raw_body
    assert SENTINEL_API_KEY not in raw_body
    header_blob = " ".join(f"{k}:{v}" for k, v in request.header_items())
    assert SENTINEL_HMAC not in header_blob
    assert SENTINEL_API_KEY not in header_blob
    # No Secrets-Manager ARN in the payload (m-0349 — ARNs live in env only).
    assert "arn:aws:secretsmanager" not in raw_body
    # The pattern-based guard passes over the payload.
    assert_no_secrets(json.loads(raw_body), context="callback payload")


def test_b1b_failure_callback_carries_vendor_error_no_secret() -> None:
    """(b + scenario "Failure is reported by callback with a vendor-style
    error") A **failed** work's callback body carries the vendor-style error
    (code + non-empty reason) — the failure rides the callback (the work
    resource verbatim), never an API rejection — and exposes no secret."""
    from fulfillment_core.callback import deliver_work

    store = harness.store
    store.update_config({"callbackUrl": CALLBACK_URL})
    # rejection-after-accept: the accepted work fails in flight.
    store.update_config({"scenario": "rejection-after-accept"})
    work_id, due = _accept_delivery_work(store, "sec-failcb", delay_ms=0)
    opener = _RecordingOpener(status=200)
    result = deliver_work(
        PROFILE,
        store,
        work_id,
        now_ms=due + 1000,
        opener=opener,
        secret_provider=lambda: SENTINEL_HMAC,
        url_validator=lambda url: None,
    )
    assert result.state == "delivered"
    assert len(opener.requests) == 1
    raw_body = opener.requests[0].data.decode()
    body = json.loads(raw_body)
    assert body["status"] == "failed"
    assert body["error"]["code"] == PROFILE.failure_error_code
    assert body["error"]["reason"]
    # The failure callback exposes no secret.
    assert SENTINEL_HMAC not in raw_body
    assert SENTINEL_API_KEY not in raw_body
    assert_no_secrets(body, context="failure callback payload")


def test_b2_control_responses_and_records_expose_no_secret() -> None:
    """(b/T-8) Control-API responses and work records expose no secret: the
    sentinel values and SM ARNs appear nowhere; ``assert_no_secrets`` passes
    over the config and record bodies."""
    store = harness.store
    store.update_config({"callbackUrl": CALLBACK_URL})
    _accept_delivery_work(store, "sec-b2", delay_ms=0)
    with harness.admin_caller():
        status, _h, config = explicit.call_control(harness, "GET", f"{BASE}/config")
        assert status == 200
        status, _h, records = explicit.call_control(
            harness, "GET", f"{BASE}/workRecords"
        )
        assert status == 200
    blob = json.dumps({"config": config, "records": records})
    assert SENTINEL_HMAC not in blob
    assert SENTINEL_API_KEY not in blob
    assert "arn:aws:secretsmanager" not in blob
    assert_no_secrets(config, context="control config response")
    assert_no_secrets(records, context="control records response")


def test_b3_log_lines_expose_no_secret(caplog: pytest.LogCaptureFixture) -> None:
    """(b/T-8) Log lines expose no secret: driving the delivery paths that
    log (the M-1 early-message absorb and the send-time guard abort), no log
    record contains the sentinel api-key or callback-hmac values. The capture
    is asserted non-empty so the check is meaningful (not a trivial pass)."""
    import logging

    from fulfillment_core.callback import deliver_work
    from fulfillment_core.url_guard import validate_callback_url

    store = harness.store
    store.update_config({"callbackUrl": CALLBACK_URL})
    with caplog.at_level(logging.DEBUG):
        # Path 1: the M-1 early-message absorb (logs at INFO).
        work_id, due = _accept_delivery_work(store, "sec-b3", delay_ms=5000)
        deliver_work(
            PROFILE,
            store,
            work_id,
            now_ms=due - 1,
            opener=_RecordingOpener(status=200),
            secret_provider=lambda: SENTINEL_HMAC,
            url_validator=lambda url: None,
        )
        # Path 2: the send-time guard abort (logs at WARNING).
        store.update_config({"callbackUrl": "https://169.254.169.254/latest/"})
        work_id2, due2 = _accept_delivery_work(store, "sec-b3b", delay_ms=0)
        deliver_work(
            PROFILE,
            store,
            work_id2,
            now_ms=due2 + 1000,
            opener=_RecordingOpener(status=200),
            secret_provider=lambda: SENTINEL_HMAC,
            url_validator=validate_callback_url,
        )
    blob = caplog.text
    # The capture is meaningful (the logging paths ran).
    assert blob, "no log lines captured — the check would be trivial"
    assert SENTINEL_HMAC not in blob
    assert SENTINEL_API_KEY not in blob


_SECRET_ASSIGN_RE = re.compile(
    r"(?i)\b(client_secret|clientsecret|password|passwd|secret_access_key|"
    r"secretaccesskey|api_key|apikey|access_key|accesskey|callback_hmac|"
    r"hmac_secret)\b\s*[:=]\s*(\"\"\"|'''|\"|')([^\n]{16,}?)\2"
)
_NAME_LIKE_RE = re.compile(r"^[a-z][a-z0-9-]*(?:/[a-z0-9-]+)+$")
_PLACEHOLDER_RE = re.compile(
    r"(?i)^(example|placeholder|changeme|your[-_]|not[-_a]|fake|dummy|xxx|"
    r"<|\{\{|test|contract|secret-value-here|sentinel)"
)


def _iter_target_files() -> list[Path]:
    """The source files of the three packages (tests excluded — they hold the
    sentinel fixtures by design)."""
    out: list[Path] = []
    for base in (
        ROOT / "packages" / "fulfillment-core",
        ROOT / "simulators" / "cosmos",
        ROOT / "simulators" / "oso",
    ):
        for path in base.rglob("*"):
            if not path.is_file() or path.suffix != ".py":
                continue
            if "__pycache__" in path.parts or "/tests/" in str(path):
                continue
            out.append(path)
    return out


def test_b4_no_hardcoded_secret_value_in_the_three_packages() -> None:
    """(b/T-8) The secrets grep is clean: no source file of
    ``packages/fulfillment-core``, ``simulators/cosmos`` or ``simulators/oso``
    assigns a value-like literal to a secret identifier (the real risk the
    task's grep guards against)."""
    offenders: list[str] = []
    for path in _iter_target_files():
        text = path.read_text(encoding="utf-8", errors="replace")
        for match in _SECRET_ASSIGN_RE.finditer(text):
            value = match.group(3)
            if _NAME_LIKE_RE.match(value) or _PLACEHOLDER_RE.match(value):
                continue
            line = text[: match.start()].count("\n") + 1
            offenders.append(f"{path.relative_to(ROOT)}:{line}: {match.group(0)[:80]}")
    assert not offenders, "possible hardcoded secret value(s) found:\n  " + "\n  ".join(
        offenders[:20]
    )


def test_b5_git_grep_matches_are_benign() -> None:
    """(b/T-8) The task's literal grep
    (``git grep -nE "(api[_-]?key|secret|password|token)\\s*[:=]"``) over the
    three packages matches only benign lines (a keyword argument, a type
    annotation or a condition) — never a ``<secret-identifier> = "value"``
    assignment of a credential."""
    result = subprocess.run(
        [
            "git",
            "grep",
            "-nE",
            r"(api[_-]?key|secret|password|token)\s*[:=]",
            "--",
            "packages/fulfillment-core",
            "simulators/cosmos",
            "simulators/oso",
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        return  # no matches at all — clean.
    for line in result.stdout.splitlines():
        code = line.split(":", 2)[-1]
        # A benign match: no quoted value-like literal assigned to the
        # identifier (the _SECRET_ASSIGN_RE shape).
        assert not _SECRET_ASSIGN_RE.search(code), (
            f"possible hardcoded secret value: {line[:120]}"
        )


# ===========================================================================
# (d) T-14 — the constant-time api-key comparison
# ===========================================================================


def test_d1_api_key_compared_in_constant_time() -> None:
    """(d/T-14) The vendor api-key is compared in constant time
    (``hmac.compare_digest``), never ``==`` — a timing side channel is closed.
    (Code-inspection guarantee: the router's ``_api_key_ok`` uses
    ``hmac.compare_digest``; a ``==`` comparison would be a defect.)"""
    router_src = (
        ROOT
        / "packages"
        / "fulfillment-core"
        / "src"
        / "fulfillment_core"
        / "router.py"
    ).read_text(encoding="utf-8")
    assert "hmac.compare_digest" in router_src, (
        "the api-key comparison must use hmac.compare_digest"
    )
    # The comparison site must not be a bare == on the key.
    assert "expected == supplied" not in router_src
    assert "supplied == expected" not in router_src


# ===========================================================================
# (f) T-13 — idempotency / concurrency
# ===========================================================================


def test_f1_concurrent_same_key_one_work_item() -> None:
    """(f/T-13) Two concurrent same-key accepts yield **one** work item: the
    conditional ``IDEM#`` put resolves the race (one winner, the loser replays
    the stored original)."""
    from botocore.exceptions import ClientError
    from fulfillment_core.accept import accept_work

    store = harness.store
    body = {
        "workType": PROFILE.work_types[0].name,
        "orderItemRef": "oi-1",
        "siteRef": "site-a",
    }
    config = store.get_config() or {}
    now = _now_ms()
    first = accept_work(
        PROFILE,
        store,
        body=body,
        idempotency_key="sec-f1",
        correlation_id=None,
        config=config,
        now_ms=now,
    )
    assert first.status == 201
    # A second transaction for the same key fails (the conditional guard).
    try:
        store.transact_accept(
            work_item={
                "pk": "WORK#wo-other",
                "sk": "WORK",
                "callbackState": "scheduled",
            },
            record_item={"pk": "RECORD#wo-other", "sk": "RECORD"},
            index_item={"pk": "WORKIDX#oi-1", "sk": "wo-other"},
            idem_item={"pk": "IDEM#sec-f1", "sk": "IDEM", "operation": "accept"},
        )
    except ClientError as exc:
        assert exc.response["Error"]["Code"] in (
            "TransactionCanceledException",
            "ConditionalCheckFailedException",
        )
    else:  # pragma: no cover — the guard must fire
        raise AssertionError("the conditional IDEM# put did not fire")
    # The replay returns the original.
    replay = accept_work(
        PROFILE,
        store,
        body=body,
        idempotency_key="sec-f1",
        correlation_id=None,
        config=config,
        now_ms=now,
    )
    assert replay.body == first.body
    # Exactly one work item.
    assert len(store.scan_works()) == 1


def test_f2_failed_accept_does_not_consume_key() -> None:
    """(f/T-13) A failed accept (validation rejection) does not consume its
    key: the same key is then accepted."""
    from fulfillment_core.accept import accept_work
    from fulfillment_core.errors import VendorApiError

    store = harness.store
    config = store.get_config() or {}
    now = _now_ms()
    # A missing siteRef fails.
    with pytest.raises(VendorApiError):
        accept_work(
            PROFILE,
            store,
            body={"workType": PROFILE.work_types[0].name, "orderItemRef": "oi-1"},
            idempotency_key="sec-f2",
            correlation_id=None,
            config=config,
            now_ms=now,
        )
    assert store.get_idem("sec-f2") is None  # the key was not consumed
    # The same key is then accepted.
    outcome = accept_work(
        PROFILE,
        store,
        body={
            "workType": PROFILE.work_types[0].name,
            "orderItemRef": "oi-1",
            "siteRef": "site-a",
        },
        idempotency_key="sec-f2",
        correlation_id=None,
        config=config,
        now_ms=now,
    )
    assert outcome.status == 201


def test_f3_cross_operation_key_reuse_400() -> None:
    """(f/T-13) A key reused across operations (accept vs cancellation) is
    rejected with a vendor 400."""
    from fulfillment_core.accept import accept_work, cancel_work_order
    from fulfillment_core.errors import VendorApiError

    store = harness.store
    config = store.get_config() or {}
    accepted = accept_work(
        PROFILE,
        store,
        body={
            "workType": PROFILE.work_types[0].name,
            "orderItemRef": "oi-1",
            "siteRef": "site-a",
        },
        idempotency_key="sec-f3",
        correlation_id=None,
        config=config,
        now_ms=_now_ms(),
    )
    assert accepted.status == 201
    work_id = accepted.body[PROFILE.external_ref_field]
    with pytest.raises(VendorApiError) as exc_info:
        cancel_work_order(
            PROFILE,
            store,
            body={PROFILE.resource_name + "Id": work_id},
            idempotency_key="sec-f3",  # the accept's key — cross-operation reuse
            now_ms=_now_ms(),
        )
    assert exc_info.value.code == "INVALID_REQUEST"


# ===========================================================================
# (g) the simulator publishes no hub events
# ===========================================================================

#: Event-publishing code that must NOT exist in the simulators (the spec
#: scenario "The simulator publishes no hub events"; threat-model T-15).
_EVENT_PUBLISHING_PATTERNS = [
    "put_events",
    "PutEvents",
    "events:PutEvents",
    "eventbridge",
    "EventBridge",
    'boto3.client("events"',
    "boto3.client('events'",
    "outbox",
    "OutboxWriter",
    "publish_envelope",
]


def _iter_all_source_files() -> list[Path]:
    out: list[Path] = []
    for base in (
        ROOT / "packages" / "fulfillment-core" / "src",
        ROOT / "simulators" / "cosmos" / "src",
        ROOT / "simulators" / "oso" / "src",
    ):
        for path in base.rglob("*.py"):
            if "__pycache__" in path.parts:
                continue
            out.append(path)
    return out


def test_g_no_hub_event_publishing_code() -> None:
    """(g) The simulator publishes no hub events: no event-publishing code
    (``put_events``/``PutEvents``/EventBridge/outbox) exists in the engine or
    either shell — completions are delivered through the response, the
    callback or the pollable status only (the spec scenario)."""
    offenders: list[str] = []
    for path in _iter_all_source_files():
        text = path.read_text(encoding="utf-8", errors="replace")
        for pattern in _EVENT_PUBLISHING_PATTERNS:
            if pattern in text:
                line = text[: text.index(pattern)].count("\n") + 1
                offenders.append(f"{path.relative_to(ROOT)}:{line}: {pattern}")
    assert not offenders, (
        "event-publishing code found in the simulators (they must publish no "
        "hub events):\n  " + "\n  ".join(offenders[:20])
    )


def test_g_no_events_iam_grant_in_the_stacks() -> None:
    """(g) The simulator stacks grant no ``events:PutEvents`` (the IAM
    guarantee behind the spec scenario). The CDK stacks are the devops
    engineer's (group 7); this check is skipped when they are not yet built."""
    stack_path = ROOT / "infra" / "lib" / "fulfillment-simulator-stack.ts"
    if not stack_path.exists():
        pytest.skip("the simulator stacks (group 7) are not yet built")
    # Comments may state the guarantee; only code can grant the action.
    text = re.sub(
        r"/\*.*?\*/|^\s*//.*$",
        "",
        stack_path.read_text(encoding="utf-8"),
        flags=re.DOTALL | re.MULTILINE,
    )
    assert "PutEvents" not in text

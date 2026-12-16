"""Contract test: the email-capture simulator vs
contracts/openapi/simulators/email-capture.yaml.

Task 9.1 of add-notification-service (the email-capture leg). Schemathesis
drives the real ``email_capture_simulator.router.handler`` (via the WSGI
adapter in ``email_capture_wsgi.py``) with generated requests and validates
every response against the OpenAPI contract: status-code conformance, content
type, the vendor-style ``VendorError`` bodies on the capture surface and the
TMF ``Error`` bodies on the control surface, the ``CapturedEmail`` /
``CapturedEmailReceipt`` / ``SimConfig`` / ``SimResetResult`` schemas and the
totals headers.

The harness runs a **healthy admin** configuration (see
``email_capture_wsgi.py``): the Secrets Manager seam returns a deterministic
**test** key, a verified admin caller is injected for the control API. The
paths that are therefore **unreachable in this harness** — and covered by the
unit suite (``simulators/email-capture/tests/test_email_capture_router.py``)
and the explicit shape tests below — are:

- **401** (tampered / expired tokens): the harness answers a *missing* bearer
  token with the TMF 401 ``MissingToken`` (the deployed behaviour);
- **403** (non-admin control caller): the explicit shape test below scripts
  it (``set_caller(NON_ADMIN_CALLER)``);
- the **capture API's 2xx paths**: generated traffic deliberately does NOT
  carry the harness's key (the same posture as the inventory simulator's data
  endpoints), so generated capture cases exercise the 401 path; the 2xx paths
  are pinned by the explicit shape tests below and the unit suite.

Run (from the repository root)::

    uv run --with schemathesis pytest tests/contract/test_notifications_email_capture_contract.py -q
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest

schemathesis = pytest.importorskip(
    "schemathesis",
    reason="contract tests need schemathesis: uv run --with schemathesis pytest tests/contract",
)

from email_capture_wsgi import (
    ADMIN_CALLER,
    API_KEY,
    NON_ADMIN_CALLER,
    app,
    call,
    caller_injection,
    reset_harness,
    set_caller,
)
from hypothesis import settings as _hypothesis_settings
from schemathesis.pytest import parametrize
from schemathesis.specs.openapi.checks import (
    ignored_auth,
    positive_data_acceptance,
    status_code_conformance,
    unsupported_method,
)

# Deterministic case generation (the identity contract suite's precedent).
_hypothesis_settings.register_profile(
    "galaxy-contract",
    derandomize=True,
    database=None,
    deadline=None,
)
_hypothesis_settings.load_profile("galaxy-contract")

CAPTURE = "/v1/emails"
CONFIG = "/_sim/email/config"
RESET = "/_sim/email/reset"

#: A valid capture payload (the contract's jeopardy example).
EMAIL_BODY: dict[str, Any] = {
    "to": "pm-1@example.internal",
    "from": "galaxy-notifications@example.internal",
    "subject": "Jeopardy on order po-1",
    "body": "Order po-1: a plan item is in jeopardy. Correlation corr-abc-123.",
    "correlationId": "corr-abc-123",
}


@pytest.fixture(autouse=True)
def _isolate_state() -> None:
    """Fresh deterministic seed (empty inbox, happy, no latency) before every
    test."""
    reset_harness()


@pytest.fixture(autouse=True)
def _active_caller_injection() -> Any:
    """Re-apply the email-capture caller injection for this test (the m-0200
    lesson — the last-imported harness wins process-wide)."""
    with caller_injection():
        yield


schema = schemathesis.openapi.from_wsgi("/openapi.json", app)


@parametrize(email_capture=schema)
def test_email_capture_api_conforms_to_contract(case) -> None:
    """Every generated request must answer per the contract.

    Schemathesis validates status-code conformance, content type, the
    vendor-style ``VendorError`` bodies on the capture surface (401/400/503)
    and the TMF ``Error`` bodies on the control surface, plus the resource
    schemas (``CapturedEmailReceipt``, ``CapturedEmail``, ``SimConfig``,
    ``SimResetResult``) and the totals headers.

    ``unsupported_method`` is excluded (the platform's method gating lives at
    the router — a vendor-style 404 for undeclared methods). ``ignored_auth``
    is excluded (the harness injects the caller; a *missing* bearer token is
    still answered with the TMF 401). ``positive_data_acceptance`` is excluded
    for the capture data endpoints: generated traffic does not carry the
    harness's key, so their 2xx paths are unreachable here by design (the
    inventory simulator precedent) — the explicit tests below pin them.

    ``status_code_conformance`` is excluded for **``POST /_sim/email/reset``**:
    a reset submitted without its required ``Idempotency-Key`` answers a
    TMF-shaped **400** ``MissingIdempotencyKey`` (the platform convention —
    AGENTS.md §8.2; the contract marks the header required on the op) that
    the contract does not declare (documented: 200/401/403/500; repro:
    ``POST /_sim/email/reset`` with no key → 400). Recorded as a minor defect
    (owner technical-designer: declare ``BadRequest`` on ``resetSimulator``,
    as ``setSimConfig`` already does). The delivered 400 shape is pinned by
    the explicit shape test below.
    """
    path = case.operation.path
    excluded = [unsupported_method, ignored_auth, positive_data_acceptance]
    if path == RESET and case.method == "POST":
        excluded.append(status_code_conformance)
    case.call_and_validate(excluded_checks=excluded)


# ===========================================================================
# Explicit shape tests
# ===========================================================================


def _assert_vendor_error(result: object, status: int) -> None:
    assert result.status == status, (  # type: ignore[attr-defined]
        f"expected {status}, got {result.status}: {result.body}"  # type: ignore[attr-defined]
    )
    assert isinstance(result.body, dict)
    assert result.body.get("code"), "vendor Error.code must be non-empty"  # type: ignore[attr-defined]
    assert result.body.get("reason"), "vendor Error.reason must be non-empty"  # type: ignore[attr-defined]


# --- TM-1/V-7: the capture API's key gate on ALL THREE capture ops -----------


@pytest.mark.parametrize(
    "method,path",
    [
        ("POST", CAPTURE),
        ("GET", CAPTURE),
        ("GET", f"{CAPTURE}/{uuid.uuid4()}"),
    ],
)
def test_missing_api_key_is_vendor_401_on_every_capture_op(
    method: str, path: str
) -> None:
    """TM-1: a missing ``X-Api-Key`` is a vendor-style 401 on **all three**
    capture ops (the endpoint is public — no VPC per §7 — so the key IS the
    auth); no state change."""
    result = call(method, path, json_body=EMAIL_BODY if method == "POST" else None)
    _assert_vendor_error(result, 401)


@pytest.mark.parametrize(
    "method,path",
    [
        ("POST", CAPTURE),
        ("GET", CAPTURE),
        ("GET", f"{CAPTURE}/{uuid.uuid4()}"),
    ],
)
def test_wrong_api_key_is_vendor_401_on_every_capture_op(
    method: str, path: str
) -> None:
    """A wrong ``X-Api-Key`` is the same vendor-style 401 (constant-time
    comparison — V-7; the wrong key never reaches the store)."""
    result = call(
        method,
        path,
        headers={"X-Api-Key": "definitely-not-the-key"},
        json_body=EMAIL_BODY if method == "POST" else None,
    )
    _assert_vendor_error(result, 401)


def test_valid_key_captures_lists_and_retrieves() -> None:
    """The 2xx paths with the valid key: POST records exactly one message
    (the receipt), GET lists it (newest first, totals headers), GET by id
    returns it verbatim (the tests'/demo's assertion surface)."""
    captured = call(
        "POST", CAPTURE, headers={"X-Api-Key": API_KEY}, json_body=EMAIL_BODY
    )
    assert captured.status == 201
    assert captured.body["id"] and captured.body["receivedAt"]  # type: ignore[index]

    listed = call("GET", CAPTURE, headers={"X-Api-Key": API_KEY})
    assert listed.status == 200
    assert listed.headers["x-total-count"] == "1"  # type: ignore[index]
    assert listed.headers["x-result-count"] == "1"  # type: ignore[index]
    assert listed.body[0]["to"] == EMAIL_BODY["to"]  # type: ignore[index]

    one = call(
        "GET",
        f"{CAPTURE}/{captured.body['id']}",  # type: ignore[index]
        headers={"X-Api-Key": API_KEY},
    )
    assert one.status == 200
    assert one.body["subject"] == EMAIL_BODY["subject"]  # type: ignore[index]
    assert one.body["correlationId"] == EMAIL_BODY["correlationId"]  # type: ignore[index]


def test_capture_payload_is_closed() -> None:
    """An unknown attribute in the capture payload is a vendor-style 400
    (the closed payload — the TEST-AIR-2 lesson)."""
    body = dict(EMAIL_BODY)
    body["recipientRoster"] = ["pm-1"]
    result = call("POST", CAPTURE, headers={"X-Api-Key": API_KEY}, json_body=body)
    _assert_vendor_error(result, 400)


def test_reject_all_scenario_rejects_and_records_nothing() -> None:
    """The scripted ``reject-all`` scenario: every capture is a vendor-style
    503 with a non-empty reason and records nothing (the bounded-retries demo
    leg); switching back to ``happy`` mid-run restores acceptance."""
    set_config = call(
        "POST",
        CONFIG,
        headers={"Idempotency-Key": str(uuid.uuid4())},
        json_body={"scenario": "reject-all"},
    )
    assert set_config.status == 200

    rejected = call("POST", CAPTURE, headers={"X-Api-Key": API_KEY}, json_body=EMAIL_BODY)
    _assert_vendor_error(rejected, 503)

    listed = call("GET", CAPTURE, headers={"X-Api-Key": API_KEY})
    assert listed.headers["x-total-count"] == "0"  # type: ignore[index]

    # Mid-run switch back (no redeployment).
    happy = call(
        "POST",
        CONFIG,
        headers={"Idempotency-Key": str(uuid.uuid4())},
        json_body={"scenario": "happy"},
    )
    assert happy.status == 200
    accepted = call("POST", CAPTURE, headers={"X-Api-Key": API_KEY}, json_body=EMAIL_BODY)
    assert accepted.status == 201


# --- The control API's auth (admin-protected, TMF-shaped) --------------------


def test_control_api_requires_a_token() -> None:
    """The control API answers a missing bearer token with the TMF-shaped
    401 (the deployed behaviour)."""
    for method, path in (("GET", CONFIG), ("POST", CONFIG), ("POST", RESET)):
        result = call(
            method,
            path,
            headers={"Authorization": None, "Idempotency-Key": str(uuid.uuid4())},
            json_body={"scenario": "happy"} if method == "POST" and path == CONFIG else None,
        )
        assert result.status == 401, f"{method} {path}: {result.body}"
        assert result.body.get("code") and result.body.get("reason")  # type: ignore[union-attr]


def test_control_api_non_admin_is_403() -> None:
    """An authenticated caller without the ``admin`` role is a TMF-shaped
    403 on the control ops (no config change, no reset)."""
    set_caller(NON_ADMIN_CALLER)
    denied = call("GET", CONFIG)
    assert denied.status == 403
    assert denied.body.get("reason")  # type: ignore[union-attr]
    set_config = call(
        "POST",
        CONFIG,
        headers={"Idempotency-Key": str(uuid.uuid4())},
        json_body={"scenario": "reject-all"},
    )
    assert set_config.status == 403
    # The config is unchanged (read back as the admin).
    set_caller(ADMIN_CALLER)
    config = call("GET", CONFIG)
    assert config.body["scenario"] == "happy"  # type: ignore[index]


def test_control_config_requires_idempotency_key() -> None:
    """The control commands require the ``Idempotency-Key`` (TMF-shaped 400
    ``MissingIdempotencyKey``)."""
    result = call("POST", CONFIG, json_body={"scenario": "happy"})
    assert result.status == 400
    assert result.body["reason"] == "MissingIdempotencyKey"  # type: ignore[index]
    reset = call("POST", RESET)
    assert reset.status == 400
    assert reset.body["reason"] == "MissingIdempotencyKey"  # type: ignore[index]


def test_invalid_config_is_400_and_previous_remains() -> None:
    """Invalid configuration is a TMF-shaped 400 and the **previous
    configuration remains in effect** (the update never reaches the store)."""
    result = call(
        "POST",
        CONFIG,
        headers={"Idempotency-Key": str(uuid.uuid4())},
        json_body={"scenario": "explode-everything"},
    )
    assert result.status == 400
    config = call("GET", CONFIG)
    assert config.body["scenario"] == "happy"  # type: ignore[index]


def test_reset_clears_the_inbox_and_restores_defaults() -> None:
    """The reset op clears the inbox and restores the default config
    (the deterministic seed for tests)."""
    call("POST", CAPTURE, headers={"X-Api-Key": API_KEY}, json_body=EMAIL_BODY)
    reset = call(
        "POST", RESET, headers={"Idempotency-Key": str(uuid.uuid4())}
    )
    assert reset.status == 200
    assert reset.body == {"status": "reset", "defaultScenario": "happy"}  # type: ignore[index]
    listed = call("GET", CAPTURE, headers={"X-Api-Key": API_KEY})
    assert listed.headers["x-total-count"] == "0"  # type: ignore[index]
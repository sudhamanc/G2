"""Explicit contract shape tests shared by the Cosmos and OSO suites.

The deterministic cases the Schemathesis generated suite cannot guarantee
(it depends on hypothesis's generated cases and on run order). Each function
maps to a contract declaration or a threat-model item (see
``factory/test-report.md``); every function takes the per-simulator
``Harness`` (``tests/contract/fulfillment_simulator_wsgi.py``) and drives the
**real** shell router through it.

Run (from the repository root; schemathesis is provided ephemerally)::

    uv run --with schemathesis pytest tests/contract/test_cosmos_simulator_contract.py tests/contract/test_oso_simulator_contract.py -q
"""

from __future__ import annotations

import json
from typing import Any

from fulfillment_simulator_wsgi import SENTINEL_API_KEY, Harness

#: The vendor operations (X-Api-Key surface) and the control operations
#: (admin JWT surface) — the 13 operations per contract.
VENDOR_OPERATIONS = 4
CONTROL_OPERATIONS = 9


def _vendor_headers(key: str | None = SENTINEL_API_KEY) -> dict[str, str]:
    headers = {"Content-Type": "application/json"}
    if key is not None:
        headers["X-Api-Key"] = key
    return headers


def call_vendor(
    harness: Harness,
    method: str,
    path: str,
    *,
    body: Any = None,
    query: str = "",
    key: str | None = SENTINEL_API_KEY,
    idempotency_key: str | None = None,
    correlation_id: str | None = None,
) -> tuple[int, dict[str, str], Any]:
    """Drive a vendor-surface call through the real router."""
    from galaxy_common.testing import make_api_event

    headers = _vendor_headers(key)
    if idempotency_key is not None:
        headers["Idempotency-Key"] = idempotency_key
    if correlation_id is not None:
        headers["X-Correlation-Id"] = correlation_id
    event = make_api_event(
        method=method, path=path, headers=headers, body=body, query_string=query
    )
    result = harness._handler()(event, None)
    payload = json.loads(result["body"]) if result.get("body") else None
    lowered = {str(k).lower(): str(v) for k, v in (result.get("headers") or {}).items()}
    return int(result["statusCode"]), lowered, payload


def call_control(
    harness: Harness,
    method: str,
    path: str,
    *,
    body: Any = None,
    query: str = "",
) -> tuple[int, dict[str, str], Any]:
    """Drive a control-surface call through the real router (admin caller
    injected by the calling test's fixture)."""
    from galaxy_common.testing import make_api_event

    headers = {
        "Content-Type": "application/json",
        # The harness's fake auth requires a bearer header (the token's
        # content is not verified — the staged caller is returned); a
        # *missing* bearer is the deployed TMF 401 MissingToken.
        "Authorization": "Bearer contract-token",
    }
    event = make_api_event(
        method=method, path=path, headers=headers, body=body, query_string=query
    )
    result = harness._handler()(event, None)
    payload = json.loads(result["body"]) if result.get("body") else None
    lowered = {str(k).lower(): str(v) for k, v in (result.get("headers") or {}).items()}
    return int(result["statusCode"]), lowered, payload


def accept_work(harness: Harness, key: str, **overrides: Any) -> dict[str, Any]:
    """Accept one work through the vendor surface (asserts 201)."""
    profile = harness.profile
    body: dict[str, Any] = {
        "workType": profile.work_types[0].name,
        "orderItemRef": "oi-1",
        "siteRef": "site-a",
        "parameters": {"package": "security-pro"},
    }
    body.update(overrides)
    status, _headers, payload = call_vendor(
        harness,
        "POST",
        profile.accept_path,
        body=body,
        idempotency_key=key,
    )
    assert status == 201, payload
    assert payload is not None
    return payload


# ===========================================================================
# The explicit shape tests
# ===========================================================================


def test_all_13_operations_reachable(harness: Harness) -> None:
    """Scenario: Deployed work API matches the published description — each
    of the 13 operations (4 vendor + 9 control) answers its declared status
    for a valid request (design §18 hook 11)."""
    profile = harness.profile
    base = profile.control_base
    ref = profile.external_ref_field

    # Vendor: accept, list, status, cancel.
    work = accept_work(harness, "op-accept")
    assert work[ref].startswith(profile.id_prefix)
    status, _h, listed = call_vendor(harness, "GET", profile.accept_path)
    assert status == 200 and profile.collection_body_key in listed
    status, _h, one = call_vendor(harness, "GET", f"{profile.accept_path}/{work[ref]}")
    assert status == 200 and one[ref] == work[ref]
    status, _h, cancelled = call_vendor(
        harness,
        "POST",
        profile.cancel_path,
        body={profile.resource_name + "Id": work[ref]},
        idempotency_key="op-cancel",
    )
    assert status == 200 and cancelled["status"] == "cancelled"

    # Control: config get/put, scenarios, workTypes list/get, seed, reset,
    # workRecords list/get.
    with harness.admin_caller():
        status, _h, config = call_control(harness, "GET", f"{base}/config")
        assert status == 200 and config["scenario"]
        status, _h, config = call_control(
            harness, "PUT", f"{base}/config", body={"latencyMs": 0}
        )
        assert status == 200
        status, _h, scenarios = call_control(harness, "GET", f"{base}/scenarios")
        assert status == 200 and len(scenarios["scenarios"]) == 6
        status, _h, types = call_control(harness, "GET", f"{base}/workTypes")
        assert status == 200 and len(types["workTypes"]) == len(profile.work_types)
        first_type = profile.work_types[0].name
        status, _h, one_type = call_control(
            harness, "GET", f"{base}/workTypes/{first_type}"
        )
        assert status == 200 and one_type["name"] == first_type
        status, _h, seeded = call_control(harness, "POST", f"{base}/seed")
        assert status == 200 and seeded["workTypes"] == len(profile.work_types)
        status, _h, records = call_control(harness, "GET", f"{base}/workRecords")
        assert status == 200 and records["workRecords"]
        record_id = records["workRecords"][0]["id"]
        status, _h, record = call_control(
            harness, "GET", f"{base}/workRecords/{record_id}"
        )
        assert status == 200 and record["id"] == record_id
        status, _h, reset = call_control(harness, "POST", f"{base}/reset")
        assert status == 200 and reset["reset"] is True


def test_fields_selection_keeps_identity_fields(harness: Harness) -> None:
    """TEST-FS-2 — **fixed** (the former pin flipped): a ``fields=`` selection
    on the workRecords collection keeps every **required** ``WorkRecord``
    field (the TEST-CPQ-1 convention, fixed and enforced on the CPQ
    simulator). The fix landed in ``fulfillment_core/history.py`` —
    ``project_fields`` keeps the record's required fields as identity keys,
    so a projection can never produce a schema-violating body.
    """
    profile = harness.profile
    work = accept_work(harness, "fields-1")
    with harness.admin_caller():
        status, _h, records = call_control(
            harness, "GET", f"{profile.control_base}/workRecords", query="fields=status"
        )
    assert status == 200
    assert records["workRecords"], "the accepted work must be recorded"
    item = records["workRecords"][0]
    # The identity field is preserved (the delivered guarantee).
    assert item["id"] == work[profile.external_ref_field]
    assert "status" in item
    # The contract-correct assertion (WorkRecord.required):
    required = {
        "id",
        "kind",
        "workRef",
        "orderItemRef",
        "siteRef",
        "scenario",
        "status",
        "idempotencyKey",
        "createdAt",
        "updatedAt",
    }
    assert required <= set(item.keys()), (
        "fields= selection must keep the required identity fields; "
        f"got {sorted(item.keys())}"
    )


def test_collection_totals_headers(harness: Harness) -> None:
    """Scenario: Collection retrieval reports totals — ``offset``/``limit``
    paging with ``X-Total-Count`` / ``X-Result-Count`` consistent with the
    query, on both the vendor listing and the workRecords collection."""
    profile = harness.profile
    for i in range(3):
        accept_work(harness, f"totals-{i}", siteRef=f"site-{i}")
    # Vendor listing.
    status, headers, page = call_vendor(
        harness, "GET", profile.accept_path, query="offset=0&limit=2"
    )
    assert status == 200
    assert headers["x-total-count"] == "3"
    assert headers["x-result-count"] == "2"
    assert len(page[profile.collection_body_key]) == 2
    # Work records collection.
    with harness.admin_caller():
        status, headers, _records = call_control(
            harness,
            "GET",
            f"{profile.control_base}/workRecords",
            query="offset=0&limit=2",
        )
    assert status == 200
    assert headers["x-total-count"] == "3"
    assert headers["x-result-count"] == "2"


def test_closed_bodies_reject_unknown_keys(harness: Harness) -> None:
    """Closed bodies (``additionalProperties: false`` — threat-model T-14):
    an unknown key on the vendor work body and on the config body is a 400
    and changes nothing."""
    profile = harness.profile
    status, _h, payload = call_vendor(
        harness,
        "POST",
        profile.accept_path,
        body={
            "workType": profile.work_types[0].name,
            "orderItemRef": "oi-1",
            "siteRef": "site-a",
            "unknownKey": True,
        },
        idempotency_key="closed-1",
    )
    assert status == 400, payload
    assert payload["error"]["code"] == "INVALID_REQUEST"
    with harness.admin_caller():
        status, _h, payload = call_control(
            harness,
            "PUT",
            f"{profile.control_base}/config",
            body={"latencyMs": 0, "workCounter": 5},
        )
    assert status == 400, payload  # the read-only counter is not settable


def test_idempotency_key_required(harness: Harness) -> None:
    """The accept and cancellation operations require ``Idempotency-Key``
    (contract task 1.1): a missing key is a vendor 400 and creates no work."""
    profile = harness.profile
    status, _h, payload = call_vendor(
        harness,
        "POST",
        profile.accept_path,
        body={
            "workType": profile.work_types[0].name,
            "orderItemRef": "oi-1",
            "siteRef": "site-a",
        },
        idempotency_key=None,
    )
    assert status == 400, payload
    assert payload["error"]["code"] == "INVALID_REQUEST"
    status, _h, listed = call_vendor(harness, "GET", profile.accept_path)
    assert status == 200
    assert listed[profile.collection_body_key] == []


def test_cross_operation_key_reuse_400(harness: Harness) -> None:
    """Threat-model T-13: a key reused across operations (accept vs
    cancellation) is rejected with a vendor 400."""
    profile = harness.profile
    work = accept_work(harness, "cross-op-key")
    status, _h, payload = call_vendor(
        harness,
        "POST",
        profile.cancel_path,
        body={profile.resource_name + "Id": work[profile.external_ref_field]},
        idempotency_key="cross-op-key",
    )
    assert status == 400, payload
    assert payload["error"]["code"] == "INVALID_REQUEST"


def test_duplicate_key_returns_original(harness: Harness) -> None:
    """Scenario: Duplicate work request returns the original — a re-sent
    request with the same key returns the original work item and creates no
    second work."""
    profile = harness.profile
    first = accept_work(harness, "dup-key")
    second = accept_work(harness, "dup-key")
    assert first == second
    status, _h, listed = call_vendor(harness, "GET", profile.accept_path)
    assert status == 200
    assert len(listed[profile.collection_body_key]) == 1


def test_vendor_error_shapes(harness: Harness) -> None:
    """The vendor error catalogue (task 1.1): ``INVALID_REQUEST`` 400 naming
    the field, ``UNAUTHORIZED`` 401, ``NOT_FOUND`` 404 — vendor-shaped
    ``{error: {code, reason}}`` bodies."""
    profile = harness.profile
    # Missing siteRef → 400 naming the field.
    status, _h, payload = call_vendor(
        harness,
        "POST",
        profile.accept_path,
        body={
            "workType": profile.work_types[0].name,
            "orderItemRef": "oi-1",
        },
        idempotency_key="err-1",
    )
    assert status == 400
    assert payload["error"]["code"] == "INVALID_REQUEST"
    assert "siteRef" in payload["error"]["reason"]
    # Unknown workType → 400 naming the field.
    status, _h, payload = call_vendor(
        harness,
        "POST",
        profile.accept_path,
        body={
            "workType": "nope",
            "orderItemRef": "oi-1",
            "siteRef": "site-a",
        },
        idempotency_key="err-2",
    )
    assert status == 400
    assert payload["error"]["code"] == "INVALID_REQUEST"
    assert "workType" in payload["error"]["reason"]
    # Missing/wrong api-key → 401 UNAUTHORIZED, no state.
    for key in (None, "wrong-key"):
        status, _h, payload = call_vendor(
            harness,
            "GET",
            profile.accept_path,
            key=key,
        )
        assert status == 401
        assert payload["error"]["code"] == "UNAUTHORIZED"
    # Unknown work reference → 404 NOT_FOUND.
    status, _h, payload = call_vendor(
        harness, "GET", f"{profile.accept_path}/{profile.id_prefix}nope"
    )
    assert status == 404
    assert payload["error"]["code"] == "NOT_FOUND"
    assert payload["error"]["reason"]


def test_correlation_id_echo_and_substitution(harness: Harness) -> None:
    """The ``X-Correlation-Id`` echo: a valid value is echoed on the
    response header **and** recorded on the work; an invalid value is
    **substituted** (a fresh id) and never echoed (TM-02 — log-injection
    safe).

    TEST-FS-3 — **fixed** (the former pin flipped): on the **invalid-value**
    path the router used to resolve the correlation id **twice** (once in
    ``_accept`` via ``resolve_correlation_id``, once in ``tmf_handler``), so
    each call generated a *different* fresh id — the work recorded one id
    while the response header carried another. The fix landed in
    ``fulfillment_core/router.py`` — ``_accept`` reads the correlation id
    from the request context (``get_correlation()`` — ``tmf_handler`` sets it
    before the core) instead of re-resolving, so the recorded id and the
    echoed id are the **same** id on every path.
    """
    profile = harness.profile
    valid = "corr-3"
    status, headers, payload = call_vendor(
        harness,
        "POST",
        profile.accept_path,
        body={
            "workType": profile.work_types[0].name,
            "orderItemRef": "oi-1",
            "siteRef": "site-a",
        },
        idempotency_key="corr-1",
        correlation_id=valid,
    )
    assert status == 201
    # The valid path: the echoed header and the recorded id are the same.
    assert headers.get("x-correlation-id") == valid
    assert payload["correlationId"] == valid
    # An invalid value (control characters) is substituted, never echoed.
    hostile = "corr\ninjected: true"
    status, headers, payload = call_vendor(
        harness,
        "POST",
        profile.accept_path,
        body={
            "workType": profile.work_types[0].name,
            "orderItemRef": "oi-1",
            "siteRef": "site-b",
        },
        idempotency_key="corr-2",
        correlation_id=hostile,
    )
    assert status == 201
    echoed = headers.get("x-correlation-id", "")
    # The security property: the hostile value is never echoed.
    assert echoed and "\n" not in echoed and echoed != hostile
    assert payload["correlationId"] != hostile
    # TEST-FS-3 fixed: the recorded id and the echoed id are the same id.
    assert payload["correlationId"] == echoed, (
        "the recorded correlationId must be the same id echoed on the "
        "response header (TEST-FS-3)"
    )


def test_status_materialization_follows_progression(harness: Harness) -> None:
    """Scenario: Status progresses only through plausible transitions —
    the status endpoint reports ``pending`` at accept and the progression's
    terminal state at/after ``terminalAtMs`` (one pure function, four
    callers — design §6)."""

    profile = harness.profile
    work = accept_work(harness, "materialize-1")
    ref = profile.external_ref_field
    status, _h, one = call_vendor(harness, "GET", f"{profile.accept_path}/{work[ref]}")
    assert status == 200
    assert one["status"] == "pending"
    # Drive the router's clock past the terminal transition.
    terminal_at = (
        int(work["outcomePlan"]["terminalAtMs"]) if "outcomePlan" in work else None
    )
    if terminal_at is None:
        # The work resource does not carry the plan; read it from the store.
        stored = harness.store.get_work(work[ref])
        assert stored is not None
        terminal_at = int(stored["outcomePlan"]["terminalAtMs"])
    import fulfillment_core.router as router_module

    original = router_module.epoch_ms_now
    router_module.epoch_ms_now = lambda: terminal_at + 1000  # type: ignore[attr-defined]
    try:
        status, _h, one = call_vendor(
            harness, "GET", f"{profile.accept_path}/{work[ref]}"
        )
    finally:
        router_module.epoch_ms_now = original  # type: ignore[attr-defined]
    assert status == 200
    assert one["status"] == "completed"


def test_scenario_catalog_lists_six(harness: Harness) -> None:
    """The six scripted scenarios (spec: The fulfillment simulators support
    scripted scenarios) are the seeded catalog."""
    with harness.admin_caller():
        status, _h, scenarios = call_control(
            harness, "GET", f"{harness.profile.control_base}/scenarios"
        )
    assert status == 200
    names = {s["name"] for s in scenarios["scenarios"]}
    assert names == {
        "happy-path",
        "partial-failure",
        "timeout",
        "late-callback",
        "rejection-after-accept",
        "fail-first-succeeds-on-retry",
    }


def test_invalid_config_tmf_400_previous_kept(harness: Harness) -> None:
    """Scenario: Invalid configuration is rejected — ``failureRate`` 150 or
    a negative latency is a TMF-shaped 400 and the previous configuration
    remains in effect."""
    profile = harness.profile
    with harness.admin_caller():
        for bad in ({"failureRate": 150}, {"latencyMs": -1}):
            status, _h, payload = call_control(
                harness, "PUT", f"{profile.control_base}/config", body=bad
            )
            assert status == 400, (bad, payload)
            assert payload["reason"] or payload.get("message"), payload
        status, _h, config = call_control(
            harness, "GET", f"{profile.control_base}/config"
        )
    assert status == 200
    assert config["scenario"] == "happy-path"
    assert config["failureRate"] == 0
    assert config["latencyMs"] == 0


def test_reset_clears_history(harness: Harness) -> None:
    """Scenario: Reset clears the history — a subsequent collection read
    returns an empty result with ``X-Total-Count`` 0."""
    profile = harness.profile
    accept_work(harness, "reset-1")
    with harness.admin_caller():
        status, _h, reset = call_control(
            harness, "POST", f"{profile.control_base}/reset"
        )
        assert status == 200 and reset["reset"] is True
        status, headers, records = call_control(
            harness, "GET", f"{profile.control_base}/workRecords"
        )
    assert status == 200
    assert headers["x-total-count"] == "0"
    assert records["workRecords"] == []


def test_whitespace_fields_projection_defect_pinned(harness: Harness) -> None:
    """TEST-FS-4 — **fixed** (the former pin flipped): an all-whitespace
    ``fields=`` value (e.g. ``fields=%0D``) is treated as **absent** — the
    full item returns, never an empty projection. The fix landed in
    ``fulfillment_core/history.py::project_fields``; the
    ``response_schema_conformance`` exclusion for the ``fields=`` reads is
    dropped with the pin.
    """
    profile = harness.profile
    with harness.admin_caller():
        status, _h, config = call_control(
            harness, "GET", f"{profile.control_base}/config", query="fields=%0D"
        )
    assert status == 200
    # The full config returns (treated as absent) — every required
    # SimulatorConfig field is present.
    required = {
        "scenario",
        "seed",
        "latencyMs",
        "failureRate",
        "callbackDelayMs",
        "timeoutHoldMs",
    }
    assert required <= set(config.keys()), (
        "an all-whitespace fields= must be treated as absent (the full "
        f"item returns) — got {sorted(config.keys())}"
    )


def test_fast_lane_enqueue_recorded(harness: Harness) -> None:
    """The fast-lane enqueue (design §5): an accept with a due time within
    900 s enqueues a ``{workId}`` message on the callback lane (the fake SQS
    records it — the message carries the id only)."""
    profile = harness.profile
    work = accept_work(harness, "fastlane-1")
    assert harness.sqs.sent, "the accept must enqueue the fast-lane message"
    message = harness.sqs.sent[0]
    payload = json.loads(message["MessageBody"])
    assert payload["workId"] == work[profile.external_ref_field]
    delay = int(message["DelaySeconds"])
    assert 0 < delay <= 900

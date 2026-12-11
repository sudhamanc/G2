"""Unit tests for the simulator's two API surfaces (tasks 7.1–7.2): the
vendor data API (API-key auth, vendor-style errors), the admin-protected
control API (config/scenarios/seed/reset/chargeRecords), the callback signing
and the url_guard at config-write and send."""

from __future__ import annotations

import json
from typing import Any

from conftest import ADMIN, API_KEY, NON_ADMIN
from galaxy_common.testing import make_api_event

from nrm_simulator import router

_DATA = "/v1"
_CONTROL = "/_sim/nrm"


def _body(result: dict[str, Any]) -> Any:
    return json.loads(result["body"]) if result["body"] else None


def _data_event(
    method: str, path: str, *, key: str | None = API_KEY, **kwargs: Any
) -> dict[str, Any]:
    headers = {}
    if key is not None:
        headers["X-Api-Key"] = key
    headers.update(kwargs.pop("headers", {}))
    return make_api_event(method=method, path=path, headers=headers, **kwargs)


# ==========================================================================
# Vendor data API — billing accounts
# ==========================================================================


def test_list_billing_accounts(store: Any) -> None:
    result = router.handler(_data_event("GET", f"{_DATA}/billingAccounts"), None)
    assert result["statusCode"] == 200
    body = _body(result)
    ids = {account["id"] for account in body["billingAccounts"]}
    assert ids == {"ba-77", "ba-88"}  # the seeded demo accounts
    assert result["headers"]["x-total-count"] == "2"


def test_get_billing_account(store: Any) -> None:
    result = router.handler(_data_event("GET", f"{_DATA}/billingAccounts/ba-77"), None)
    assert result["statusCode"] == 200
    assert _body(result)["id"] == "ba-77"


def test_get_unknown_billing_account_is_404(store: Any) -> None:
    result = router.handler(_data_event("GET", f"{_DATA}/billingAccounts/ba-99"), None)
    assert result["statusCode"] == 404
    assert _body(result)["error"]["code"] == "NOT_FOUND"


def test_wrong_api_key_is_vendor_401(store: Any) -> None:
    result = router.handler(
        _data_event("GET", f"{_DATA}/billingAccounts", key="wrong"), None
    )
    assert result["statusCode"] == 401
    assert _body(result)["error"]["code"] == "UNAUTHORIZED"


def test_missing_api_key_is_vendor_401(store: Any) -> None:
    result = router.handler(
        _data_event("GET", f"{_DATA}/billingAccounts", key=None), None
    )
    assert result["statusCode"] == 401


# ==========================================================================
# Vendor data API — charges
# ==========================================================================


_CHARGE_START = {
    "billingAccountId": "ba-77",
    "orderItemRef": "oi-9",
    "chargeStartDate": "2026-12-01",
}


def test_start_and_get_charge(store: Any) -> None:
    created = router.handler(
        _data_event(
            "POST",
            f"{_DATA}/charges",
            headers={"Idempotency-Key": "key-1"},
            body=_CHARGE_START,
        ),
        None,
    )
    assert created["statusCode"] == 201
    charge_id = _body(created)["chargeId"]
    fetched = router.handler(_data_event("GET", f"{_DATA}/charges/{charge_id}"), None)
    assert fetched["statusCode"] == 200
    assert _body(fetched)["chargeId"] == charge_id
    assert _body(fetched)["status"] == "active"  # the poll status read


def test_start_charge_requires_idempotency_key(store: Any) -> None:
    result = router.handler(
        _data_event("POST", f"{_DATA}/charges", body=_CHARGE_START), None
    )
    assert result["statusCode"] == 400
    assert _body(result)["error"]["code"] == "INVALID_REQUEST"


def test_list_charges_with_filters(store: Any) -> None:
    router.handler(
        _data_event(
            "POST",
            f"{_DATA}/charges",
            headers={"Idempotency-Key": "key-1"},
            body=_CHARGE_START,
        ),
        None,
    )
    result = router.handler(
        _data_event("GET", f"{_DATA}/charges", query_string="orderItemRef=oi-9"), None
    )
    assert result["statusCode"] == 200
    body = _body(result)
    assert len(body["charges"]) == 1
    assert result["headers"]["x-total-count"] == "1"


def test_stop_charge(store: Any) -> None:
    created = router.handler(
        _data_event(
            "POST",
            f"{_DATA}/charges",
            headers={"Idempotency-Key": "key-1"},
            body=_CHARGE_START,
        ),
        None,
    )
    charge_id = _body(created)["chargeId"]
    stopped = router.handler(
        _data_event(
            "POST",
            f"{_DATA}/charge-stops",
            headers={"Idempotency-Key": "key-stop"},
            body={"chargeId": charge_id},
        ),
        None,
    )
    assert stopped["statusCode"] == 200
    assert _body(stopped)["status"] == "stopped"


def test_start_and_stop_records_coexist(store: Any, as_caller: Any) -> None:
    """CR-SIM-01: the stop record carries a DISTINCT id — after a start+stop
    the history holds BOTH records (the start's idempotency key, timestamps
    and kind are not overwritten by the stop)."""
    created = router.handler(
        _data_event(
            "POST",
            f"{_DATA}/charges",
            headers={"Idempotency-Key": "key-1"},
            body=_CHARGE_START,
        ),
        None,
    )
    charge_id = _body(created)["chargeId"]
    stopped = router.handler(
        _data_event(
            "POST",
            f"{_DATA}/charge-stops",
            headers={"Idempotency-Key": "key-stop"},
            body={"chargeId": charge_id},
        ),
        None,
    )
    assert stopped["statusCode"] == 200
    as_caller(ADMIN)
    records = router.handler(
        make_api_event(
            method="GET",
            path=f"{_CONTROL}/chargeRecords",
            query_string="orderItemRef=oi-9",
        ),
        None,
    )
    assert records["statusCode"] == 200
    by_kind = {rec["kind"]: rec for rec in _body(records)["chargeRecords"]}
    assert set(by_kind) == {"charge-start", "charge-stop"}
    # The start record keeps the charge id and its own key.
    assert by_kind["charge-start"]["id"] == charge_id
    assert by_kind["charge-start"]["idempotencyKey"] == "key-1"
    # The stop record has a distinct id and its own key.
    assert by_kind["charge-stop"]["id"] == f"{charge_id}#stop"
    assert by_kind["charge-stop"]["idempotencyKey"] == "key-stop"
    # GET by the charge id returns the START record (not the overwritten stop).
    fetched = router.handler(
        make_api_event(method="GET", path=f"{_CONTROL}/chargeRecords/{charge_id}"),
        None,
    )
    assert _body(fetched)["kind"] == "charge-start"


# ==========================================================================
# Control API — admin protection
# ==========================================================================


def test_control_api_without_token_is_401(store: Any) -> None:
    # No caller injected — the real tmf_handler auth runs: a request without
    # a token is rejected 401 (TMF shape) before any work.
    result = router.handler(
        make_api_event(method="GET", path=f"{_CONTROL}/config"), None
    )
    assert result["statusCode"] == 401
    body = _body(result)
    assert body["code"] == "401"


def test_control_api_without_admin_role_is_403(store: Any, as_caller: Any) -> None:
    as_caller(NON_ADMIN)
    result = router.handler(
        make_api_event(method="GET", path=f"{_CONTROL}/config"), None
    )
    assert result["statusCode"] == 403
    body = _body(result)
    assert body["code"] == "403"


def test_admin_is_authorized(store: Any, as_caller: Any) -> None:
    as_caller(ADMIN)
    result = router.handler(
        make_api_event(method="GET", path=f"{_CONTROL}/config"), None
    )
    assert result["statusCode"] == 200
    assert _body(result)["scenario"] == "happy"


# ==========================================================================
# Control API — config / scenarios / seed / reset / chargeRecords
# ==========================================================================


def test_put_config_switches_scenario_mid_run(store: Any, as_caller: Any) -> None:
    """The spec's scenario: a live scenario switch during a run takes effect
    for subsequent calls with no redeployment."""
    as_caller(ADMIN)
    result = router.handler(
        make_api_event(
            method="PUT",
            path=f"{_CONTROL}/config",
            body={"scenario": "reject-charge-start"},
        ),
        None,
    )
    assert result["statusCode"] == 200
    assert _body(result)["scenario"] == "reject-charge-start"
    # Subsequent charge starts are rejected per the new scenario.
    rejected = router.handler(
        _data_event(
            "POST",
            f"{_DATA}/charges",
            headers={"Idempotency-Key": "key-1"},
            body=_CHARGE_START,
        ),
        None,
    )
    assert rejected["statusCode"] == 409


def test_invalid_config_is_rejected_and_previous_kept(
    store: Any, as_caller: Any
) -> None:
    """The spec's scenario: failureRate 150 / negative latency → 400, the
    previous configuration remains in effect."""
    as_caller(ADMIN)
    result = router.handler(
        make_api_event(
            method="PUT", path=f"{_CONTROL}/config", body={"failureRate": 150}
        ),
        None,
    )
    assert result["statusCode"] == 400
    # The previous config is still in effect.
    current = router.handler(
        make_api_event(method="GET", path=f"{_CONTROL}/config"), None
    )
    assert _body(current)["failureRate"] == 0.0
    assert _body(current)["scenario"] == "happy"


def test_unknown_config_key_is_rejected(store: Any, as_caller: Any) -> None:
    as_caller(ADMIN)
    result = router.handler(
        make_api_event(method="PUT", path=f"{_CONTROL}/config", body={"bogus": 1}), None
    )
    assert result["statusCode"] == 400
    assert "bogus" in _body(result)["message"]


def test_list_scenarios(store: Any, as_caller: Any) -> None:
    as_caller(ADMIN)
    result = router.handler(
        make_api_event(method="GET", path=f"{_CONTROL}/scenarios"), None
    )
    assert result["statusCode"] == 200
    names = [item["name"] for item in _body(result)["scenarios"]]
    assert names == [
        "happy",
        "slow",
        "reject-charge-start",
        "late-confirmation",
        "down",
    ]


def test_seed_is_idempotent(store: Any, as_caller: Any) -> None:
    as_caller(ADMIN)
    first = router.handler(make_api_event(method="POST", path=f"{_CONTROL}/seed"), None)
    assert first["statusCode"] == 200
    assert _body(first)["seeded"] is True
    assert _body(first)["billingAccounts"] == 2
    second = router.handler(
        make_api_event(method="POST", path=f"{_CONTROL}/seed"), None
    )
    assert _body(second)["billingAccounts"] == 2  # still 2 (idempotent)


def test_reset_clears_history(store: Any, as_caller: Any) -> None:
    """The spec's scenario: reset clears the history; a subsequent collection
    read returns an empty result with X-Total-Count 0."""
    # Create a charge first.
    router.handler(
        _data_event(
            "POST",
            f"{_DATA}/charges",
            headers={"Idempotency-Key": "key-1"},
            body=_CHARGE_START,
        ),
        None,
    )
    as_caller(ADMIN)
    before = router.handler(
        make_api_event(method="GET", path=f"{_CONTROL}/chargeRecords"), None
    )
    assert int(before["headers"]["x-total-count"]) >= 1
    reset = router.handler(
        make_api_event(method="POST", path=f"{_CONTROL}/reset"), None
    )
    assert reset["statusCode"] == 200
    assert _body(reset)["reset"] is True
    after = router.handler(
        make_api_event(method="GET", path=f"{_CONTROL}/chargeRecords"), None
    )
    assert after["headers"]["x-total-count"] == "0"
    assert _body(after)["chargeRecords"] == []


def test_reset_preserves_callback_url(
    store: Any, as_caller: Any, monkeypatch: Any
) -> None:
    """deploy-3 (board m-1063): RESET clears the run state but **preserves
    the callback wiring** — ``callbackUrl`` is environment configuration (the
    hub receiver's URL), not run state; wiping it silently downgraded every
    post-reset confirmation to the poll path (the 9.3 suite resets before
    each module). Only an explicit ``PUT {"callbackUrl": null}`` clears it."""
    from nrm_simulator import url_guard

    # The guard's DNS resolution is not under test here (test_url_guard.py
    # pins it); stub it so the config write succeeds offline.
    monkeypatch.setattr(url_guard, "validate_callback_url", lambda url: None)
    as_caller(ADMIN)
    url = "https://hub.example.com/callbacks/nrm-simulator"
    put = router.handler(
        make_api_event(
            method="PUT", path=f"{_CONTROL}/config", body={"callbackUrl": url}
        ),
        None,
    )
    assert put["statusCode"] == 200
    assert _body(put)["callbackUrl"] == url

    # A reset restores the seeded run config but keeps the callbackUrl.
    reset = router.handler(
        make_api_event(method="POST", path=f"{_CONTROL}/reset"), None
    )
    assert reset["statusCode"] == 200
    config = router.handler(
        make_api_event(method="GET", path=f"{_CONTROL}/config"), None
    )
    assert config["statusCode"] == 200
    body = _body(config)
    assert body["callbackUrl"] == url
    assert body["scenario"] == "happy"  # the rest is the seeded default
    assert body["chargeCounter"] == 0

    # An explicit null still clears it — and a later reset keeps it cleared.
    clear = router.handler(
        make_api_event(
            method="PUT", path=f"{_CONTROL}/config", body={"callbackUrl": None}
        ),
        None,
    )
    assert clear["statusCode"] == 200
    assert _body(clear)["callbackUrl"] is None
    router.handler(make_api_event(method="POST", path=f"{_CONTROL}/reset"), None)
    config2 = router.handler(
        make_api_event(method="GET", path=f"{_CONTROL}/config"), None
    )
    assert _body(config2)["callbackUrl"] is None


def test_charge_record_retrievable_by_id(store: Any, as_caller: Any) -> None:
    created = router.handler(
        _data_event(
            "POST",
            f"{_DATA}/charges",
            headers={"Idempotency-Key": "key-1"},
            body=_CHARGE_START,
        ),
        None,
    )
    charge_id = _body(created)["chargeId"]
    as_caller(ADMIN)
    record = router.handler(
        make_api_event(method="GET", path=f"{_CONTROL}/chargeRecords/{charge_id}"), None
    )
    assert record["statusCode"] == 200
    body = _body(record)
    assert body["id"] == charge_id
    assert body["kind"] == "charge-start"
    assert body["orderItemRef"] == "oi-9"
    assert body["billingAccountRef"] == "ba-77"
    assert body["idempotencyKey"] == "key-1"


def test_charge_records_collection_reports_totals(store: Any, as_caller: Any) -> None:
    for index in range(12):
        router.handler(
            _data_event(
                "POST",
                f"{_DATA}/charges",
                headers={"Idempotency-Key": f"key-{index}"},
                body={**_CHARGE_START, "orderItemRef": f"oi-{index}"},
            ),
            None,
        )
    as_caller(ADMIN)
    result = router.handler(
        make_api_event(
            method="GET",
            path=f"{_CONTROL}/chargeRecords",
            query_string="offset=0&limit=10",
        ),
        None,
    )
    assert result["statusCode"] == 200
    assert len(_body(result)["chargeRecords"]) == 10
    assert result["headers"]["x-total-count"] == "12"
    assert result["headers"]["x-result-count"] == "10"


def test_unknown_charge_record_is_404(store: Any, as_caller: Any) -> None:
    as_caller(ADMIN)
    result = router.handler(
        make_api_event(method="GET", path=f"{_CONTROL}/chargeRecords/ch-nope"), None
    )
    assert result["statusCode"] == 404


def test_list_charges_schema_violating_filter_is_vendor_400(store: Any) -> None:
    """TEST-NRM-1 + TEST-NRM-2: a schema-violating filter (present-but-empty
    minLength-1 id, or an out-of-enum status) is a 400 — not a silent 200
    empty page — and the DATA surface answers it in the vendor VendorError
    shape (m-0808)."""
    for query in (
        "orderItemRef=",
        "billingAccountId=",
        "status=bogus",
        "offset=abc",
        "limit=0",
    ):
        result = router.handler(
            _data_event("GET", f"{_DATA}/charges", query_string=query), None
        )
        assert result["statusCode"] == 400, query
        error = _body(result)["error"]
        assert error["code"] == "INVALID_REQUEST", query
        assert isinstance(error["reason"], str) and error["reason"], query


def test_list_billing_accounts_bad_paging_is_vendor_400(store: Any) -> None:
    """TEST-NRM-2: paging validation on GET /v1/billingAccounts is vendor-
    shaped too (contract › VendorBadRequest on both collection GETs)."""
    result = router.handler(
        _data_event("GET", f"{_DATA}/billingAccounts", query_string="offset=abc"), None
    )
    assert result["statusCode"] == 400
    assert _body(result)["error"]["code"] == "INVALID_REQUEST"


def test_malformed_data_body_is_vendor_400(store: Any) -> None:
    """TEST-NRM-2: a body that is not a valid JSON object (non-object JSON,
    malformed JSON) answers the vendor 400 shape on the data commands — not
    the shared parse_request TMF 400."""
    for body in ("[null, null]", "{not json"):
        for path in (f"{_DATA}/charges", f"{_DATA}/charge-stops"):
            result = router.handler(
                _data_event(
                    "POST",
                    path,
                    headers={"Idempotency-Key": "key-1"},
                    body=body,
                ),
                None,
            )
            assert result["statusCode"] == 400, (path, body)
            assert _body(result)["error"]["code"] == "INVALID_REQUEST", (path, body)


def test_list_charge_records_schema_violating_filter_is_400(
    store: Any, as_caller: Any
) -> None:
    """TEST-NRM-1: the same on the charge-records collection (control API).
    TEST-NRM-2: the CONTROL surface keeps the TMF error shape (m-0808)."""
    as_caller(ADMIN)
    for query in (
        "orderItemRef=",
        "kind=bogus",
        "status=bogus",
        "offset=abc",
    ):
        result = router.handler(
            make_api_event(
                method="GET", path=f"{_CONTROL}/chargeRecords", query_string=query
            ),
            None,
        )
        assert result["statusCode"] == 400, query
        assert _body(result)["reason"] == "InvalidInput", query


def test_charge_records_status_rejected_filter_is_accepted(
    store: Any, as_caller: Any
) -> None:
    """TEST-NRM-4: ``rejected`` is in the contract's ``ChargeRecordStatus``
    enum, so ``GET /chargeRecords?status=rejected`` is schema-valid and must
    answer 200 (an empty page here — nothing is rejected today), not the 400
    an out-of-enum value gets."""
    as_caller(ADMIN)
    result = router.handler(
        make_api_event(
            method="GET",
            path=f"{_CONTROL}/chargeRecords",
            query_string="status=rejected",
        ),
        None,
    )
    assert result["statusCode"] == 200
    assert _body(result)["chargeRecords"] == []
    assert result["headers"]["x-total-count"] == "0"


def test_tiny_failure_rate_is_clamped_not_500(store: Any, as_caller: Any) -> None:
    """TEST-NRM-5: a schema-valid but denormal-tiny ``failureRate`` (within
    the contract's 0..100) must not 500 in the DynamoDB serializer — it is
    clamped to 0.0 and stored (2xx)."""
    as_caller(ADMIN)
    result = router.handler(
        make_api_event(
            method="PUT",
            path=f"{_CONTROL}/config",
            body={"failureRate": 1.6822990588798368e-283},
        ),
        None,
    )
    assert result["statusCode"] == 200
    assert _body(result)["failureRate"] == 0.0
    # The clamp is stored, not just echoed: a fresh read agrees.
    current = router.handler(
        make_api_event(method="GET", path=f"{_CONTROL}/config"), None
    )
    assert _body(current)["failureRate"] == 0.0


def test_control_api_bad_body_stays_tmf_400(store: Any, as_caller: Any) -> None:
    """TEST-NRM-2: the control API's parse failures keep the TMF shape — only
    the data surface answers the vendor VendorError (m-0808)."""
    as_caller(ADMIN)
    result = router.handler(
        make_api_event(method="PUT", path=f"{_CONTROL}/config", body="[1, 2]"), None
    )
    assert result["statusCode"] == 400
    body = _body(result)
    assert body["reason"] == "InvalidInput"
    assert "error" not in body


# ==========================================================================
# Callback signing + url_guard at config-write
# ==========================================================================


def test_callback_signature_shape(store: Any) -> None:
    from nrm_simulator import callback

    timestamp, signature = callback.sign_callback(
        body='{"a":1}', secret="s3cret", timestamp="2026-12-01T00:00:00Z"
    )
    assert timestamp == "2026-12-01T00:00:00Z"
    import hashlib
    import hmac as hmac_mod

    expected = hmac_mod.new(
        b"s3cret", b'2026-12-01T00:00:00Z.{"a":1}', hashlib.sha256
    ).hexdigest()
    assert signature == expected


def test_callback_default_timestamp_is_epoch_seconds(store: Any) -> None:
    """deploy-2 (m-1063): the DEFAULT timestamp is **Unix epoch seconds** —
    the hub's callback receiver parses ``X-Galaxy-Timestamp`` as ``int()`` and
    applies its 5-minute replay window; an ISO 8601 value is rejected 401
    ``InvalidSignature`` (the run-2 evidence: the callback never confirmed)."""
    import time

    from nrm_simulator import callback

    before = int(time.time())
    timestamp, _signature = callback.sign_callback(body="{}", secret="s3cret")
    after = int(time.time())
    assert timestamp.isdigit(), (
        f"the default timestamp must be a decimal-integer epoch string, got {timestamp!r}"
    )
    assert before <= int(timestamp) <= after


def test_config_write_validates_callback_url(store: Any, as_caller: Any) -> None:
    """TM-IS-03: the url_guard at config-write — a private/loopback URL is
    rejected with a TMF 400 and the previous config stays in effect."""
    as_caller(ADMIN)
    result = router.handler(
        make_api_event(
            method="PUT",
            path=f"{_CONTROL}/config",
            body={"callbackUrl": "https://169.254.169.254/latest"},
        ),
        None,
    )
    assert result["statusCode"] == 400
    current = router.handler(
        make_api_event(method="GET", path=f"{_CONTROL}/config"), None
    )
    assert _body(current)["callbackUrl"] is None  # previous config in effect


def test_send_time_guard_aborts_on_failure(store: Any, monkeypatch: Any) -> None:
    """TM-IS-03: the url_guard re-runs at every callback-send — a guard
    failure aborts the send (fail closed)."""
    from nrm_simulator import callback

    sent: list[str] = []

    def failing_validator(url: str) -> None:
        raise ValueError("guard failed")

    result = callback.send_signed_callback(
        callback_url="https://hub.example.com/cb",
        payload={"externalRef": "ch-1"},
        secret_provider=lambda: "s3cret",
        url_validator=failing_validator,
    )
    assert result is False
    assert sent == []

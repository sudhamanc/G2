"""Task 4.3 — the accept pipeline's gates (design §3)."""

from __future__ import annotations

from typing import Any

import pytest
from conftest import BODY, DEFINITION, PROFILE  # noqa: F401

from fulfillment_core.accept import accept_work
from fulfillment_core.errors import VendorApiError
from fulfillment_core.seed_data import default_config


def _config(store: Any, **overrides: Any) -> dict[str, Any]:
    return {**(store.get_config() or default_config()), **overrides}


def test_absent_parameters_serialize_as_empty_object(seeded_profile: Any) -> None:
    """TEST-FS-1: the contract declares ``parameters`` ``type: object``
    (non-nullable) — a request without ``parameters`` (optional) answers
    ``{}``, never ``null``."""
    store = seeded_profile
    body = {key: value for key, value in BODY.items() if key != "parameters"}
    outcome = accept_work(
        PROFILE,
        store,
        body=body,
        idempotency_key="k-params-absent",
        correlation_id=None,
        config=_config(store),
        now_ms=1_700_000_000_000,
    )
    assert outcome.status == 201
    assert outcome.body["parameters"] == {}
    # The same-key replay returns the identical original.
    replay = accept_work(
        PROFILE,
        store,
        body=body,
        idempotency_key="k-params-absent",
        correlation_id=None,
        config=_config(store),
        now_ms=1_700_000_000_000,
    )
    assert replay.body == outcome.body


def test_missing_site_ref_rejected_no_work(seeded_profile: Any) -> None:
    store = seeded_profile
    with pytest.raises(VendorApiError) as excinfo:
        accept_work(
            PROFILE,
            store,
            body={"workType": "ott-security-activation", "orderItemRef": "oi-1"},
            idempotency_key="k1",
            correlation_id=None,
            config=_config(store),
            now_ms=1_700_000_000_000,
        )
    assert excinfo.value.code == "INVALID_REQUEST"
    assert "siteRef" in excinfo.value.reason
    # No work item created; a rejected record written; the key not consumed.
    assert store.scan_works() == []
    assert store.get_idem("k1") is None
    records = store.query_records(filters={"status": "rejected"})
    assert len(records) == 1


def test_unknown_work_type_rejected_naming_field(seeded_profile: Any) -> None:
    store = seeded_profile
    with pytest.raises(VendorApiError) as excinfo:
        accept_work(
            PROFILE,
            store,
            body={**BODY, "workType": "nope"},
            idempotency_key="k1",
            correlation_id=None,
            config=_config(store),
            now_ms=1_700_000_000_000,
        )
    assert "workType" in excinfo.value.reason
    assert store.scan_works() == []


def test_unknown_related_work_ref_rejected(seeded_profile: Any) -> None:
    store = seeded_profile
    with pytest.raises(VendorApiError) as excinfo:
        accept_work(
            PROFILE,
            store,
            body={**BODY, "relatedWorkRef": "wo-doesnotexist"},
            idempotency_key="k1",
            correlation_id=None,
            config=_config(store),
            now_ms=1_700_000_000_000,
        )
    assert "relatedWorkRef" in excinfo.value.reason


def test_terminate_with_no_prior_work_still_accepted(seeded_profile: Any) -> None:
    # PONR/validity is orchestration behavior — the simulator accepts.
    store = seeded_profile
    store.put_worktype(
        {
            "name": "ott-security-termination",
            "kind": "terminate",
            "serviceCategory": "ott-security",
            "statusProgression": ["pending", "received", "in-progress", "completed"],
            "stepDurationsMs": [0, 2500, 5500, 9000],
            "description": "test",
        }
    )
    outcome = accept_work(
        PROFILE,
        store,
        body={**BODY, "workType": "ott-security-termination"},
        idempotency_key="k-term",
        correlation_id=None,
        config=_config(store),
        now_ms=1_700_000_000_000,
    )
    assert outcome.status == 201


def test_cross_operation_key_reuse_rejected(seeded_profile: Any) -> None:
    from fulfillment_core.accept import cancel_work_order

    store = seeded_profile
    outcome = accept_work(
        PROFILE,
        store,
        body=BODY,
        idempotency_key="shared",
        correlation_id=None,
        config=_config(store),
        now_ms=1_700_000_000_000,
    )
    assert outcome.status == 201
    with pytest.raises(VendorApiError) as excinfo:
        cancel_work_order(
            PROFILE,
            store,
            body={"workOrderId": outcome.body["workOrderId"]},
            idempotency_key="shared",
            now_ms=1_700_000_000_000,
        )
    assert excinfo.value.code == "INVALID_REQUEST"


def test_fail_first_scenario_first_call_503_retry_accepted(seeded_profile: Any) -> None:
    store = seeded_profile
    config = _config(store, scenario="fail-first-succeeds-on-retry")
    with pytest.raises(VendorApiError) as excinfo:
        accept_work(
            PROFILE,
            store,
            body=BODY,
            idempotency_key="k-ff",
            correlation_id=None,
            config=config,
            now_ms=1_700_000_000_000,
        )
    assert excinfo.value.code == "TEMPORARILY_UNAVAILABLE"
    # The key is NOT consumed (no IDEM# write); the sighting is recorded.
    assert store.get_idem("k-ff") is None
    assert store.get_failseen("k-ff") is not None
    # The same-key retry is accepted.
    retry = accept_work(
        PROFILE,
        store,
        body=BODY,
        idempotency_key="k-ff",
        correlation_id=None,
        config=config,
        now_ms=1_700_000_000_000,
    )
    assert retry.status == 201


def test_failure_rate_overlay_rejects_without_poisoning_the_key(
    seeded_profile: Any,
) -> None:
    store = seeded_profile
    # failureRate 100 rejects every call (retryable, key not consumed).
    config = _config(store, failureRate=100)
    with pytest.raises(VendorApiError) as excinfo:
        accept_work(
            PROFILE,
            store,
            body=BODY,
            idempotency_key="k-fr",
            correlation_id=None,
            config=config,
            now_ms=1_700_000_000_000,
        )
    assert excinfo.value.code == "TEMPORARILY_UNAVAILABLE"
    assert store.get_idem("k-fr") is None
    assert store.scan_works() == []


def test_accept_201_shape_and_idempotent_replay(seeded_profile: Any) -> None:
    store = seeded_profile
    config = _config(store)
    outcome = accept_work(
        PROFILE,
        store,
        body=BODY,
        idempotency_key="k-201",
        correlation_id="corr-9",
        config=config,
        now_ms=1_700_000_000_000,
    )
    assert outcome.status == 201
    body = outcome.body
    assert body["workOrderId"].startswith("wo-") and len(body["workOrderId"]) == 15
    assert body["status"] == "pending"
    assert body["correlationId"] == "corr-9"
    assert body["error"] is None
    # Same key + same refs ⇒ the same id; a replay returns the original.
    replay = accept_work(
        PROFILE,
        store,
        body=BODY,
        idempotency_key="k-201",
        correlation_id=None,
        config=config,
        now_ms=1_700_000_000_000,
    )
    assert replay.body == body
    assert len(store.scan_works()) == 1


def test_rejection_after_accept_records_failed_plan(seeded_profile: Any) -> None:
    store = seeded_profile
    config = _config(store, scenario="rejection-after-accept")
    outcome = accept_work(
        PROFILE,
        store,
        body=BODY,
        idempotency_key="k-rej",
        correlation_id=None,
        config=config,
        now_ms=1_700_000_000_000,
    )
    work = store.get_work(outcome.body["workOrderId"])
    assert work is not None
    plan = work["outcomePlan"]
    assert plan["finalOutcome"] == "failed"
    assert plan["outcomeError"]["code"] == "FULFILLMENT_FAILED"
    assert plan["callbackDueAtMs"] >= plan["terminalAtMs"]

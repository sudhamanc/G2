"""Task 4.5 — the workRecords collection, fields= projection, seed and reset
(design §1, §7, §8)."""

from __future__ import annotations

from typing import Any

import pytest
from conftest import BODY, DEFINITION, PROFILE  # noqa: F401
from galaxy_common.tmf import TmfApiError

from fulfillment_core import deps
from fulfillment_core.accept import accept_work
from fulfillment_core.history import (
    CONFIG_REQUIRED_FIELDS,
    RECORD_REQUIRED_FIELDS,
    get_config,
    get_work_record,
    list_work_records,
    project_fields,
    put_config,
    reset,
    seed,
)
from fulfillment_core.seed_data import default_config


def _config(store: Any, **overrides: Any) -> dict[str, Any]:
    return {**(store.get_config() or default_config()), **overrides}


def _accept(store: Any, key: str, site: str = "site-a", **config_overrides: Any) -> str:
    outcome = accept_work(
        PROFILE,
        store,
        body={**BODY, "siteRef": site},
        idempotency_key=key,
        correlation_id=None,
        config=_config(store, **config_overrides),
        now_ms=1_700_000_000_000,
    )
    return outcome.body["workOrderId"]


def test_record_retrievable_by_id(seeded_profile: Any) -> None:
    store = seeded_profile
    work_id = _accept(store, "k-rec-1")
    record = get_work_record(store, work_id, now_ms=1_700_000_000_000)
    assert record is not None
    assert record["id"] == work_id
    assert record["kind"] == "activate"
    assert record["workRef"] == work_id
    assert record["scenario"] == "happy-path"
    assert record["status"] == "pending"  # live materialized at accept time
    assert record["callbackDelivery"]["state"] == "scheduled"
    assert get_work_record(store, "wo-nope") is None


def test_record_live_status_for_in_flight_work(seeded_profile: Any) -> None:
    store = seeded_profile
    work_id = _accept(store, "k-rec-2")
    work = store.get_work(work_id)
    assert work is not None
    terminal_at = int(work["outcomePlan"]["terminalAtMs"])
    record = get_work_record(store, work_id, now_ms=terminal_at + 1000)
    assert record is not None and record["status"] == "completed"


def test_collection_totals_and_pagination(seeded_profile: Any) -> None:
    store = seeded_profile
    for i in range(3):
        _accept(store, f"k-rec-page-{i}", site=f"site-{i}")
    page, total = list_work_records(store, filters={}, offset=0, limit=2, fields=None)
    assert total == 3
    assert len(page) == 2
    page2, _ = list_work_records(store, filters={}, offset=2, limit=2, fields=None)
    assert len(page2) == 1
    # Newest first.
    assert page[0]["id"] != page2[0]["id"]


def test_collection_filters(seeded_profile: Any) -> None:
    store = seeded_profile
    _accept(store, "k-rec-f1", site="site-a")
    _accept(store, "k-rec-f2", site="site-b", scenario="rejection-after-accept")
    items, total = list_work_records(
        store, filters={"siteRef": "site-b"}, offset=0, limit=50, fields=None
    )
    assert total == 1 and items[0]["siteRef"] == "site-b"
    items, total = list_work_records(
        store,
        filters={"scenario": "rejection-after-accept"},
        offset=0,
        limit=50,
        fields=None,
    )
    assert total == 1


def test_fields_allow_list_and_identity_preservation(seeded_profile: Any) -> None:
    store = seeded_profile
    work_id = _accept(store, "k-rec-fields")
    items, _ = list_work_records(
        store, filters={}, offset=0, limit=10, fields="id,status"
    )
    body = items[0]
    # The required fields are never dropped (TEST-CPQ-1 / TEST-FS-2
    # convention — a projection can never produce a schema-violating body).
    assert body["id"] == work_id
    assert "status" in body
    assert set(RECORD_REQUIRED_FIELDS) <= set(body.keys())
    # Unknown attribute → TMF 400.
    with pytest.raises(TmfApiError):
        list_work_records(store, filters={}, offset=0, limit=10, fields="bogus")


def test_whitespace_fields_selection_treated_as_absent(seeded_profile: Any) -> None:
    """TEST-FS-4: an all-whitespace ``fields=`` value is the full item
    (treated as absent) — never an empty projection."""
    store = seeded_profile
    _accept(store, "k-rec-ws")
    full, _ = list_work_records(store, filters={}, offset=0, limit=10, fields=None)
    for value in (" ", "\r", " , ", "\t\n"):
        items, _ = list_work_records(
            store, filters={}, offset=0, limit=10, fields=value
        )
        assert items == full, value


def test_project_fields_whitespace_selection_returns_full_item() -> None:
    item = {"id": "wo-1", "kind": "activate", "status": "pending"}
    assert (
        project_fields(item, " \r\t ", frozenset({"id", "kind", "status"}), ("id",))
        == item
    )


def test_config_fields_selection_keeps_required(seeded_profile: Any) -> None:
    """TEST-FS-2 convention on the config read: the required SimulatorConfig
    fields ride along regardless of the selection."""
    config = get_config(seeded_profile, fields="scenario")
    assert set(CONFIG_REQUIRED_FIELDS) <= set(config.keys())
    assert config["scenario"]


def test_project_fields_identity_always_present() -> None:
    item = {"id": "wo-1", "name": "x", "kind": "activate"}
    projected = project_fields(item, "kind", frozenset({"kind", "id", "name"}), ("id",))
    assert projected == {"kind": "activate", "id": "wo-1"}


def test_put_config_merge_and_invalid_keeps_previous(seeded_profile: Any) -> None:
    store = seeded_profile
    put_config(store, {"scenario": "late-callback", "callbackDelayMs": 7_200_000})
    config = store.get_config()
    assert config is not None
    assert config["scenario"] == "late-callback"
    assert config["callbackDelayMs"] == 7_200_000
    # A scenario switch never resets callbackUrl (merge semantics).
    put_config(store, {"scenario": "timeout"})
    config = store.get_config()
    assert config is not None and config["scenario"] == "timeout"
    # Invalid → 400, previous configuration remains in effect.
    with pytest.raises(TmfApiError):
        put_config(store, {"failureRate": 150})
    config = store.get_config()
    assert config is not None and config["scenario"] == "timeout"


def test_seed_get_or_create_never_overwrites_config(seeded_profile: Any) -> None:
    store = seeded_profile
    put_config(store, {"scenario": "timeout", "seed": "operator-seed"})
    result = seed(store, PROFILE, default_config=default_config())
    assert result["workTypes"] == 1 and result["scenarios"] == 6
    config = store.get_config()
    assert config is not None
    # The operator's configuration survived the re-seed.
    assert config["scenario"] == "timeout"
    assert config["seed"] == "operator-seed"


def test_reset_clears_history_and_preserves_callback_url(seeded_profile: Any) -> None:
    store = seeded_profile
    # Stub the URL guard (the guard's own ranges are proven in
    # test_url_guard_signing; here the seam only needs to pass).
    deps.set_url_validator(lambda url: None)
    put_config(store, {"callbackUrl": "https://hub.example.com/callbacks/cosmos"})
    _accept(store, "k-reset-1")
    _accept(store, "k-reset-2", site="site-b")
    result = reset(store, PROFILE, default_config=default_config())
    assert result["reset"] is True
    assert result["clearedRecords"] >= 2
    # A subsequent collection read returns an empty result with total 0.
    items, total = list_work_records(store, filters={}, offset=0, limit=50, fields=None)
    assert total == 0 and items == []
    assert store.scan_works() == []
    # The callbackUrl wiring survives the reset (NRM precedent); the rest of
    # the config is back to defaults.
    config = store.get_config()
    assert config is not None
    assert config["callbackUrl"] == "https://hub.example.com/callbacks/cosmos"
    assert config["scenario"] == "happy-path"
    assert config["workCounter"] == 0 and config["callCounter"] == 0
    # Only an explicit PUT {"callbackUrl": null} clears it (the attribute is
    # removed — DynamoDB has no null type).
    put_config(store, {"callbackUrl": None})
    config = store.get_config()
    assert config is not None and config.get("callbackUrl") is None

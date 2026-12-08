"""Unit test for ``sync_entry.py`` (the scheduled-sweep plain Lambda)."""

from __future__ import annotations

from typing import Any

from party_account import deps, sync_entry


class FakeSource:
    def __init__(self) -> None:
        self.calls = 0

    def list_customers(self) -> list[dict[str, Any]]:
        self.calls += 1
        return []

    def list_party_roles(self) -> list[dict[str, Any]]:
        return []

    def list_billing_accounts(self) -> list[dict[str, Any]]:
        return []


def test_scheduled_sweep_runs_the_sync_routine(dsql: Any, monkeypatch: Any) -> None:
    source = FakeSource()
    monkeypatch.setattr(deps, "_source_client", source)
    result = sync_entry.handler({}, None)
    assert result["status"] == "completed"
    assert source.calls == 1
    run = dsql.tables["party_sync_run"][0]
    assert run["sync_trigger"] == "scheduled"
    assert run["scope"] == "all"
    assert run["status"] == "completed"


def test_scheduled_sweep_records_failure_without_raising(
    dsql: Any, monkeypatch: Any
) -> None:
    """A source outage never fails the invocation — the failed run is recorded
    and the next schedule retries (failure isolation)."""
    from party_account.source_client import SourceUnavailableError

    class DownSource:
        def list_customers(self) -> list[dict[str, Any]]:
            raise SourceUnavailableError("down")

        def list_party_roles(self) -> list[dict[str, Any]]:
            raise SourceUnavailableError("down")

        def list_billing_accounts(self) -> list[dict[str, Any]]:
            raise SourceUnavailableError("down")

    monkeypatch.setattr(deps, "_source_client", DownSource())
    result = sync_entry.handler({}, None)
    assert result["status"] == "failed"
    assert result["reason"] == "SourceOfTruthUnavailable"
    assert dsql.tables["party_sync_run"][0]["status"] == "failed"

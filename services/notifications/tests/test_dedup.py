"""Dedup tests (task 5.1 layer 1 — TM-2 ordering): the marker read (present
→ skip), the post-commit best-effort conditional write, and the write
failure never failing the message."""

from __future__ import annotations

from typing import Any

import pytest
from botocore.exceptions import ClientError

from notifications import dedup, deps


class _FakeTable:
    def __init__(
        self,
        *,
        exists: bool = False,
        fail_write: bool = False,
        conditional_fail: bool = False,
    ) -> None:
        self.exists = exists
        self.fail_write = fail_write
        self.conditional_fail = conditional_fail
        self.written: list[dict[str, Any]] = []

    def get_item(self, *, Key: dict[str, Any]) -> dict[str, Any]:
        return {"Item": {"event_id": Key["event_id"]}} if self.exists else {}

    def put_item(self, *, Item: dict[str, Any], ConditionExpression: str) -> None:
        assert ConditionExpression == "attribute_not_exists(event_id)"
        if self.fail_write:
            raise ClientError({"Error": {"Code": "InternalServerError"}}, "PutItem")
        if self.conditional_fail:
            raise ClientError(
                {"Error": {"Code": "ConditionalCheckFailedException"}}, "PutItem"
            )
        self.written.append(Item)


class _FakeDdb:
    def __init__(self, table: _FakeTable) -> None:
        self._table = table

    def Table(self, name: str) -> _FakeTable:
        return self._table


def _stage(table: _FakeTable) -> None:
    deps.set_dedupe_client(_FakeDdb(table))


def test_marker_present_skips(monkeypatch: pytest.MonkeyPatch) -> None:
    _stage(_FakeTable(exists=True))
    assert dedup.marker_exists("ev-1") is True


def test_marker_absent_processes(monkeypatch: pytest.MonkeyPatch) -> None:
    _stage(_FakeTable(exists=False))
    assert dedup.marker_exists("ev-1") is False


def test_marker_read_failure_treated_as_absent(monkeypatch: pytest.MonkeyPatch) -> None:
    """A dedup-table outage must never silently drop notifications — the
    read fails open toward processing (the DSQL unique key is the
    authoritative layer)."""

    class _Broken:
        def Table(self, name: str) -> Any:
            raise ClientError({"Error": {"Code": "InternalServerError"}}, "GetItem")

    deps.set_dedupe_client(_Broken())
    assert dedup.marker_exists("ev-1") is False


def test_post_commit_marker_write_is_conditional_with_ttl() -> None:
    table = _FakeTable()
    _stage(table)
    assert dedup.write_marker_best_effort("ev-1") is True
    item = table.written[0]
    assert item["event_id"] == "ev-1"
    assert item["expires_at"] > 0  # the 7-day TTL attribute


def test_marker_write_failure_never_fails_the_message() -> None:
    """TM-2: the marker write is best-effort — a write failure is logged +
    metric'd and never raises (the notifications are already committed; a
    redelivery reprocesses and the unique key dedups)."""
    _stage(_FakeTable(fail_write=True))
    assert dedup.write_marker_best_effort("ev-1") is False  # no raise


def test_marker_write_conditional_conflict_is_effect_free() -> None:
    """A concurrent invocation already wrote it — effect-free success."""
    _stage(_FakeTable(conditional_fail=True))
    assert dedup.write_marker_best_effort("ev-1") is True


def test_marker_ttl_is_seven_days() -> None:
    assert dedup.MARKER_TTL_S == 7 * 24 * 3600

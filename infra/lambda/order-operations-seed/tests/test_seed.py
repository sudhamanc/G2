"""Unit tests for the order-operations seed custom resource (add-party-account task 8.1).

Proves, with an in-memory fake connection (no AWS, no cluster):
- the seed inserts the ``orderOperations`` system role row idempotently
  (``ON CONFLICT (name) DO NOTHING`` — a re-run is a no-op);
- the insert carries ``is_system = true``;
- the CFN handler runs the seed on Create/Update and is a no-op on Delete;
- a failure is re-raised with a generic message (no internal detail echoed).
"""

from __future__ import annotations

from contextlib import contextmanager
from typing import Any

import pytest

from galaxy_order_operations_seed.handler import (
    ORDER_OPERATIONS_DESCRIPTION,
    ORDER_OPERATIONS_ROLE,
    lambda_handler,
    seed_role,
)


class FakeResult:
    """Minimal execute() result (psycopg cursor surface)."""

    def __init__(self, rowcount: int) -> None:
        self.rowcount = rowcount


class FakeConn:
    """In-memory DSQL connection fake recording every statement."""

    def __init__(self, rowcount: int = 1) -> None:
        self._rowcount = rowcount
        self.statements: list[str] = []
        self.params: list[tuple[Any, ...] | None] = []
        self.transaction_depth = 0
        self.max_transaction_depth = 0

    @contextmanager
    def transaction(self) -> Any:
        self.transaction_depth += 1
        self.max_transaction_depth = max(
            self.max_transaction_depth, self.transaction_depth
        )
        try:
            yield self
        finally:
            self.transaction_depth -= 1

    def execute(self, sql: str, params: tuple[Any, ...] | None = None) -> FakeResult:
        self.statements.append(sql)
        self.params.append(params)
        return FakeResult(self._rowcount)


# ------------------------------------------------------------------ seed_role


def test_seed_role_inserts_the_order_operations_system_role() -> None:
    conn = FakeConn(rowcount=1)
    inserted = seed_role(conn)

    assert inserted is True
    assert len(conn.statements) == 1
    sql = conn.statements[0]
    assert "INSERT INTO identity_role" in sql
    # Idempotent: a re-run must not fail on the UNIQUE name.
    assert "ON CONFLICT (name) DO NOTHING" in sql
    assert conn.params[0] == (ORDER_OPERATIONS_ROLE, ORDER_OPERATIONS_DESCRIPTION, True)
    assert ORDER_OPERATIONS_ROLE == "orderOperations"
    # One statement commits in its own transaction (never nested).
    assert conn.max_transaction_depth == 1


def test_seed_role_reports_no_insert_when_the_row_exists() -> None:
    conn = FakeConn(rowcount=0)
    assert seed_role(conn) is False


# ------------------------------------------------------------------- handler


def test_handler_create_runs_the_seed(monkeypatch: pytest.MonkeyPatch) -> None:
    conn = FakeConn(rowcount=1)
    monkeypatch.setattr("galaxy_order_operations_seed.handler._connect", lambda: conn)

    response = lambda_handler({"RequestType": "Create"}, None)

    assert response["PhysicalResourceId"] == "order-operations-seed"
    assert response["Data"]["status"] == "seeded"
    assert response["Data"]["role"] == "orderOperations"
    assert response["Data"]["inserted"] is True
    assert len(conn.statements) == 1


def test_handler_update_is_idempotent(monkeypatch: pytest.MonkeyPatch) -> None:
    # A re-run (row already present) reports inserted=False and does not fail.
    conn = FakeConn(rowcount=0)
    monkeypatch.setattr("galaxy_order_operations_seed.handler._connect", lambda: conn)

    response = lambda_handler({"RequestType": "Update"}, None)

    assert response["Data"]["inserted"] is False


def test_handler_delete_is_noop() -> None:
    response = lambda_handler({"RequestType": "Delete"}, None)
    assert response == {"PhysicalResourceId": "order-operations-seed"}


def test_handler_failure_is_generic(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom() -> Any:
        raise RuntimeError("secret internal detail")

    monkeypatch.setattr("galaxy_order_operations_seed.handler._connect", boom)

    with pytest.raises(RuntimeError) as excinfo:
        lambda_handler({"RequestType": "Create"}, None)
    # The CFN Reason carries only the generic message — no internal detail.
    assert "secret internal detail" not in str(excinfo.value)
    assert "Order-operations seed failed" in str(excinfo.value)

"""Unit tests for the integration-hub seed custom resource (add-integration-hub
task 7.2 remainder; D16).

Proves, with an in-memory fake connection (no AWS, no cluster):
- the seed upserts the ``hub_caller`` row idempotently
  (``ON CONFLICT (component) DO UPDATE`` — a re-run keeps the row in sync with
  the stack outputs instead of failing or going stale);
- the insert carries every column the seam's ``hub_caller`` gate reads
  (client_id, mode, callback_url, receiver_secret_arn, enabled=true);
- the config validation fails closed (missing client id, http mode without a
  callback URL or receiver-secret ARN, unknown mode);
- the CFN handler runs the seed on Create/Update and is a no-op on Delete;
- a runtime failure is re-raised with a generic message (no internal detail
  echoed), while a config error keeps its specific (non-secret) message.
"""

from __future__ import annotations

from contextlib import contextmanager
from typing import Any

import pytest

from galaxy_integration_hub_seed.handler import (
    SeedConfigError,
    lambda_handler,
    seed_caller,
)

#: The seeded caller (inventory-sync — the first http-mode caller, D16).
CALLER = {
    "component": "inventory-sync",
    "client_id": "inventory-sync-m2m-id-1234",
    "mode": "http",
    "callback_url": "https://api-example.execute-api.us-east-2.amazonaws.com"
    "/tmf-api/inventorySyncManagement/v5/callbacks/inventory-sync",
    "receiver_secret_arn": "arn:aws:secretsmanager:us-east-2:123456789012:"
    "secret:galaxy/dev/inventory-sync/callback-hmac-abc123",
    "function_arn": None,
}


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


# ------------------------------------------------------------------ seed_caller


def test_seed_caller_upserts_the_hub_caller_row() -> None:
    conn = FakeConn()
    seed_caller(conn, CALLER)

    assert len(conn.statements) == 1
    sql = conn.statements[0]
    assert "INSERT INTO hub_caller" in sql
    # Idempotent AND in-sync with the stack outputs on a re-deploy: the
    # delivered event-hub seed uses DO NOTHING because its row is not derived
    # from stack outputs; this row's callback_url/receiver_secret_arn are, so
    # a re-deploy must refresh them (module docstring).
    assert "ON CONFLICT (component) DO UPDATE" in sql
    for column in (
        "client_id = EXCLUDED.client_id",
        "mode = EXCLUDED.mode",
        "callback_url = EXCLUDED.callback_url",
        "receiver_secret_arn = EXCLUDED.receiver_secret_arn",
        "enabled = EXCLUDED.enabled",
        "updated_at = now()",
    ):
        assert column in sql
    # Every value is a bound parameter (DSQL rule: parameterized SQL only).
    assert conn.params[0] == (
        CALLER["component"],
        CALLER["client_id"],
        CALLER["mode"],
        CALLER["callback_url"],
        CALLER["receiver_secret_arn"],
        CALLER["function_arn"],
        True,
    )
    # One statement commits in its own transaction (never nested).
    assert conn.max_transaction_depth == 1


# ------------------------------------------------------------------- validation


def _env(monkeypatch: pytest.MonkeyPatch, **overrides: str) -> None:
    base = {
        "GALAXY_HUB_CALLER_COMPONENT": "inventory-sync",
        "GALAXY_HUB_CALLER_CLIENT_ID": "inventory-sync-m2m-id-1234",
        "GALAXY_HUB_CALLER_MODE": "http",
        "GALAXY_HUB_CALLER_CALLBACK_URL": "https://example.com/callbacks/inventory-sync",
        "GALAXY_HUB_CALLER_RECEIVER_SECRET_ARN": "arn:aws:secretsmanager:us-east-2:1:secret:x",
    }
    base.update(overrides)
    for key, value in base.items():
        monkeypatch.setenv(key, value)


def test_config_reads_the_http_mode_caller(monkeypatch: pytest.MonkeyPatch) -> None:
    _env(monkeypatch)
    from galaxy_integration_hub_seed.handler import _config_from_env

    config = _config_from_env()
    assert config["component"] == "inventory-sync"
    assert config["mode"] == "http"
    assert config["function_arn"] is None


@pytest.mark.parametrize(
    ("overrides", "missing"),
    [
        ({"GALAXY_HUB_CALLER_CLIENT_ID": ""}, "GALAXY_HUB_CALLER_CLIENT_ID"),
        ({"GALAXY_HUB_CALLER_CALLBACK_URL": ""}, "GALAXY_HUB_CALLER_CALLBACK_URL"),
        (
            {"GALAXY_HUB_CALLER_RECEIVER_SECRET_ARN": ""},
            "GALAXY_HUB_CALLER_RECEIVER_SECRET_ARN",
        ),
        ({"GALAXY_HUB_CALLER_MODE": "carrier-pigeon"}, "GALAXY_HUB_CALLER_MODE"),
    ],
)
def test_config_fails_closed(
    monkeypatch: pytest.MonkeyPatch, overrides: dict[str, str], missing: str
) -> None:
    _env(monkeypatch, **overrides)
    from galaxy_integration_hub_seed.handler import _config_from_env

    with pytest.raises(SeedConfigError, match=missing):
        _config_from_env()


# ------------------------------------------------------- sync-read caller (7.2)


def test_config_reads_the_sync_read_caller(monkeypatch: pytest.MonkeyPatch) -> None:
    # add-intake-routing-and-agreement task 7.2: product-ordering's agreement
    # read is synchronous — mode http with callback_url/receiver_secret_arn
    # NULL (the hub returns the result in the invoke response).
    monkeypatch.delenv("GALAXY_HUB_CALLER_CALLBACK_URL", raising=False)
    monkeypatch.delenv("GALAXY_HUB_CALLER_RECEIVER_SECRET_ARN", raising=False)
    monkeypatch.setenv("GALAXY_HUB_CALLER_COMPONENT", "product-ordering")
    monkeypatch.setenv("GALAXY_HUB_CALLER_CLIENT_ID", "product-ordering-m2m-id-1234")
    monkeypatch.setenv("GALAXY_HUB_CALLER_MODE", "http")
    monkeypatch.setenv("GALAXY_HUB_CALLER_SYNC_READ", "true")
    from galaxy_integration_hub_seed.handler import _config_from_env

    config = _config_from_env()
    assert config["component"] == "product-ordering"
    assert config["mode"] == "http"
    assert config["callback_url"] is None
    assert config["receiver_secret_arn"] is None


def test_sync_read_rejects_a_delivery_target(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Fail closed: a sync-read caller carrying a callback URL / receiver secret
    # is a wiring bug (the hub would never POST to it).
    _env(monkeypatch, GALAXY_HUB_CALLER_SYNC_READ="true")
    from galaxy_integration_hub_seed.handler import _config_from_env

    with pytest.raises(SeedConfigError, match="sync-read caller"):
        _config_from_env()


def test_sync_read_requires_http_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    _env(
        monkeypatch,
        GALAXY_HUB_CALLER_MODE="durable",
        GALAXY_HUB_CALLER_FUNCTION_ARN="arn:aws:lambda:us-east-2:1:function:x",
        GALAXY_HUB_CALLER_SYNC_READ="true",
    )
    from galaxy_integration_hub_seed.handler import _config_from_env

    with pytest.raises(SeedConfigError, match="requires GALAXY_HUB_CALLER_MODE=http"):
        _config_from_env()


def test_handler_seeds_the_sync_read_caller(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GALAXY_HUB_CALLER_CALLBACK_URL", raising=False)
    monkeypatch.delenv("GALAXY_HUB_CALLER_RECEIVER_SECRET_ARN", raising=False)
    monkeypatch.setenv("GALAXY_HUB_CALLER_COMPONENT", "product-ordering")
    monkeypatch.setenv("GALAXY_HUB_CALLER_CLIENT_ID", "product-ordering-m2m-id-1234")
    monkeypatch.setenv("GALAXY_HUB_CALLER_MODE", "http")
    monkeypatch.setenv("GALAXY_HUB_CALLER_SYNC_READ", "true")
    conn = FakeConn()
    monkeypatch.setattr("galaxy_integration_hub_seed.handler._connect", lambda: conn)

    response = lambda_handler({"RequestType": "Create"}, None)

    assert response["Data"]["status"] == "seeded"
    assert response["Data"]["component"] == "product-ordering"
    assert len(conn.statements) == 1
    # The NULL delivery target is bound as a parameter (never dropped from the
    # column list — the upsert keeps the row in sync on a re-deploy).
    params = conn.params[0]
    assert params[3] is None  # callback_url
    assert params[4] is None  # receiver_secret_arn


# --------------------------------------------------------------------- handler


def test_handler_create_runs_the_seed(monkeypatch: pytest.MonkeyPatch) -> None:
    _env(monkeypatch)
    conn = FakeConn()
    monkeypatch.setattr("galaxy_integration_hub_seed.handler._connect", lambda: conn)

    response = lambda_handler({"RequestType": "Create"}, None)

    assert response["PhysicalResourceId"] == "integration-hub-seed"
    assert response["Data"]["status"] == "seeded"
    assert response["Data"]["component"] == "inventory-sync"
    assert response["Data"]["mode"] == "http"
    assert len(conn.statements) == 1


def test_handler_update_is_idempotent(monkeypatch: pytest.MonkeyPatch) -> None:
    # A re-run (row already present) upserts again without failing.
    _env(monkeypatch)
    conn = FakeConn()
    monkeypatch.setattr("galaxy_integration_hub_seed.handler._connect", lambda: conn)

    response = lambda_handler({"RequestType": "Update"}, None)

    assert response["Data"]["status"] == "seeded"
    assert len(conn.statements) == 1


def test_handler_delete_is_noop() -> None:
    response = lambda_handler({"RequestType": "Delete"}, None)
    assert response == {"PhysicalResourceId": "integration-hub-seed"}


def test_handler_runtime_failure_is_generic(monkeypatch: pytest.MonkeyPatch) -> None:
    _env(monkeypatch)

    def boom() -> Any:
        raise RuntimeError("secret internal detail")

    monkeypatch.setattr("galaxy_integration_hub_seed.handler._connect", boom)

    with pytest.raises(RuntimeError) as excinfo:
        lambda_handler({"RequestType": "Create"}, None)
    # The CFN Reason carries only the generic message — no internal detail.
    assert "secret internal detail" not in str(excinfo.value)
    assert "Integration-hub seed failed" in str(excinfo.value)


def test_handler_config_error_keeps_its_specific_message(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A wiring bug (missing env var) is deterministic, not transient: the
    # specific non-secret message reaches the CFN Reason.
    monkeypatch.delenv("GALAXY_HUB_CALLER_CLIENT_ID", raising=False)

    with pytest.raises(SeedConfigError, match="GALAXY_HUB_CALLER_CLIENT_ID"):
        lambda_handler({"RequestType": "Create"}, None)

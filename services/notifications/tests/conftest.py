"""Shared fixtures for the notifications unit tests (the project-management
conftest pattern): a fresh in-memory DSQL per test, the deps seams reset,
the caller/policy staging fixtures and the moto idempotency table."""

from __future__ import annotations

import os
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fakedb import FakeDSQL, FakeDSQLProvider
from galaxy_common.auth import Caller
from testkit import FakePolicyClient

from notifications import deps

# The Powertools Metrics namespace (the project-management conftest pattern —
# the global Metrics singleton serializes on add_metric and requires it).
os.environ.setdefault("POWERTOOLS_METRICS_NAMESPACE", "galaxy-test")

MIGRATIONS_DIR = Path(__file__).parent.parent / "migrations"


@pytest.fixture(autouse=True)
def _reset_seams() -> Iterator[None]:
    """Reset the dependency seams + the M2M token cache around every test."""
    from notifications import m2m

    deps.reset()
    # Default identity-directory seam (board m-2674; ADR-0034): a SEPARATE
    # in-memory "shared cluster" so the directory reads never hit the
    # component's dedicated-cluster fake_db. Tests that assert directory
    # routing override it with the ``directory_db`` fixture.
    deps.set_directory_provider(FakeDSQLProvider(FakeDSQL()))
    m2m.reset_token_cache()
    yield
    deps.reset()
    m2m.reset_token_cache()


@pytest.fixture
def directory_db() -> FakeDSQL:
    """A separate in-memory directory cluster (the shared Foundation cluster
    stand-in — board m-2674), wired as the directory provider seam."""
    conn = FakeDSQL()
    deps.set_directory_provider(FakeDSQLProvider(conn))
    return conn


@pytest.fixture
def fake_db() -> FakeDSQL:
    """A fresh in-memory DSQL connection (wired as the provider seam)."""
    conn = FakeDSQL()
    deps.set_provider(FakeDSQLProvider(conn))
    return conn


@pytest.fixture
def provider(fake_db: FakeDSQL) -> FakeDSQLProvider:
    return FakeDSQLProvider(fake_db)


@pytest.fixture
def tx(fake_db: FakeDSQL):
    """Run a work function inside ``galaxy_common.db.transaction`` against
    the fake connection (the provider seam wired)."""
    from galaxy_common.db import transaction

    def run(work: Any) -> Any:
        return transaction(work, provider=FakeDSQLProvider(fake_db))

    return run


@pytest.fixture
def as_caller(monkeypatch: pytest.MonkeyPatch) -> Any:
    """Inject a verified caller, bypassing JWT (the auth wiring is proven in
    py-common's test_auth/test_handler; here we test handler logic)."""

    def _set(caller: Caller | None) -> None:
        def fake_authenticate(event: Any, config: Any) -> Caller | None:
            if caller is not None:
                from galaxy_common import auth as auth_module

                auth_module._current_caller.set(caller)
            return caller

        monkeypatch.setattr("galaxy_common.handler.authenticate", fake_authenticate)

    return _set


@pytest.fixture
def vp() -> FakePolicyClient:
    """The policy client seam (ALLOW by default; script DENY/raise per
    test)."""
    os.environ.setdefault("GALAXY_VP_POLICY_STORE_ID", "store-test")
    client = FakePolicyClient()
    deps.set_vp_client(client)
    return client


@pytest.fixture
def idempotency(monkeypatch: pytest.MonkeyPatch) -> str:
    """The moto-backed shared idempotency table (the gateway's table — the
    delivered conftest pattern: ``AWS_DEFAULT_REGION`` pinned so the
    persistence layer's client binds to the same region the table was
    created in)."""
    from galaxy_common.testing import create_idempotency_table
    from moto import mock_aws

    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-2")
    with mock_aws():
        table = create_idempotency_table()
        monkeypatch.setenv("IDEMPOTENCY_TABLE_NAME", table)
        yield table

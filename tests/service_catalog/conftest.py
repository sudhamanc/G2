"""Fixtures: a real PostgreSQL cluster + the service-catalog API over it."""

from __future__ import annotations

import sys
from collections.abc import Iterator
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

import sc_harness as h  # noqa: E402


@pytest.fixture(scope="session")
def pg_cluster() -> Iterator[h.Cluster]:
    if not h.pg_available():
        pytest.skip("PostgreSQL (initdb/pg_ctl) not installed")
    cluster = h.Cluster()
    yield cluster
    cluster.stop()


@pytest.fixture
def api(pg_cluster: h.Cluster, monkeypatch: pytest.MonkeyPatch) -> Iterator[h.Api]:
    """The real router + services + repository SQL over Postgres, moto idempotency."""
    import boto3
    from moto import mock_aws

    from service_catalog import deps

    pg_cluster.reset()
    h.hooks.clear()
    h.statements.clear()
    h.force_conflict.clear()
    h.commit_conflict[0] = False
    monkeypatch.setenv("IDEMPOTENCY_TABLE_NAME", "galaxy-idempotency-sc")
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-2")
    monkeypatch.setenv("GALAXY_OCC_BASE_DELAY_MS", "1")
    monkeypatch.setenv("GALAXY_OCC_MAX_DELAY_MS", "5")
    deps.reset()
    with mock_aws():
        boto3.client("dynamodb", region_name="us-east-2").create_table(
            TableName="galaxy-idempotency-sc",
            KeySchema=[{"AttributeName": "id", "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": "id", "AttributeType": "S"}],
            BillingMode="PAY_PER_REQUEST",
        )
        yield h.Api(pg_cluster, monkeypatch)
    deps.reset()

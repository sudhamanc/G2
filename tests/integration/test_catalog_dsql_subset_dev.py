"""DSQL-subset cloud check (task 10.5) for add-catalog-effective-dates-and-promotion.

Local Postgres accepts more SQL than Aurora DSQL, so the migration statements
this change adds are verified locally (``test_product_catalog_migrations.py`` /
``test_service_catalog_migrations.py`` apply them through the scripted
``FakeExecutor`` + SQL-parse checks) — but the **cloud run against the dev DSQL
cluster is the source of truth** for the DSQL subset (design › Test design
hooks › DSQL subset check; › Migration Plan).

This suite exercises, against a **scratch table** on the dev DSQL cluster (so it
never collides with the task-12.1 deploy, which applies the real migrations
through the ``schema_migrations`` ledger), exactly the statement shapes the
change adds:

- ``ALTER TABLE ... ADD COLUMN ... DEFAULT`` (the nullable-with-default
  ``environment`` backfill — DSQL cannot ``SET NOT NULL``);
- ``ALTER TABLE ... ADD CONSTRAINT ... NOT VALID CHECK (...)``;
- ``ALTER TABLE ASYNC ... VALIDATE CONSTRAINT ...`` (the job the migration
  runner must wait for — see the runner-behaviour note in the test report);
- ``CREATE UNIQUE INDEX ASYNC ...`` (the widened family/env/version uniqueness);
- ``ALTER TABLE ... DROP CONSTRAINT ...``;
- the rule-head **copy-swap**: ``CREATE TABLE v2`` / ``INSERT ... SELECT`` /
  ``DROP TABLE`` / ``ALTER TABLE ... RENAME TO`` (DSQL cannot ``ADD PRIMARY
  KEY``);
- and that the widened constraints **accept the old dev-only traffic unchanged**
  (a ``dev`` row inserts cleanly under the new unique index + CHECK).

Marked ``@pytest.mark.cloud`` — it skips unless ``GALAXY_RUN_CLOUD_TESTS=1``::

    GALAXY_RUN_CLOUD_TESTS=1 AWS_PROFILE=aws-toolkit AWS_REGION=us-east-2 \
        uv run pytest tests/integration/test_catalog_dsql_subset_dev.py -q

PREREQUISITES / BLOCKERS (recorded in factory/test-report.md):
- valid ``aws-toolkit`` credentials (``aws login --profile aws-toolkit``) — the
  session expired at authoring time, so this suite was written but NOT run;
- the caller's IAM principal must hold ``dsql:DbConnect`` on the dev cluster;
- coordinate with the task-12.1 deploy: the scratch table is dropped in teardown
  and never touches the real ``product_specification`` /
  ``service_catalog_rule_head`` tables, so it is safe to run before OR after the
  deploy.
"""

from __future__ import annotations

import json
import os
import time
import uuid
from pathlib import Path
from typing import Any

import pytest
from galaxy_common.db import DbConfig, DsqlConnectionProvider

ROOT = Path(__file__).resolve().parents[2]
OUTPUTS_FILE = ROOT / "infra" / "cdk-outputs.dev.json"

pytestmark = pytest.mark.cloud


def _dsql_endpoint() -> str:
    if not OUTPUTS_FILE.exists():
        pytest.skip(f"{OUTPUTS_FILE} not found — deploy Galaxy-dev-Foundation first")
    outputs = json.loads(OUTPUTS_FILE.read_text(encoding="utf-8"))
    endpoint = outputs.get("Galaxy-dev-Foundation", {}).get("DsqlClusterEndpoint")
    if not endpoint:
        pytest.skip("Galaxy-dev-Foundation DsqlClusterEndpoint not in cdk-outputs.dev.json")
    return str(endpoint)


def _provider() -> DsqlConnectionProvider:
    return DsqlConnectionProvider(
        DbConfig(
            host=_dsql_endpoint(),
            region=os.environ.get("AWS_REGION", "us-east-2"),
            user=os.environ.get("GALAXY_DSQL_USER", "galaxy"),
            application_name="galaxy-dsql-subset-check",
        )
    )


def _rows_of(result: Any) -> list[tuple[Any, ...]]:
    fetchall = getattr(result, "fetchall", None)
    if callable(fetchall):
        return [tuple(row) for row in fetchall()]
    if result is None:
        return []
    return [tuple(row) for row in result]


def _wait_for_jobs(conn: Any, result: Any, *, max_wait_s: float = 300.0) -> None:
    """Wait for the async job(s) an ASYNC DDL statement returned (the migration
    runner's CREATE-INDEX wait; VALIDATE CONSTRAINT jobs are awaited the same
    way — see the test-report runner-behaviour note)."""
    job_ids = [str(r[0]) for r in _rows_of(result) if r and r[0] is not None]
    if job_ids:
        for job_id in job_ids:
            conn.execute("SELECT sys.wait_for_job(%s)", (job_id,))
        return
    # No job id surfaced: poll sys.jobs until none is in progress (bounded).
    waited = 0.0
    while waited < max_wait_s:
        rows = _rows_of(
            conn.execute(
                "SELECT job_id FROM sys.jobs WHERE status IN ('submitted', 'processing')"
            )
        )
        if not rows:
            return
        time.sleep(1.0)
        waited += 1.0
    raise RuntimeError(f"async DDL jobs still in progress after {max_wait_s}s")


def _ddl(conn: Any, sql: str) -> None:
    """One DDL statement in its own transaction (DSQL rule 9), waiting for any
    async job it returns."""
    with conn.transaction():
        result = conn.execute(sql)
        _wait_for_jobs(conn, result)


@pytest.fixture(scope="module")
def conn() -> Any:
    provider = _provider()
    connection = provider.connect()
    yield connection
    provider.invalidate(connection)


def test_dsql_subset_add_column_not_valid_validate(conn: Any) -> None:
    """ADD COLUMN (nullable + DEFAULT backfill) → ADD CONSTRAINT NOT VALID →
    ALTER TABLE ASYNC VALIDATE CONSTRAINT, then a dev row satisfies the CHECK
    and a bad value is refused (the widened constraint accepts old dev-only
    traffic unchanged)."""
    table = f"subset_check_{uuid.uuid4().hex[:8]}"
    try:
        _ddl(
            conn,
            f"CREATE TABLE {table} ("
            "  id uuid NOT NULL DEFAULT gen_random_uuid(),"
            "  family_key text NOT NULL,"
            "  version_number integer NOT NULL,"
            "  lifecycle_status text NOT NULL DEFAULT 'draft',"
            "    CHECK (lifecycle_status IN ('draft', 'test', 'active', 'retired')),"
            f"  PRIMARY KEY (id))",
        )
        # 1. ADD COLUMN nullable with a DEFAULT (DSQL cannot SET NOT NULL).
        _ddl(conn, f"ALTER TABLE {table} ADD COLUMN environment text DEFAULT 'dev'")
        # 2. ADD CONSTRAINT ... NOT VALID (does not validate existing rows).
        _ddl(
            conn,
            f"ALTER TABLE {table} ADD CONSTRAINT ck_{table}_env NOT VALID "
            "CHECK (environment IS NOT NULL AND environment IN ('dev', 'test', 'prod'))",
        )
        # 3. ALTER TABLE ASYNC VALIDATE CONSTRAINT (the job the runner awaits).
        _ddl(conn, f"ALTER TABLE ASYNC {table} VALIDATE CONSTRAINT ck_{table}_env")
        # 4. The widened constraint accepts the old dev-only traffic: a dev row
        #    inserts cleanly (the DEFAULT backfills environment='dev').
        with conn.transaction():
            conn.execute(
                f"INSERT INTO {table} (family_key, version_number) VALUES (%s, %s)",
                (f"fam-{table}", 1),
            )
        # 5. A value outside the enum is refused by the now-validated CHECK.
        with conn.transaction(), pytest.raises(Exception):
            conn.execute(
                f"INSERT INTO {table} (family_key, version_number, environment) "
                "VALUES (%s, %s, %s)",
                (f"fam-{table}", 2, "staging"),
            )
    finally:
        with conn.transaction():
            conn.execute(f"DROP TABLE {table}")


def test_dsql_subset_unique_index_async_and_drop_constraint(conn: Any) -> None:
    """CREATE UNIQUE INDEX ASYNC (the widened family/env/version uniqueness)
    enforces uniqueness, and DROP CONSTRAINT removes the old constraint."""
    table = f"subset_uq_{uuid.uuid4().hex[:8]}"
    try:
        _ddl(
            conn,
            f"CREATE TABLE {table} ("
            "  id uuid NOT NULL DEFAULT gen_random_uuid(),"
            "  family_key text NOT NULL,"
            "  environment text NOT NULL DEFAULT 'dev',"
            "  version_number integer NOT NULL,"
            f"  CONSTRAINT uq_{table}_old UNIQUE (family_key, version_number),"
            f"  PRIMARY KEY (id))",
        )
        # The widened unique index lands FIRST (uniqueness never unguarded).
        _ddl(
            conn,
            f"CREATE UNIQUE INDEX ASYNC uq_{table}_fenv "
            f"ON {table} (family_key, environment, version_number)",
        )
        # The old narrower constraint is dropped (equivalent while every row is
        # dev — the design's re-key order).
        _ddl(conn, f"ALTER TABLE {table} DROP CONSTRAINT uq_{table}_old")
        # The widened index enforces (family, env, version) uniqueness.
        with conn.transaction():
            conn.execute(
                f"INSERT INTO {table} (family_key, environment, version_number) "
                "VALUES (%s, %s, %s)",
                (f"fam-{table}", "dev", 1),
            )
        with conn.transaction(), pytest.raises(Exception):
            conn.execute(
                f"INSERT INTO {table} (family_key, environment, version_number) "
                "VALUES (%s, %s, %s)",
                (f"fam-{table}", "dev", 1),
            )
    finally:
        with conn.transaction():
            conn.execute(f"DROP TABLE {table}")


def test_dsql_subset_rule_head_copy_swap(conn: Any) -> None:
    """The rule-head re-key copy-swap: CREATE TABLE v2 (widened PK) →
    INSERT ... SELECT backfill → DROP TABLE old → RENAME TO (DSQL cannot ADD
    PRIMARY KEY). The renamed table carries the widened key and the backfilled
    guard state intact."""
    old = f"subset_head_{uuid.uuid4().hex[:8]}"
    new = f"{old}_v2"
    try:
        _ddl(
            conn,
            f"CREATE TABLE {old} ("
            "  product_spec_id text NOT NULL,"
            "  active_rule_id uuid,"
            "  row_version integer NOT NULL DEFAULT 0,"
            "  updated_at timestamptz NOT NULL DEFAULT now(),"
            f"  PRIMARY KEY (product_spec_id))",
        )
        with conn.transaction():
            conn.execute(
                f"INSERT INTO {old} (product_spec_id, active_rule_id, row_version) "
                "VALUES (%s, %s, %s)",
                (f"ps-{old}", str(uuid.uuid4()), 3),
            )
        # v2 with the widened PK (product_spec_id, environment).
        _ddl(
            conn,
            f"CREATE TABLE {new} ("
            "  product_spec_id text NOT NULL,"
            "  environment text NOT NULL DEFAULT 'dev',"
            "    CHECK (environment IN ('dev', 'test', 'prod')),"
            "  active_rule_id uuid,"
            "  row_version integer NOT NULL DEFAULT 0,"
            "  updated_at timestamptz NOT NULL DEFAULT now(),"
            f"  PRIMARY KEY (product_spec_id, environment))",
        )
        # Backfill every live head row as environment 'dev', preserving guard state.
        with conn.transaction():
            conn.execute(
                f"INSERT INTO {new} (product_spec_id, environment, active_rule_id, row_version, updated_at) "
                f"SELECT product_spec_id, 'dev', active_rule_id, row_version, updated_at FROM {old}"
            )
        _ddl(conn, f"DROP TABLE {old}")
        _ddl(conn, f"ALTER TABLE {new} RENAME TO {old}")
        # The renamed table carries the widened key: the backfilled dev row is
        # intact (guard state preserved) and a second environment is allowed.
        with conn.transaction():
            rows = _rows_of(
                conn.execute(
                    f"SELECT product_spec_id, environment, row_version FROM {old}"
                )
            )
        assert len(rows) == 1, "the backfilled head row survived the swap"
        assert rows[0][1] == "dev", "backfilled as environment 'dev'"
        assert rows[0][2] == 3, "guard state (row_version) preserved exactly"
        with conn.transaction():
            conn.execute(
                f"INSERT INTO {old} (product_spec_id, environment) VALUES (%s, %s)",
                (f"ps-{old}", "test"),
            )
    finally:
        with conn.transaction():
            conn.execute(f"DROP TABLE {old}")
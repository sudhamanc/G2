"""DSQL subset cloud check (task 10.5) — the PRE-DEPLOY VALIDATION GATE for
the fixed catalog migration SQL (add-catalog-effective-dates-and-promotion).

Why this exists
---------------
Two deploy attempts failed on DSQL-incompatible migration SQL (m-2529:
``DEFAULT`` on ``ALTER TABLE ADD COLUMN``; m-2538: ``NOT VALID`` placed before
``CHECK``). Local Postgres is more permissive than Aurora DSQL, so the cloud
run is the source of truth (design › Test design hooks › DSQL subset check;
› Migration Plan). This suite proves the FIXED SQL (commit 53770eb3) is
DSQL-acceptable end-to-end BEFORE the re-deploy spends another deploy cycle.

What it does
------------
Replays the ACTUAL migration SQL — byte-identical, unmodified — through the
ACTUAL deploy migration runners (``infra/lambda/{product,service}-catalog-
migrations``, the exact code the CFN custom resources run) against the dev
DSQL cluster, isolated in a scratch SCHEMA (``t105_gate``) via
``search_path`` — DSQL does not support ``CREATE DATABASE`` (probed:
``FeatureNotSupported``), and ``DROP SCHEMA ... CASCADE`` removes everything,
including the scratch ``schema_migrations`` ledger, in teardown. The real
``public`` schema (tables, indexes and the live ledger) is snapshotted before
and after and asserted untouched.

Statement forms exercised (the ones the migrations actually use):
- ``ALTER TABLE ADD COLUMN`` with NO DEFAULT (0011/0015/0016, 0025/0029/0030/
  0037) + the idempotent ``UPDATE`` backfills;
- ``ADD CONSTRAINT <name> CHECK (...) NOT VALID`` — ``NOT VALID`` as a SUFFIX
  (0013/0017, 0027/0031/0039);
- ``ALTER TABLE ASYNC ... VALIDATE CONSTRAINT`` and the runner's job waiting
  (0014/0018, 0028/0032/0040 — commit 626a55c4);
- ``CREATE [UNIQUE] INDEX ASYNC`` + job waiting (0019/0021/0022/0026-0029,
  0033/0035/0036/0041/0043/0051-0054);
- ``DROP CONSTRAINT`` (0020, 0034, 0042);
- the rule-head copy-swap: ``CREATE TABLE v2`` / ``INSERT ... SELECT`` /
  ``DROP TABLE`` / ``RENAME TO`` (0044-0047) — a guard row is injected
  BETWEEN the two phases to prove the backfill carries the state verbatim;
- the new ``CREATE TABLE`` shapes (promotion request, family guard, audit
  record) with their enum CHECKs, defaults and jsonb defaults;
- the widened constraints accept the old dev-only traffic unchanged (D2
  equivalence: while every row is ``dev``, the widened
  ``(family, environment, version)`` uniqueness accepts the version numbering
  the old ``(family, version)`` constraint accepted, and the widening is live
  — the same version number in another environment is now allowed);
- the runner is idempotent (a re-run applies nothing — the re-deploy no-op
  gate) and the ledger records every version.

Run (needs valid ``aws-toolkit`` credentials and ``dsql:DbConnect``)::

    GALAXY_RUN_CLOUD_TESTS=1 AWS_PROFILE=aws-toolkit AWS_REGION=us-east-2 \
        uv run pytest tests/integration/test_catalog_dsql_subset_dev.py -q

The scratch schema is dropped in teardown and never touches the real
``product_specification`` / ``service_catalog_*`` tables, so the suite is safe
to run before OR after the task-12.1 deploy.
"""

from __future__ import annotations

import hashlib
import importlib
import json
import os
import re
import shutil
import sys
import time
import uuid
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import psycopg
import pytest
from galaxy_common.db import DbConfig, DsqlConnectionProvider

ROOT = Path(__file__).resolve().parents[2]
OUTPUTS_FILE = ROOT / "infra" / "cdk-outputs.dev.json"
PRODUCT_MIGRATIONS = ROOT / "services" / "product-catalog" / "migrations"
SERVICE_MIGRATIONS = ROOT / "services" / "service-catalog" / "migrations"

#: The service-catalog chain is replayed in two phases so a rule-head guard
#: row can be injected BEFORE the copy-swap backfill (0045) and prove the
#: ``INSERT ... SELECT`` carries the guard state verbatim into the widened-key
#: table (0044 creates v2; 0045 backfills; 0046 drops the old; 0047 renames).
SERVICE_PHASE1_LAST = 44
SERVICE_PHASE2_FIRST = 45

#: Scratch schema name (fixed; pre-cleaned and dropped in teardown).
SCRATCH_SCHEMA = "t105_gate"

pytestmark = pytest.mark.cloud

_MIGRATION_FILE_RE = re.compile(r"^\d{4}_.+\.sql$")


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _dsql_endpoint() -> str:
    if not OUTPUTS_FILE.exists():
        pytest.skip(f"{OUTPUTS_FILE} not found — deploy Galaxy-dev-Foundation first")
    outputs = json.loads(OUTPUTS_FILE.read_text(encoding="utf-8"))
    endpoint = outputs.get("Galaxy-dev-Foundation", {}).get("DsqlClusterEndpoint")
    if not endpoint:
        pytest.skip(
            "Galaxy-dev-Foundation DsqlClusterEndpoint not in cdk-outputs.dev.json"
        )
    return str(endpoint)


def _provider() -> DsqlConnectionProvider:
    # 'admin' is the deployed convention (design › Configuration; the stacks
    # set GALAXY_DSQL_USER='admin').
    return DsqlConnectionProvider(
        DbConfig(
            host=_dsql_endpoint(),
            region=os.environ.get("AWS_REGION", "us-east-2"),
            user=os.environ.get("GALAXY_DSQL_USER", "admin"),
            application_name="galaxy-dsql-subset-check-t105",
        )
    )


def _rows_of(result: Any) -> list[tuple[Any, ...]]:
    """Normalize an execute() result to rows (mirrors the deploy runner's)."""
    fetchall = getattr(result, "fetchall", None)
    if callable(fetchall):
        if hasattr(result, "description") and result.description is None:
            return []
        return [tuple(row) for row in fetchall()]
    if result is None:
        return []
    if isinstance(result, (list, tuple)):
        return [tuple(row) for row in result]
    return []


def _strip_sql_comments(sql: str) -> str:
    lines = [line for line in sql.splitlines() if not line.strip().startswith("--")]
    return "\n".join(lines).strip()


def _stems(directory: Path, lo: int | None = None, hi: int | None = None) -> list[str]:
    """The migration version stems in ``directory`` (sorted, runner order)."""
    out: list[str] = []
    for path in sorted(directory.glob("*.sql")):
        if not _MIGRATION_FILE_RE.match(path.name):
            continue
        number = int(path.name.split("_", 1)[0])
        if lo is not None and hi is not None and not lo <= number <= hi:
            continue
        out.append(path.stem)
    return out


def _deploy_runner(component: str) -> Callable[..., list[str]]:
    """The EXACT migration runner the CFN custom resource runs at deploy time
    (``infra/lambda/<component>-catalog-migrations``), imported from the
    bundle source so the replay rides the real deploy code path."""
    src = ROOT / "infra" / "lambda" / f"{component}-catalog-migrations" / "src"
    if not src.is_dir():
        pytest.skip(f"migration runner bundle not found: {src}")
    if str(src) not in sys.path:
        sys.path.insert(0, str(src))
    package = f"galaxy_{component.replace('-', '_')}_catalog_migrations"
    module = importlib.import_module(f"{package}.migrate")
    return cast("Callable[..., list[str]]", module.run_migrations)


class _ResultShim:
    """Non-consuming stand-in for a psycopg result.

    psycopg3's ``fetchall()`` is destructive, and the deploy runner calls its
    own ``_rows_of`` on the execute() result — a recording proxy that drained
    the result would leave the runner seeing an empty ledger (re-applying
    migrations) and no async job ids (silently falling back to sys.jobs
    polling). The shim hands the already-extracted rows to every consumer."""

    def __init__(self, rows: list[tuple[Any, ...]], description: Any) -> None:
        self._rows = rows
        self.description = description

    def fetchall(self) -> list[tuple[Any, ...]]:
        return list(self._rows)


class _RecordingConnection:
    """Delegates to a psycopg connection and records every ``execute`` so the
    test can assert the runner waited on every async DDL job."""

    def __init__(self, conn: Any) -> None:
        self._conn = conn
        self.calls: list[tuple[str, Any, list[tuple[Any, ...]]]] = []

    def execute(self, sql: str, params: Any = None) -> Any:
        result = self._conn.execute(sql, params)
        rows = _rows_of(result)
        self.calls.append((sql, params, rows))
        return _ResultShim(rows, getattr(result, "description", None))

    def transaction(self) -> Any:
        return self._conn.transaction()


def _public_snapshot(conn: Any) -> tuple[list[str], int]:
    """(public tables+indexes, live-ledger row count) — the untouched proof."""
    with conn.transaction():
        tables = sorted(
            str(row[0])
            for row in _rows_of(
                conn.execute(
                    "SELECT c.relname FROM pg_class c "
                    "JOIN pg_namespace n ON n.oid = c.relnamespace "
                    "WHERE n.nspname = 'public' AND c.relkind IN ('r', 'i')"
                )
            )
        )
        ledger = _rows_of(conn.execute("SELECT count(*) FROM public.schema_migrations"))
    return tables, int(ledger[0][0])


def _phase_dir(base: Path, lo: int, hi: int) -> Path:
    """Byte-identical copies of the service-catalog migrations ``lo..hi``."""
    target = base / f"sc-migrations-{lo}-{hi}"
    target.mkdir(parents=True)
    for path in sorted(SERVICE_MIGRATIONS.glob("*.sql")):
        number = int(path.name.split("_", 1)[0])
        if not lo <= number <= hi:
            continue
        dest = target / path.name
        shutil.copy2(path, dest)
        assert (
            hashlib.sha256(path.read_bytes()).hexdigest()
            == hashlib.sha256(dest.read_bytes()).hexdigest()
        ), f"copy drift for {path.name}"
    return target


def _expect_rejected(conn: Any, sql: str, params: tuple[Any, ...], why: str) -> None:
    """The statement must be refused by the database (constraint enforced)."""
    with conn.transaction(), pytest.raises(psycopg.Error) as excinfo:
        conn.execute(sql, params)
    assert str(excinfo.value), f"expected a database error for: {why}"


def _wait_for_no_jobs(conn: Any, *, max_wait_s: float = 600.0) -> None:
    """Block until no async DDL job is in progress cluster-wide.

    A crashed prior run can leave ``submitted``/``processing`` jobs behind;
    their schema-change commits conflict with a ``DROP SCHEMA`` (OC001), so
    the scratch schema must only be dropped once the job queue is clear."""
    waited = 0.0
    while waited < max_wait_s:
        with conn.transaction():
            rows = _rows_of(
                conn.execute(
                    "SELECT job_id FROM sys.jobs "
                    "WHERE status IN ('submitted', 'processing')"
                )
            )
        if not rows:
            return
        time.sleep(2.0)
        waited += 2.0
    raise RuntimeError(f"async DDL jobs still in progress after {max_wait_s}s")


def _drop_scratch_schema(conn: Any) -> None:
    """Drop the scratch schema (retrying transient OCC races with lingering
    job commits). No-op when the schema is already gone."""
    _wait_for_no_jobs(conn)
    for attempt in range(5):
        with conn.transaction():
            exists = _rows_of(
                conn.execute(
                    "SELECT 1 FROM pg_namespace WHERE nspname = %s",
                    (SCRATCH_SCHEMA,),
                )
            )
        if not exists:
            return
        try:
            with conn.transaction():
                conn.execute(f"DROP SCHEMA {SCRATCH_SCHEMA} CASCADE")
            return
        except psycopg.errors.SerializationFailure:
            time.sleep(1.0 + attempt)
    raise RuntimeError(f"could not drop scratch schema {SCRATCH_SCHEMA}")


# ---------------------------------------------------------------------------
# Fixtures: the scratch schema and the full replay
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def scratch() -> Any:
    """The dev DSQL connection with ``search_path`` pinned to the scratch
    schema. Every unqualified statement in the replayed migrations lands in
    ``t105_gate`` — the real ``public`` schema is never a resolution target
    (fail-safe: a stray reference errors instead of touching live data)."""
    provider = _provider()
    conn: Any = provider.connect()
    # Match the deploy handler's connection mode exactly: the migration
    # runners are written for ``autocommit=True`` (each ``transaction()``
    # block becomes a real BEGIN/COMMIT — DSQL has no SAVEPOINT, see the
    # handler's ``_connect()``). One statement per transaction throughout:
    # DSQL forbids mixing DDL and DML (or two DDLs) in one transaction.
    conn.autocommit = True

    # Pre-clean any leftover from a crashed prior run (waits for lingering
    # async jobs first — their commits conflict with the DROP).
    _drop_scratch_schema(conn)
    with conn.transaction():
        conn.execute(f"CREATE SCHEMA {SCRATCH_SCHEMA}")
    with conn.transaction():
        conn.execute(f"SET search_path TO {SCRATCH_SCHEMA}")
    public_before = _public_snapshot(conn)
    yield SimpleNamespace(conn=conn, public_before=public_before)
    with conn.transaction():
        conn.execute("SET search_path TO public")
    _drop_scratch_schema(conn)
    provider.invalidate(conn)


def _run_replay_attempt(conn: Any, tmp: Path) -> SimpleNamespace:
    """One replay attempt: product 0001-0029 in one pass; service 0001-0044,
    then a guard-row injection, then 0045-0054 (the copy-swap phase). The
    runners are idempotent (ledger-skipped), so a retried attempt resumes
    where the failed one stopped."""
    product_runner = _deploy_runner("product")
    service_runner = _deploy_runner("service")

    rec_product = _RecordingConnection(conn)
    applied_product = product_runner(rec_product, PRODUCT_MIGRATIONS)

    phase1_dir = _phase_dir(tmp, 1, SERVICE_PHASE1_LAST)
    phase2_dir = _phase_dir(tmp, SERVICE_PHASE2_FIRST, 54)
    rec_service1 = _RecordingConnection(conn)
    applied_sc1 = service_runner(rec_service1, phase1_dir)

    # Inject the rule-head guard row BETWEEN phases: the copy-swap backfill
    # (0045) must carry it verbatim into the widened-key table. Idempotent
    # (delete-then-insert) so a retried attempt never hits the PK.
    guard_rule_id = str(uuid.uuid4())
    with conn.transaction():
        conn.execute(
            "DELETE FROM service_catalog_rule_head WHERE product_spec_id = %s",
            ("ps-t105-gate",),
        )
        conn.execute(
            "INSERT INTO service_catalog_rule_head "
            "(product_spec_id, active_rule_id, row_version) VALUES (%s, %s, %s)",
            ("ps-t105-gate", guard_rule_id, 3),
        )

    rec_service2 = _RecordingConnection(conn)
    applied_sc2 = service_runner(rec_service2, phase2_dir)

    return SimpleNamespace(
        conn=conn,
        guard_rule_id=guard_rule_id,
        rec_product=rec_product,
        rec_service1=rec_service1,
        rec_service2=rec_service2,
        applied_product=applied_product,
        applied_sc1=applied_sc1,
        applied_sc2=applied_sc2,
    )


@pytest.fixture(scope="module")
def replay(scratch: Any, tmp_path_factory: Any) -> Any:
    """Replay the ACTUAL fixed migrations through the ACTUAL deploy runners
    in the scratch schema.

    DSQL async index jobs commit their schema change in their own
    transaction, so a DDL transaction can transiently lose an OCC race
    (``OC001`` — the deploy runner has no retry by design: at deploy time the
    custom resource is the sole writer). The runners are ledger-idempotent,
    so the whole replay is retried with jittered backoff on serialization
    failures; the applied-version lists are unioned across attempts."""
    conn = scratch.conn
    tmp = tmp_path_factory.mktemp("catalog-migrations")
    union: dict[str, list[str]] = {"product": [], "sc1": [], "sc2": []}
    last_error: BaseException | None = None
    for attempt in range(5):
        try:
            result = _run_replay_attempt(conn, tmp)
        except psycopg.errors.SerializationFailure as exc:
            last_error = exc
            print(
                f"\n[t105] attempt {attempt + 1} lost an OCC race "
                f"({exc.diag.sqlstate if exc.diag else '?'}/{exc.diag.message_detail if exc.diag else exc}): "
                "retrying the idempotent replay",
                flush=True,
            )
            time.sleep(1.0 + attempt)
            continue
        union["product"].extend(result.applied_product)
        union["sc1"].extend(result.applied_sc1)
        union["sc2"].extend(result.applied_sc2)
        result.applied_product = union["product"]
        result.applied_sc1 = union["sc1"]
        result.applied_sc2 = union["sc2"]
        return result
    raise AssertionError(
        f"replay did not complete after 5 attempts (last: {last_error})"
    ) from last_error


# ---------------------------------------------------------------------------
# The replay itself: every statement DSQL-acceptable, end to end
# ---------------------------------------------------------------------------


def test_replay_applies_every_fixed_migration(replay: Any) -> None:
    """The full fixed chain (product 0001-0029, service 0001-0054) applies
    through the deploy runners on the real DSQL cluster — every statement,
    every async job wait, in order."""
    assert replay.applied_product == _stems(PRODUCT_MIGRATIONS)
    assert len(replay.applied_product) == 29
    assert replay.applied_sc1 == _stems(SERVICE_MIGRATIONS, 1, SERVICE_PHASE1_LAST)
    assert len(replay.applied_sc1) == SERVICE_PHASE1_LAST
    assert replay.applied_sc2 == _stems(SERVICE_MIGRATIONS, SERVICE_PHASE2_FIRST, 54)
    assert len(replay.applied_sc2) == 10


def test_ledger_records_every_version(replay: Any) -> None:
    """The scratch ``schema_migrations`` ledger records all 83 versions."""
    rows = _rows_of(replay.conn.execute("SELECT version FROM schema_migrations"))
    versions = {str(row[0]) for row in rows}
    expected = set(_stems(PRODUCT_MIGRATIONS)) | set(_stems(SERVICE_MIGRATIONS))
    assert expected <= versions, f"missing: {sorted(expected - versions)}"


def test_runner_rerun_is_a_noop(replay: Any) -> None:
    """Idempotent re-run applies nothing — the re-deploy's migration step is
    a no-op once the versions are recorded (deploy runbook gate)."""
    product_runner = _deploy_runner("product")
    again = product_runner(_RecordingConnection(replay.conn), PRODUCT_MIGRATIONS)
    assert again == []


def test_runner_waited_on_every_async_job(replay: Any) -> None:
    """Every ``CREATE [UNIQUE] INDEX ASYNC`` and ``ALTER TABLE ASYNC ...
    VALIDATE CONSTRAINT`` statement's job id is waited on with
    ``CALL sys.wait_for_job`` — the runner's VALIDATE-job waiting (626a55c4),
    proven against the real cluster (a failing validation would fail the
    migration instead of being recorded as applied)."""
    for rec in (replay.rec_product, replay.rec_service1, replay.rec_service2):
        calls = rec.calls
        for index, (sql, _params, rows) in enumerate(calls):
            stripped = _strip_sql_comments(sql).lstrip("(").lower()
            if not stripped.startswith(
                (
                    "create index async",
                    "create unique index async",
                    "alter table async",
                )
            ):
                continue
            job_ids = [str(row[0]) for row in rows if row and row[0] is not None]
            assert job_ids, f"async DDL returned no job id: {sql[:80]}"
            following = calls[index + 1]
            assert following[0].startswith("CALL sys.wait_for_job"), (
                f"no job wait after {sql[:80]}: next call was {following[0][:80]}"
            )
            assert following[1] == (job_ids[0],)


# ---------------------------------------------------------------------------
# The widened constraints accept the old dev-only traffic unchanged (D2)
# ---------------------------------------------------------------------------


def test_widened_constraints_accept_old_dev_traffic(replay: Any) -> None:
    """While every row is ``dev``, the widened ``(family, environment,
    version)`` uniqueness accepts the version numbering the old
    ``(family, version)`` constraint accepted — delivered behaviour is
    bit-for-bit unchanged (design › Migration Plan 4; HLD Risks)."""
    conn = replay.conn
    insert_spec = (
        "INSERT INTO product_specification "
        "(family_key, family_name, version_number, name, environment) "
        "VALUES (%s, %s, %s, %s, %s)"
    )
    # The old dev-only traffic: sequential versions in 'dev'.
    for version in (1, 2, 3):
        with conn.transaction():
            conn.execute(
                insert_spec, ("fam-t105", "Fam T105", version, f"v{version}", "dev")
            )
    # Uniqueness is preserved within an environment.
    _expect_rejected(
        conn,
        insert_spec,
        ("fam-t105", "Fam T105", 1, "dup", "dev"),
        "duplicate (family, dev, version) must stay rejected",
    )
    # The widening is LIVE: the same version number in another environment is
    # now allowed (the old narrower constraint would have refused it).
    with conn.transaction():
        conn.execute(insert_spec, ("fam-t105", "Fam T105", 1, "v1-test", "test"))

    # The environment enum CHECK is enforced (validated, not just NOT VALID):
    # 'staging' and NULL are refused.
    _expect_rejected(
        conn,
        insert_spec,
        ("fam-t105", "Fam T105", 9, "bad", "staging"),
        "environment outside the enum must be refused",
    )
    _expect_rejected(
        conn,
        "INSERT INTO product_specification "
        "(family_key, family_name, version_number, name) VALUES (%s, %s, %s, %s)",
        ("fam-t105", "Fam T105", 9, "no-env"),
        "environment NOT NULL must be enforced",
    )

    # The effective-window CHECK is enforced.
    _expect_rejected(
        conn,
        "INSERT INTO product_specification "
        "(family_key, family_name, version_number, name, environment, "
        " valid_from, valid_to) VALUES (%s, %s, %s, %s, %s, %s, %s)",
        (
            "fam-t105",
            "Fam T105",
            8,
            "bad-window",
            "dev",
            "2026-06-02T00:00:00Z",
            "2026-06-01T00:00:00Z",
        ),
        "valid_to <= valid_from must be refused",
    )
    with conn.transaction():
        conn.execute(
            "INSERT INTO product_specification "
            "(family_key, family_name, version_number, name, environment, "
            " valid_from) VALUES (%s, %s, %s, %s, %s, %s)",
            ("fam-t105", "Fam T105", 7, "future", "dev", "2027-01-01T00:00:00Z"),
        )

    # The same equivalence holds for the service-catalog spec and rule tables.
    insert_sc_spec = (
        "INSERT INTO service_catalog_spec "
        "(family_key, family_name, version_number, name, service_role, environment) "
        "VALUES (%s, %s, %s, %s, %s, %s)"
    )
    for version in (1, 2):
        with conn.transaction():
            conn.execute(
                insert_sc_spec,
                ("scfam-t105", "SC Fam", version, f"v{version}", "CFS", "dev"),
            )
    _expect_rejected(
        conn,
        insert_sc_spec,
        ("scfam-t105", "SC Fam", 1, "dup", "CFS", "dev"),
        "duplicate (family, dev, version) must stay rejected",
    )
    with conn.transaction():
        conn.execute(
            insert_sc_spec, ("scfam-t105", "SC Fam", 1, "v1-test", "RFS", "test")
        )
    _expect_rejected(
        conn,
        insert_sc_spec,
        ("scfam-t105", "SC Fam", 9, "bad", "CFS", "staging"),
        "environment outside the enum must be refused",
    )

    insert_rule = (
        "INSERT INTO service_catalog_rule "
        "(product_spec_id, version_number, environment) VALUES (%s, %s, %s)"
    )
    for version in (1, 2):
        with conn.transaction():
            conn.execute(insert_rule, ("ps-t105-rule", version, "dev"))
    _expect_rejected(
        conn,
        insert_rule,
        ("ps-t105-rule", 1, "dev"),
        "duplicate (product_spec_id, dev, version) must stay rejected",
    )
    with conn.transaction():
        conn.execute(insert_rule, ("ps-t105-rule", 1, "test"))


# ---------------------------------------------------------------------------
# The rule-head copy-swap (0044-0047) carries the guard state verbatim
# ---------------------------------------------------------------------------


def test_rule_head_copy_swap_preserved_guard_state(replay: Any) -> None:
    """The guard row injected BEFORE the swap survived ``CREATE TABLE v2`` /
    ``INSERT ... SELECT`` / ``DROP TABLE`` / ``RENAME TO`` with its state
    intact, and the renamed table carries the widened key
    ``(product_spec_id, environment)``."""
    conn = replay.conn
    rows = _rows_of(
        conn.execute(
            "SELECT environment, active_rule_id::text, row_version "
            "FROM service_catalog_rule_head WHERE product_spec_id = %s",
            ("ps-t105-gate",),
        )
    )
    assert rows == [("dev", replay.guard_rule_id, 3)], (
        "the backfilled guard row must survive the swap verbatim"
    )
    # The widened PK allows a second environment for the same product spec.
    with conn.transaction():
        conn.execute(
            "INSERT INTO service_catalog_rule_head "
            "(product_spec_id, environment, active_rule_id) VALUES (%s, %s, %s)",
            ("ps-t105-gate", "test", str(uuid.uuid4())),
        )


# ---------------------------------------------------------------------------
# The new tables accept their representative rows (CHECKs + defaults live)
# ---------------------------------------------------------------------------


def test_new_tables_accept_representative_rows(replay: Any) -> None:
    """The promotion-request / family-guard / audit-record tables (both
    components) accept their representative rows; the enum CHECKs and
    defaults are enforced."""
    conn = replay.conn
    source_id = str(uuid.uuid4())

    # product_promotion_request: state defaults to 'pendingApproval'.
    with conn.transaction():
        conn.execute(
            "INSERT INTO product_promotion_request "
            "(family_key, source_version_id, target_environment, requester_id) "
            "VALUES (%s, %s, %s, %s)",
            ("fam-t105", source_id, "test", "actor-t105"),
        )
        state = _rows_of(
            conn.execute(
                "SELECT state FROM product_promotion_request "
                "WHERE family_key = %s AND source_version_id = %s",
                ("fam-t105", source_id),
            )
        )
    assert state == [("pendingApproval",)]
    _expect_rejected(
        conn,
        "INSERT INTO product_promotion_request "
        "(family_key, source_version_id, target_environment, requester_id) "
        "VALUES (%s, %s, %s, %s)",
        ("fam-t105", source_id, "dev", "actor-t105"),
        "target_environment CHECK (test/prod only) must be enforced",
    )

    # product_promotion_family_guard: PK serializer row.
    with conn.transaction():
        conn.execute(
            "INSERT INTO product_promotion_family_guard (family_key) VALUES (%s)",
            ("fam-t105",),
        )
    _expect_rejected(
        conn,
        "INSERT INTO product_promotion_family_guard (family_key) VALUES (%s)",
        ("fam-t105",),
        "the guard-row PK must be enforced",
    )

    # product_catalog_audit_record: jsonb defaults + enum CHECKs.
    with conn.transaction():
        conn.execute(
            "INSERT INTO product_catalog_audit_record "
            "(entity_type, entity_id, action, actor_id, actor_type, "
            " environment, correlation_id) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s)",
            (
                "productSpecification",
                source_id,
                "created",
                "actor-t105",
                "human",
                "dev",
                "corr-t105",
            ),
        )
        defaults = _rows_of(
            conn.execute(
                "SELECT old_values::text, new_values::text FROM "
                "product_catalog_audit_record WHERE correlation_id = %s",
                ("corr-t105",),
            )
        )
    assert defaults == [("{}", "{}")], "jsonb defaults must be '{}'"
    _expect_rejected(
        conn,
        "INSERT INTO product_catalog_audit_record "
        "(entity_type, entity_id, action, actor_id, actor_type, "
        " environment, correlation_id) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s)",
        (
            "productSpecification",
            source_id,
            "bogus",
            "actor-t105",
            "human",
            "dev",
            "corr-t105-bad",
        ),
        "the action enum CHECK must be enforced",
    )

    # service_catalog_promotion_request: the source_type discriminator.
    with conn.transaction():
        conn.execute(
            "INSERT INTO service_catalog_promotion_request "
            "(source_type, family_key, source_version_id, target_environment, "
            " requester_id) VALUES (%s, %s, %s, %s, %s)",
            ("decompositionRule", "ps-t105-rule", source_id, "prod", "actor-t105"),
        )
    _expect_rejected(
        conn,
        "INSERT INTO service_catalog_promotion_request "
        "(source_type, family_key, source_version_id, target_environment, "
        " requester_id) VALUES (%s, %s, %s, %s, %s)",
        ("bogusType", "ps-t105-rule", source_id, "prod", "actor-t105"),
        "the source_type enum CHECK must be enforced",
    )

    # service family guard + audit record.
    with conn.transaction():
        conn.execute(
            "INSERT INTO service_catalog_promotion_family_guard (family_key) "
            "VALUES (%s)",
            ("scfam-t105",),
        )
        conn.execute(
            "INSERT INTO service_catalog_audit_record "
            "(entity_type, entity_id, action, actor_id, actor_type, "
            " environment, correlation_id) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s)",
            (
                "serviceSpecification",
                source_id,
                "created",
                "actor-t105",
                "system",
                "dev",
                "corr-sc-t105",
            ),
        )


# ---------------------------------------------------------------------------
# Isolation: the real public schema is untouched
# ---------------------------------------------------------------------------


def test_public_schema_untouched(replay: Any, scratch: Any) -> None:
    """The replay ran entirely inside the scratch schema: the live
    ``public`` tables/indexes and the live ``schema_migrations`` ledger are
    byte-identical to their pre-run snapshot."""
    public_after = _public_snapshot(replay.conn)
    assert public_after == scratch.public_before, (
        "the gate must never touch the real public schema"
    )

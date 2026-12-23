"""CloudFormation custom-resource handler for the notifications DSQL migrations
(add-notification-service task 8.1).

This is the ``onEvent`` handler of a CDK ``custom-resources.Provider``: it
receives the CloudFormation lifecycle event and returns ``{ PhysicalResourceId,
Data? }`` (the Provider framework sends the CFN response). On **Create/Update**
it

1. applies the bundled notifications migrations (``notification_rule``,
   ``notification``, ``notification_delivery_attempt``,
   ``deadline_sweep_checkpoint``, ``notification_unresolved_resolution`` +
   their async indexes, and the ``notification_outbox`` table derived from
   py-common's ``OUTBOX_DDL``) to the component's DEDICATED DSQL cluster —
   idempotently (already-applied versions are skipped); and
2. bootstraps the custom ``galaxy`` database role (the TM-7(b) split):
   ``CREATE ROLE galaxy WITH LOGIN``, ``AWS IAM GRANT galaxy TO '<role>'`` for
   every runtime execution-role ARN passed in the ``RuntimeRoleArns`` resource
   property, and the schema/table privileges the runtime handlers need.

Step 2 is what makes the design's IAM split workable: the runtime roles hold
plain ``dsql:DbConnect`` ONLY (design › Security and IAM — TM-7(b): the
migrations custom-resource role is the SOLE holder of ``dsql:DbConnectAdmin``),
and ``dsql:DbConnect`` authenticates a CUSTOM database role — a fresh DSQL
cluster only has the ``admin`` role (the ICA-12 note every other stack carries),
so this custom resource (connected as ``admin``, the sole DbConnectAdmin holder)
creates and maps the role the runtime connects as (``GALAXY_DSQL_USER`` defaults
to ``galaxy`` in py-common). Recorded on the board: the design did not assign
the bootstrap an owner; the migrations CR is the only DbConnectAdmin holder, so
it performs it (its remit is "runs DDL" — CREATE ROLE is DDL).

On **Delete** it is a no-op: the tables and the cluster are removed with the
stack on teardown.

No secret hygiene module is needed here: this Lambda never handles a secret —
it runs DDL and bookkeeping only, and its CFN ``Data`` is a count. Failures are
still re-raised with a generic message (the Provider framework puts the
exception text in the CFN ``Reason``, so no internal detail is echoed).
"""

from __future__ import annotations

import logging
import os
import re
from pathlib import Path
from typing import Any

from .migrate import run_migrations

logger = logging.getLogger()

__all__ = ["lambda_handler"]

#: The bundled migration files (byte-identical copies of
#: ``services/notifications/migrations/``; a unit test proves the parity).
_MIGRATIONS_DIR = Path(__file__).resolve().parent / "sql"

#: The custom database role the runtime handlers connect as (py-common's
#: ``GALAXY_DSQL_USER`` default). Created + IAM-mapped by this handler so the
#: runtime roles can hold plain ``dsql:DbConnect`` (TM-7(b)).
GALAXY_DB_ROLE = "galaxy"

#: The IAM role-ARN shape a ``RuntimeRoleArns`` entry must match (validated
#: before interpolation into the ``AWS IAM GRANT`` statement).
_IAM_ROLE_ARN_RE = re.compile(r"arn:aws:iam::\d+:role/[\w+=,.@/-]+")


def _connect() -> Any:
    """Build the DSQL connection (lazy import; tests never need the runtime)."""
    from aurora_dsql_psycopg import connect

    conn = connect(
        host=os.environ["GALAXY_DSQL_HOST"],
        region=os.environ.get("GALAXY_DSQL_REGION", "us-east-2"),
        # The migrations CR connects as `admin` — the SOLE DbConnectAdmin
        # holder (design › Security and IAM, TM-7(b)); it runs the DDL and the
        # role bootstrap. The runtime functions connect as `galaxy` (plain
        # DbConnect) — see the module docstring.
        user=os.environ.get("GALAXY_DSQL_USER", "admin"),
    )
    # DSQL does not support SAVEPOINT. The connector defaults to
    # ``autocommit=False`` (psycopg3 autobegin), which makes ``conn.transaction()``
    # issue a SAVEPOINT when nested — DSQL rejects it with
    # ``FeatureNotSupported: unsupported transaction statement: SAVEPOINT``.
    # With ``autocommit=True`` each ``transaction()`` block becomes a real
    # BEGIN/COMMIT, which DSQL supports. Verified against the live cluster.
    conn.autocommit = True
    return conn


def _runtime_role_arns(event: dict[str, Any]) -> list[str]:
    """The runtime execution-role ARNs from the ``RuntimeRoleArns`` resource
    property (a comma-separated string; the CDK stack passes the five runtime
    roles — api, event-consumer, sweep, command-consumer, seed).

    Each ARN is validated against the IAM role-ARN shape before it is
    interpolated into the ``AWS IAM GRANT`` statement (the deploy-time value is
    trusted, but the runner never interpolates an unvalidated string — §8.4
    SQL-safety stance applied to DDL)."""
    raw = (event.get("ResourceProperties") or {}).get("RuntimeRoleArns", "")
    arns = [part.strip() for part in str(raw).split(",") if part.strip()]
    validated: list[str] = []
    for arn in arns:
        if not _IAM_ROLE_ARN_RE.fullmatch(arn):
            raise RuntimeError("RuntimeRoleArns contains a malformed IAM role ARN")
        validated.append(arn)
    return validated


def _bootstrap_galaxy_role(conn: Any, runtime_role_arns: list[str]) -> dict[str, Any]:
    """Create + map + privilege the custom ``galaxy`` database role (TM-7(b)).

    Idempotent: ``CREATE ROLE`` tolerates the duplicate-object error (a re-run
    finds the role); ``AWS IAM GRANT`` and the ``GRANT``s are re-issued every
    run (GRANT semantics — a re-grant is a no-op; a failed re-grant is logged
    and tolerated so a re-deploy never fails on an already-present grant — a
    genuine misconfiguration surfaces at the deploy smoke when the runtime
    first connects).
    """
    created = False
    try:
        with conn.transaction():
            conn.execute(f"CREATE ROLE {GALAXY_DB_ROLE} WITH LOGIN")
        created = True
    except Exception as exc:
        # Only the duplicate-object error is tolerated (a re-run finds the
        # role); anything else fails the CR (a role that cannot be created
        # must not pass silently). psycopg always ships (runtime dependency
        # via the connector's extra), so the lazy import cannot fail here.
        from psycopg.errors import DuplicateObject

        if not isinstance(exc, DuplicateObject):
            raise
        logger.info("role %s already exists", GALAXY_DB_ROLE)

    granted: list[str] = []
    for arn in runtime_role_arns:
        try:
            with conn.transaction():
                conn.execute(
                    f"AWS IAM GRANT {GALAXY_DB_ROLE} TO '{arn}'",
                )
            granted.append(arn)
        except Exception:  # noqa: BLE001 — logged, never fatal (re-runs)
            logger.warning(
                "AWS IAM GRANT %s -> %s failed (tolerated on re-run)",
                GALAXY_DB_ROLE,
                arn,
            )

    # No `GRANT USAGE ON SCHEMA public`: the public schema's USAGE is granted
    # to every role implicitly by default (PostgreSQL semantics — and exactly
    # why DSQL rejects an explicit grant on it with FeatureNotSupported
    # "feature not supported on system entity", observed on the live re-deploy).
    # The schema grant is therefore both unsupported and unnecessary; only the
    # table-level privilege grant is needed. DSQL rule 9: ONE DDL statement per
    # transaction — the single GRANT gets its own transaction (bundling DDL is
    # rejected with "multiple ddl statements not supported in a transaction").
    with conn.transaction():
        conn.execute(
            f"GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO {GALAXY_DB_ROLE}"
        )

    return {"roleCreated": created, "iamGrants": len(granted)}


def lambda_handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    """Provider ``onEvent`` handler. Returns ``{ PhysicalResourceId, Data? }``."""
    request_type = event.get("RequestType", "")
    physical_id = event.get("PhysicalResourceId") or ""

    if request_type == "Delete":
        # No-op: the notification_* tables and the galaxy role live in the
        # dedicated cluster (removed on teardown); there is nothing to undo.
        return {"PhysicalResourceId": physical_id or "notifications-migrations"}

    try:
        conn = _connect()
        applied = run_migrations(conn, _MIGRATIONS_DIR)
        bootstrap = _bootstrap_galaxy_role(conn, _runtime_role_arns(event))
    except Exception:
        # Log the full exception (type + message + traceback) to CloudWatch,
        # which is access-controlled; the Provider framework still gets only
        # the generic message in the CFN Reason, so no internal detail is
        # echoed into CloudFormation events.
        logger.exception("migrations failed")
        raise RuntimeError("Migrations failed (see CloudWatch Logs)") from None

    logger.info("migrations applied: %d; role bootstrap: %s", len(applied), bootstrap)
    return {
        "PhysicalResourceId": physical_id or "notifications-migrations",
        "Data": {
            "status": "migrated",
            "applied": len(applied),
            "roleCreated": bootstrap["roleCreated"],
            "iamGrants": bootstrap["iamGrants"],
        },
    }

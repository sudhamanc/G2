"""CloudFormation custom-resource handler for the inventory-sync DSQL migrations.

This is the ``onEvent`` handler of a CDK ``custom-resources.Provider``: it
receives the CloudFormation lifecycle event and returns ``{ PhysicalResourceId,
Data? }`` (the Provider framework sends the CFN response). On **Create/Update**
it applies the bundled inventory-sync migrations (``inventory_update``,
``inventory_projection``, ``inventory_assignment``, ``inventory_fallout`` +
their async indexes, and the ``inventory_sync_outbox`` table derived from
py-common's ``OUTBOX_DDL``) to the shared DSQL cluster — idempotently
(already-applied versions are skipped) — and then **seeds the three inventory
assignments** (product/service → the simulator registry entry, resource →
NULL; ``ON CONFLICT DO NOTHING``, so a re-deploy never wipes an operator's
assignment change). It returns the number of migration versions applied by
this call. On **Delete** it is a no-op: the tables are removed with the DSQL
cluster on teardown.

No secret hygiene module is needed here: this Lambda never handles a secret —
it runs DDL, bookkeeping and the assignment seed only, and its CFN ``Data`` is
a count. Failures are still re-raised with a generic message (the Provider
framework puts the exception text in the CFN ``Reason``, so no internal detail
is echoed).
"""

from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Any

from .migrate import run_migrations
from .seed import seed_assignments

logger = logging.getLogger()

__all__ = ["lambda_handler"]

#: The bundled migration files (byte-identical copies of
#: ``services/inventory-sync/migrations/`` + ``services/inventory-sync/outbox/``;
#: a unit test proves the parity).
_MIGRATIONS_DIR = Path(__file__).resolve().parent / "sql"


def _connect() -> Any:
    """Build the DSQL connection (lazy import; tests never need the runtime)."""
    from aurora_dsql_psycopg import connect

    conn = connect(
        host=os.environ["GALAXY_DSQL_HOST"],
        region=os.environ.get("GALAXY_DSQL_REGION", "us-east-2"),
        # ICA-12: the stacks set GALAXY_DSQL_USER=admin (fresh DSQL clusters
        # only have the `admin` role); this fallback matches.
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


def lambda_handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    """Provider ``onEvent`` handler. Returns ``{ PhysicalResourceId, Data? }``."""
    request_type = event.get("RequestType", "")
    physical_id = event.get("PhysicalResourceId") or ""

    if request_type == "Delete":
        # No-op: the inventory_* tables live in the DSQL cluster (removed on
        # teardown); there is nothing to undo per-resource.
        return {"PhysicalResourceId": physical_id or "migrations"}

    try:
        conn = _connect()
        applied = run_migrations(conn, _MIGRATIONS_DIR)
        seeded = seed_assignments(conn)
    except Exception:
        # Log the full exception (type + message + traceback) to CloudWatch,
        # which is access-controlled; the Provider framework still gets only the
        # generic message in the CFN Reason, so no internal detail is echoed to
        # CloudFormation events.
        logger.exception("migrations failed")
        raise RuntimeError("Migrations failed (see CloudWatch Logs)") from None

    logger.info("migrations applied: %d; assignments seeded: %s", len(applied), seeded)
    return {
        "PhysicalResourceId": physical_id or "migrations",
        "Data": {"status": "migrated", "applied": len(applied), "seeded": seeded},
    }

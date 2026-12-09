"""CloudFormation custom-resource handler for the order-operations seed (task 8.1).

This is the ``onEvent`` handler of a CDK ``custom-resources.Provider``: it
receives the CloudFormation lifecycle event and returns ``{ PhysicalResourceId,
Data? }`` (the Provider framework sends the CFN response). On **Create/Update**
it runs the idempotent seed — the ``orderOperations`` system role row in
``identity_role`` (``is_system = true``) — and returns a small non-secret
status. On **Delete** it is a no-op (the seeded row is removed with the DSQL
cluster on teardown).

The ``orderOperations`` **Cognito group** is created declaratively by the
identity stack (a CDK ``UserPoolGroup``), matching how the identity stack
creates its groups; this custom resource only seeds the DSQL role row, because
that is DML (the migration custom resource runs DDL only). This is the
delivered ``eventOperator`` pattern (add-event-hub task 6.1) applied to the
``orderOperations`` role (add-party-account task 8.1; design › D6).

The seed is idempotent: ``INSERT ... ON CONFLICT (name) DO NOTHING`` makes a
re-deploy a no-op (the deploy re-run gate holds). It never handles a secret, so
no secret-hygiene module is needed; failures are re-raised with a generic
message (the Provider framework puts the exception text in the CFN ``Reason``,
so no internal detail is echoed).
"""

from __future__ import annotations

import logging
import os
from typing import Any

logger = logging.getLogger()

__all__ = ["ORDER_OPERATIONS_ROLE", "lambda_handler"]

#: The system role this seed creates (TMF672 `role`; 1:1 with the Cognito group).
ORDER_OPERATIONS_ROLE = "orderOperations"

#: The role's description (matches the Cognito group description).
ORDER_OPERATIONS_DESCRIPTION = (
    "Galaxy order-operations role (party interaction recording + fallout "
    "operations; add-party-account)"
)

#: Idempotent insert of the system role row. ``identity_role.name`` is UNIQUE,
#: so ``ON CONFLICT (name) DO NOTHING`` makes a re-run a no-op. DSQL supports
#: ``ON CONFLICT`` (PostgreSQL-compatible).
_SEED_ROLE_SQL = (
    "INSERT INTO identity_role (name, description, is_system) "
    "VALUES (%s, %s, %s) "
    "ON CONFLICT (name) DO NOTHING"
)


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
    # DSQL does not support SAVEPOINT; autocommit=True makes each transaction()
    # block a real BEGIN/COMMIT (the migrations runner's verified pattern).
    conn.autocommit = True
    return conn


def seed_role(conn: Any) -> bool:
    """Idempotently insert the ``orderOperations`` role row; return whether inserted.

    ``ON CONFLICT DO NOTHING`` means a re-run inserts nothing; the returned
    flag reflects whether this call created the row (rowcount 1) or found it
    already present (rowcount 0).
    """
    with conn.transaction():
        result = conn.execute(
            _SEED_ROLE_SQL, (ORDER_OPERATIONS_ROLE, ORDER_OPERATIONS_DESCRIPTION, True)
        )
    rowcount = getattr(result, "rowcount", 1)
    return int(rowcount or 0) > 0


def lambda_handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    """Provider ``onEvent`` handler. Returns ``{ PhysicalResourceId, Data? }``."""
    request_type = event.get("RequestType", "")
    physical_id = event.get("PhysicalResourceId") or ""

    if request_type == "Delete":
        # No-op: the seeded row lives in the DSQL cluster (removed on teardown).
        return {"PhysicalResourceId": physical_id or "order-operations-seed"}

    try:
        conn = _connect()
        inserted = seed_role(conn)
    except Exception:
        # Log the full exception (type + message + traceback) to CloudWatch,
        # which is access-controlled; the Provider framework still gets only the
        # generic message in the CFN Reason, so no internal detail is echoed.
        logger.exception("order-operations seed failed")
        raise RuntimeError(
            "Order-operations seed failed (see CloudWatch Logs)"
        ) from None

    logger.info("order-operations seed completed (role inserted: %s)", inserted)
    return {
        "PhysicalResourceId": physical_id or "order-operations-seed",
        "Data": {
            "status": "seeded",
            "role": ORDER_OPERATIONS_ROLE,
            "inserted": inserted,
        },
    }

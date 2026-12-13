"""CloudFormation custom-resource handler for the integration-hub seed.

This is the ``onEvent`` handler of a CDK ``custom-resources.Provider``: it
receives the CloudFormation lifecycle event and returns ``{ PhysicalResourceId,
Data? }`` (the Provider framework sends the CFN response). On **Create/Update**
it runs the idempotent seed — the ``hub_caller`` registry row for the first
http-mode caller (inventory-sync, add-integration-hub task 7.2 remainder / D16)
— and returns a small non-secret status. On **Delete** it is a no-op (the
seeded row is removed with the DSQL cluster on teardown).

The asset is env-driven (one row per function instance), so later callers reuse
it: billing-bridge (add-nrm-simulator-and-billing-bridge) and product-ordering
(add-intake-routing-and-agreement task 7.2 — a **sync-read** caller:
``GALAXY_HUB_CALLER_SYNC_READ=true`` seeds ``mode: http`` with
``callback_url``/``receiver_secret_arn`` NULL, because the agreement read is
synchronous and the hub returns the result in the invoke response).

The seed is an UPSERT (``INSERT ... ON CONFLICT (component) DO UPDATE``), not
the ``DO NOTHING`` of the event-hub seed: ``hub_caller`` is deploy-time
configuration OWNED BY CDK (0005_hub_caller.sql: "Deploy-time configuration,
never runtime data"), and its ``callback_url`` / ``receiver_secret_arn`` come
from the InventorySync stack's outputs (design › §8.1/§8.2, D12 cross-stack
reference). A re-deploy must therefore keep the row in sync with the stack
outputs (e.g. a replaced InventorySync stack gets a new API endpoint), which
``DO NOTHING`` would not do. There is no runtime write path to ``hub_caller``
(the design forbids one — a runtime caller registry would be an unauthenticated
redirect surface), so the upsert never races an operator edit.

The seed never handles a secret VALUE: ``receiver_secret_arn`` is an ARN
(reference only — the hub's delivery code reads the secret at run time), so no
secret-hygiene module is needed; failures are re-raised with a generic message
(the Provider framework puts the exception text in the CFN ``Reason``, so no
internal detail is echoed).
"""

from __future__ import annotations

import logging
import os
from typing import Any

logger = logging.getLogger()

__all__ = ["lambda_handler", "seed_caller"]

#: The completion modes ``hub_caller.mode`` accepts (0005_hub_caller.sql CHECK).
_VALID_MODES = ("durable", "http")


class SeedConfigError(ValueError):
    """The seed environment is incomplete or inconsistent (fail closed)."""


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


def _config_from_env() -> dict[str, Any]:
    """Read + validate the seed configuration from the environment.

    Fail-closed: a missing required var or an inconsistent mode raises
    ``SeedConfigError`` (the Provider framework surfaces it in the CFN Reason;
    the generic message is re-raised by ``lambda_handler``).
    """
    component = os.environ.get("GALAXY_HUB_CALLER_COMPONENT", "inventory-sync")
    client_id = os.environ.get("GALAXY_HUB_CALLER_CLIENT_ID", "")
    mode = os.environ.get("GALAXY_HUB_CALLER_MODE", "http")
    callback_url = os.environ.get("GALAXY_HUB_CALLER_CALLBACK_URL", "")
    receiver_secret_arn = os.environ.get("GALAXY_HUB_CALLER_RECEIVER_SECRET_ARN", "")
    function_arn = os.environ.get("GALAXY_HUB_CALLER_FUNCTION_ARN", "")
    # add-intake-routing-and-agreement (task 7.2): the synchronous-read caller
    # (product-ordering's agreement read — rest-sync, completion sync). The
    # hub returns the result in the invoke response; there is NO callback
    # delivery, so callback_url/receiver_secret_arn stay NULL. Explicit opt-in
    # (fail closed against a typo'd http-mode row silently losing its delivery
    # target).
    sync_read = os.environ.get("GALAXY_HUB_CALLER_SYNC_READ", "").lower() == "true"

    if not component:
        raise SeedConfigError("GALAXY_HUB_CALLER_COMPONENT is required")
    if not client_id:
        raise SeedConfigError("GALAXY_HUB_CALLER_CLIENT_ID is required")
    if mode not in _VALID_MODES:
        raise SeedConfigError(f"GALAXY_HUB_CALLER_MODE must be one of {_VALID_MODES}")
    if sync_read and mode != "http":
        # The sync-read flag only describes an http-mode caller's completion
        # shape; a durable row with the flag set is a wiring bug.
        raise SeedConfigError(
            "GALAXY_HUB_CALLER_SYNC_READ requires GALAXY_HUB_CALLER_MODE=http"
        )
    if mode == "http":
        if sync_read:
            # A synchronous caller must NOT carry a delivery target — setting
            # one would be a wiring bug (the hub would never POST to it).
            if callback_url or receiver_secret_arn:
                raise SeedConfigError(
                    "GALAXY_HUB_CALLER_CALLBACK_URL/"
                    "GALAXY_HUB_CALLER_RECEIVER_SECRET_ARN must be empty for a "
                    "sync-read caller"
                )
        else:
            # The http-mode delivery target (design › §4.4): the signed POST
            # lands on the caller's receiver URL, authenticated with the
            # receiver secret.
            if not callback_url:
                raise SeedConfigError(
                    "GALAXY_HUB_CALLER_CALLBACK_URL is required for http mode"
                )
            if not receiver_secret_arn:
                raise SeedConfigError(
                    "GALAXY_HUB_CALLER_RECEIVER_SECRET_ARN is required for http mode"
                )
    else:
        # durable mode (change 6 seeds the orchestration row); not used by this
        # change, but validated so the handler stays honest for change 6.
        if not function_arn:
            raise SeedConfigError(
                "GALAXY_HUB_CALLER_FUNCTION_ARN is required for durable mode"
            )

    return {
        "component": component,
        "client_id": client_id,
        "mode": mode,
        "callback_url": callback_url or None,
        "receiver_secret_arn": receiver_secret_arn or None,
        "function_arn": function_arn or None,
    }


#: Idempotent UPSERT of the caller row (``component`` is the PRIMARY KEY).
#: ``DO UPDATE`` (not ``DO NOTHING``) keeps the row in sync with the stack
#: outputs on a re-deploy — see the module docstring. ``enabled`` is always
#: re-set to true: the seed owns the row (deploy-time configuration; no
#: runtime write path exists by design).
_SEED_CALLER_SQL = (
    "INSERT INTO hub_caller "
    "(component, client_id, mode, callback_url, receiver_secret_arn, function_arn, enabled) "
    "VALUES (%s, %s, %s, %s, %s, %s, %s) "
    "ON CONFLICT (component) DO UPDATE SET "
    "client_id = EXCLUDED.client_id, "
    "mode = EXCLUDED.mode, "
    "callback_url = EXCLUDED.callback_url, "
    "receiver_secret_arn = EXCLUDED.receiver_secret_arn, "
    "function_arn = EXCLUDED.function_arn, "
    "enabled = EXCLUDED.enabled, "
    "updated_at = now()"
)


def seed_caller(conn: Any, config: dict[str, Any]) -> None:
    """Idempotently upsert the ``hub_caller`` row described by ``config``.

    One statement in one transaction (DSQL: no DDL/DML mixing needed here —
    the migrations custom resource, which runs first by CFN dependency, owns
    the DDL).
    """
    with conn.transaction():
        conn.execute(
            _SEED_CALLER_SQL,
            (
                config["component"],
                config["client_id"],
                config["mode"],
                config["callback_url"],
                config["receiver_secret_arn"],
                config["function_arn"],
                True,
            ),
        )


def lambda_handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    """Provider ``onEvent`` handler. Returns ``{ PhysicalResourceId, Data? }``."""
    request_type = event.get("RequestType", "")
    physical_id = event.get("PhysicalResourceId") or ""

    if request_type == "Delete":
        # No-op: the seeded row lives in the DSQL cluster (removed on teardown).
        return {"PhysicalResourceId": physical_id or "integration-hub-seed"}

    try:
        config = _config_from_env()
        conn = _connect()
        seed_caller(conn, config)
    except SeedConfigError:
        # Configuration errors are the stack's fault (a wiring bug), not a
        # transient failure: re-raise with the specific (non-secret) message so
        # the CFN Reason points at the missing env var.
        raise
    except Exception:
        # Log the full exception (type + message + traceback) to CloudWatch,
        # which is access-controlled; the Provider framework still gets only the
        # generic message in the CFN Reason, so no internal detail is echoed.
        logger.exception("integration-hub seed failed")
        raise RuntimeError(
            "Integration-hub seed failed (see CloudWatch Logs)"
        ) from None

    logger.info(
        "integration-hub seed completed (component: %s, mode: %s)",
        config["component"],
        config["mode"],
    )
    return {
        "PhysicalResourceId": physical_id or "integration-hub-seed",
        "Data": {
            "status": "seeded",
            "component": config["component"],
            "mode": config["mode"],
        },
    }

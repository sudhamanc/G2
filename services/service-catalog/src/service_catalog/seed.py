"""Idempotent seed/demo content (design › Integration — seed/demo content).

Inserts directly in final state with deterministic UUIDv5 ids and **no outbox
rows** (the seed is not a state change anyone subscribes to):

* CFS "Managed SD-WAN Site" (``bandwidthMbps`` integer, required, 10–1000), active;
* RFS "Edge Activation", active;
* pattern v1 of the CFS (the Act-1 pattern), ``published`` with a matching dry-run
  row, attached to the CFS (fulfillable).

Every insert is ``ON CONFLICT DO NOTHING``; the pointer is attached only when the
pattern row was inserted by this run, so a designer's later detach/edit is never
undone by a re-run. Task 4.2 also seeds an expired active spec + an active
decomposition rule targeting it (the sweep reference-guard fixture) and the
rule + targets for the rule-promotion path; the rule's ``product_spec_id`` is a
deterministic placeholder reference (product-catalog ids are not known at seed
time).
"""

from __future__ import annotations

import copy
import importlib
import json
import logging
import os
import uuid
from collections.abc import Callable
from typing import Any

from galaxy_common.db import Executor

__all__ = ["ACT1_PATTERN", "SEED_NAMESPACE", "lambda_handler", "seed", "seed_ids"]

SEED_NAMESPACE = uuid.UUID("5e1c0de0-0000-5000-8000-5eed5eed5eed")

type Canonicalizer = Callable[[dict[str, Any]], tuple[dict[str, Any], str]]


def _retry(attempts: int, initial: str, coeff: float, maximum: str) -> dict[str, Any]:
    return {
        "maxAttempts": attempts,
        "initialInterval": initial,
        "backoffCoefficient": coeff,
        "maxInterval": maximum,
    }


_ONCE = _retry(1, "PT1S", 1, "PT1S")

#: The Act-1 pattern, verbatim from the design.
ACT1_PATTERN: dict[str, Any] = {
    "dslVersion": "1.0",
    "steps": [
        {
            "id": "design", "kind": "callSystem", "system": "oso",
            "operation": "createDesign", "completionMode": "callback",
            "dependsOn": [], "retryPolicy": _retry(3, "PT5S", 2, "PT1M"),
            "timeout": "P2D", "jeopardyAfter": "P1D", "ponr": False,
        },
        {
            "id": "cancel-design", "kind": "compensation", "compensates": "design",
            "system": "oso", "operation": "cancelDesign", "dependsOn": ["design"],
            "retryPolicy": _retry(3, "PT5S", 2, "PT1M"), "timeout": "P1D", "ponr": False,
        },
        {
            "id": "activated", "kind": "waitForEvent", "eventType": "ServiceActivated",
            "dependsOn": ["design"], "retryPolicy": _ONCE, "timeout": "P10D",
            "jeopardyAfter": "P7D", "ponr": False,
        },
        {
            "id": "secure-sites", "kind": "fanOut",
            "repeats": ["secure-site", "unsecure-site"], "dependsOn": ["activated"],
            "retryPolicy": _ONCE, "timeout": "P10D", "ponr": False,
        },
        {
            "id": "secure-site", "kind": "callSystem", "system": "cosmos",
            "operation": "enableSecurity", "completionMode": "callback",
            "dependsOn": [], "retryPolicy": _retry(3, "PT10S", 2, "PT2M"),
            "timeout": "P3D", "jeopardyAfter": "P2D", "ponr": False,
        },
        {
            "id": "unsecure-site", "kind": "compensation", "compensates": "secure-site",
            "system": "cosmos", "operation": "disableSecurity",
            "dependsOn": ["secure-site"], "retryPolicy": _retry(3, "PT10S", 2, "PT2M"),
            "timeout": "P1D", "ponr": False,
        },
        {
            "id": "go-live", "kind": "callSystem", "system": "oso",
            "operation": "activateService", "completionMode": "callback",
            "dependsOn": ["secure-sites"], "retryPolicy": _retry(2, "PT30S", 2, "PT5M"),
            "timeout": "P5D", "jeopardyAfter": "P4D", "ponr": True,
        },
        {
            "id": "notify", "kind": "manualTask", "assigneeRole": "orderOperations",
            "taskType": "notifyCustomer", "dependsOn": ["go-live"],
            "retryPolicy": _ONCE, "timeout": "P3D", "ponr": False,
        },
    ],
}  # fmt: skip


def seed_ids() -> dict[str, str]:
    """The deterministic ids (UUIDv5 over fixed names)."""
    names = {
        "cfs": "service-spec:Managed SD-WAN Site:1",
        "rfs": "service-spec:Edge Activation:1",
        "cfs_char": "characteristic:Managed SD-WAN Site:1:bandwidthMbps",
        "pattern": "pattern:Managed SD-WAN Site:1:1",
        "dry_run": "dry-run:Managed SD-WAN Site:1:1",
        # Task 4.2 fixtures: an expired active spec + an active rule targeting it
        # (the sweep reference-guard fixture) and the rule-promotion source.
        "expired_spec": "service-spec:Expired Demo Site:1",
        "rule": "decomposition-rule:seed-demo:1",
        "rule_target_cfs": "rule-target:seed-demo:1:0",
        "rule_target_expired": "rule-target:seed-demo:1:1",
    }
    return {k: str(uuid.uuid5(SEED_NAMESPACE, v)) for k, v in names.items()}


_INSERT_SPEC = (
    "INSERT INTO service_catalog_spec (id, family_key, family_name, version_number, "
    "name, description, service_role, lifecycle_status, environment) "
    "VALUES (%s, %s, %s, 1, %s, %s, %s, 'active', 'dev') ON CONFLICT DO NOTHING"
)
_INSERT_CHAR = (
    "INSERT INTO service_catalog_characteristic (id, spec_id, position, name, "
    "value_type, required, min_value, max_value, allowed_values) "
    "VALUES (%s, %s, 0, 'bandwidthMbps', 'integer', true, 10, 1000, NULL) "
    "ON CONFLICT DO NOTHING"
)
_INSERT_PATTERN = (
    "INSERT INTO service_catalog_pattern (id, spec_id, version_number, name, "
    "description, lifecycle_status, dsl_version, step_count, content, content_sha256) "
    "VALUES (%s, %s, 1, %s, %s, 'published', '1.0', %s, %s::jsonb, %s) "
    "ON CONFLICT DO NOTHING"
)
_INSERT_DRY_RUN = (
    "INSERT INTO service_catalog_dry_run (id, pattern_id, content_sha256, created_by) "
    "VALUES (%s, %s, %s, 'seed') ON CONFLICT DO NOTHING"
)
_ATTACH = (
    "UPDATE service_catalog_spec SET fulfillment_pattern_id = %s, "
    "row_version = row_version + 1, updated_at = now() "
    "WHERE id = %s AND fulfillment_pattern_id IS NULL"
)
#: Task 4.2 fixtures. An expired active spec (``valid_to`` in the past) that an
#: active decomposition rule targets — the sweep reference-guard fixture — plus
#: the rule + targets used to exercise the rule-promotion path. The rule's
#: ``product_spec_id`` is a deterministic placeholder reference (product-catalog
#: ids are not known at seed time); rules carry no effective dates.
_INSERT_SPEC_EXPIRED = (
    "INSERT INTO service_catalog_spec (id, family_key, family_name, version_number, "
    "name, description, service_role, lifecycle_status, environment, valid_to) "
    "VALUES (%s, %s, %s, 1, %s, %s, %s, 'active', 'dev', %s) "
    "ON CONFLICT DO NOTHING"
)
_INSERT_RULE_SEED = (
    "INSERT INTO service_catalog_rule (id, product_spec_id, version_number, "
    "lifecycle_status, condition_version, condition, environment) "
    "VALUES (%s, %s, 1, 'active', '1', %s::jsonb, 'dev') "
    "ON CONFLICT DO NOTHING"
)
_INSERT_RULE_TARGET_SEED = (
    "INSERT INTO service_catalog_rule_target (id, rule_id, position, spec_id, "
    "service_role, multiplicity, mappings, product_link_check) "
    "VALUES (%s, %s, %s, %s, %s, %s, %s::jsonb, %s) "
    "ON CONFLICT DO NOTHING"
)
#: The rule's placeholder product-specification-version reference (deterministic).
RULE_PRODUCT_SPEC = "product-spec:seed-demo:1"
#: A fixed past instant so the expired spec is expired at any demo time.
EXPIRED_VALID_TO = "2020-01-01T00:00:00Z"


def _default_canonicalizer() -> Canonicalizer:
    # Resolved lazily: the function lands with task 3.1 (canonical.py).
    module = importlib.import_module("galaxy_fulfillment_dsl.canonical")
    canon: Canonicalizer = module.canonical_document
    return canon


logger = logging.getLogger(__name__)


def _connect() -> Any:
    """Build the DSQL admin connection (lazy import; tests never need the runtime)."""
    from aurora_dsql_psycopg import connect

    conn = connect(
        host=os.environ["GALAXY_DSQL_HOST"],
        region=os.environ.get("GALAXY_DSQL_REGION", "us-east-2"),
        user=os.environ.get("GALAXY_DSQL_USER", "admin"),
    )
    # DSQL has no SAVEPOINT: with autocommit each transaction() is a real BEGIN/COMMIT.
    conn.autocommit = True
    return conn


def lambda_handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    """CloudFormation Provider ``onEvent`` handler for the ContentSeed resource.

    Create/Update run the idempotent :func:`seed` in one transaction; Delete is a
    no-op (the rows go with the DSQL cluster). Returns ``{PhysicalResourceId,
    Data}``; failures are logged in full and re-raised generically so no internal
    detail reaches the CloudFormation ``Reason``. The handler touches no secret.
    """
    physical_id = event.get("PhysicalResourceId") or "service-catalog-content-seed"
    if event.get("RequestType") == "Delete":
        return {"PhysicalResourceId": physical_id}
    try:
        conn = _connect()
        with conn.transaction():
            seed(conn)
    except Exception:
        logger.exception("service-catalog content seed failed")
        raise RuntimeError(
            "Service-catalog content seed failed (see CloudWatch Logs)"
        ) from None
    logger.info("service-catalog content seed completed")
    return {"PhysicalResourceId": physical_id, "Data": {"status": "seeded"}}


def seed(conn: Executor, *, canonicalize: Canonicalizer | None = None) -> None:
    """Seed the demo content in the caller's transaction (idempotent).

    ``canonicalize(document) -> (canonical_document, sha256_hex)`` defaults to
    ``galaxy_fulfillment_dsl.canonical.canonical_document`` (task 3.1).
    """
    canon = canonicalize or _default_canonicalizer()
    ids = seed_ids()
    document, digest = canon(copy.deepcopy(ACT1_PATTERN))

    conn.execute(
        _INSERT_SPEC,
        (
            ids["cfs"], "managed-sd-wan-site", "Managed SD-WAN Site",
            "Managed SD-WAN Site", "Customer-facing managed SD-WAN site service", "CFS",
        ),
    )  # fmt: skip
    conn.execute(_INSERT_CHAR, (ids["cfs_char"], ids["cfs"]))
    conn.execute(
        _INSERT_SPEC,
        (
            ids["rfs"], "edge-activation", "Edge Activation", "Edge Activation",
            "Resource-facing edge activation service", "RFS",
        ),
    )  # fmt: skip
    inserted = conn.execute(
        _INSERT_PATTERN,
        (
            ids["pattern"], ids["cfs"], "Managed SD-WAN Site v1",
            "Act-1 demo fulfillment pattern", len(document["steps"]),
            json.dumps(document), digest,
        ),
    )  # fmt: skip
    conn.execute(_INSERT_DRY_RUN, (ids["dry_run"], ids["pattern"], digest))
    if getattr(inserted, "rowcount", 0) == 1:
        conn.execute(_ATTACH, (ids["pattern"], ids["cfs"]))
    # Task 4.2 fixtures: an expired active spec that an active rule targets (the
    # sweep reference-guard fixture), plus the rule + targets for the rule-promotion
    # path. The rule's product_spec_id is a deterministic placeholder reference.
    conn.execute(
        _INSERT_SPEC_EXPIRED,
        (
            ids["expired_spec"], "expired-demo-site", "Expired Demo Site",
            "Expired Demo Site", "An expired active spec for the sweep guard", "CFS",
            EXPIRED_VALID_TO,
        ),
    )  # fmt: skip
    rule_psv = str(uuid.uuid5(SEED_NAMESPACE, RULE_PRODUCT_SPEC))
    conn.execute(_INSERT_RULE_SEED, (ids["rule"], rule_psv, json.dumps([])))
    conn.execute(
        _INSERT_RULE_TARGET_SEED,
        (
            ids["rule_target_cfs"], ids["rule"], 0, ids["cfs"],
            "CFS", "perItem", json.dumps([]), "linked",
        ),
    )  # fmt: skip
    conn.execute(
        _INSERT_RULE_TARGET_SEED,
        (
            ids["rule_target_expired"], ids["rule"], 1, ids["expired_spec"],
            "CFS", "perItem", json.dumps([]), "linked",
        ),
    )  # fmt: skip

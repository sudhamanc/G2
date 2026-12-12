"""Idempotent seed of the shipped default intake rule set (design D8 — the
service-catalog ``ContentSeed`` pattern; task 1.2).

The default rule set is **data, not code** (ADR-0019 point 5): five routing
rules (all ``target_path = agreement``, ``condition_version = '1.0'``) and two
contracted-value validation rules, inserted with deterministic UUIDv5 ids from
a fixed namespace, ``ON CONFLICT DO NOTHING`` and ``seeded = true``.

Re-seeding **never clobbers a product-ops edit**: the row exists → the insert
is a no-op (product ops may disable/reorder/re-threshold a seeded rule through
the rule APIs; the seed does not touch an existing row).

The CloudFormation custom-resource handler (:func:`lambda_handler`) runs the
seed in one transaction on Create/Update and is a no-op on Delete (the rows go
with the DSQL cluster); the stack wiring is the deploy stage's (task 7.1).
"""

from __future__ import annotations

import json
import logging
import os
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from galaxy_common.db import Executor

from product_ordering import routing

__all__ = [
    "ROUTING_RULES",
    "SEED_NAMESPACE",
    "VALIDATION_RULES",
    "lambda_handler",
    "seed",
    "seed_ids",
]

_logger = logging.getLogger(__name__)

#: The fixed UUIDv5 namespace for the default rule set's deterministic ids
#: (the service-catalog ``ContentSeed`` pattern — stable ids make the seed
#: idempotent and the rows identifiable).
SEED_NAMESPACE = uuid.UUID("b3e8a1d4-0000-5000-8000-0000001a4b01")

#: The acting identity stamped on seeded rows (repudiation, T-17).
SEED_AUTHOR = "seed"


@dataclass(frozen=True)
class SeededRoutingRule:
    """One shipped default routing rule."""

    key: str
    name: str
    description: str
    condition: list[dict[str, Any]]
    target_path: str
    priority: int


@dataclass(frozen=True)
class SeededValidationRule:
    """One shipped default contracted-value validation rule."""

    key: str
    name: str
    description: str
    ordered_value: dict[str, Any]
    contracted_value: dict[str, Any]
    comparison: str
    priority: int


#: The five shipped default routing rules (design › Default-rule seed) — all
#: ``target_path = agreement``, ``condition_version = '1.0'``. The
#: complexity-signal characteristic names are the interim catalog-declared
#: signals (ADR-0019) until archetypes/modifiers land.
ROUTING_RULES: tuple[SeededRoutingRule, ...] = (
    SeededRoutingRule(
        key="irr-custom-product",
        name="Custom product requires the agreement path",
        description="Items flagged as custom products must originate from an agreement.",
        condition=[
            {"field": "itemCharacteristic.customProduct", "op": "eq", "value": True}
        ],
        target_path="agreement",
        priority=1,
    ),
    SeededRoutingRule(
        key="irr-custom-sow",
        name="Custom SOW requires the agreement path",
        description="Items with a custom statement of work must originate from an agreement.",
        condition=[
            {"field": "itemCharacteristic.sowType", "op": "eq", "value": "custom"}
        ],
        target_path="agreement",
        priority=2,
    ),
    SeededRoutingRule(
        key="irr-build-required-connectivity",
        name="Build-required dedicated connectivity requires the agreement path",
        description="Dedicated connectivity requiring build must originate from an agreement.",
        condition=[
            {
                "field": "itemCharacteristic.buildRequiredConnectivity",
                "op": "eq",
                "value": True,
            }
        ],
        target_path="agreement",
        priority=3,
    ),
    SeededRoutingRule(
        key="irr-staggered-site-dates",
        name="Staggered/customer-driven site dates require the agreement path",
        description="Staggered or customer-driven site dates must originate from an agreement.",
        condition=[
            {
                "field": "itemCharacteristic.siteDatesMode",
                "op": "in",
                "value": ["staggered", "customer-driven"],
            }
        ],
        target_path="agreement",
        priority=4,
    ),
    SeededRoutingRule(
        key="irr-site-count",
        name="More than ten sites requires the agreement path",
        description="Orders above the site-count threshold must originate from an agreement.",
        condition=[{"field": "siteCount", "op": "gt", "value": 10}],
        target_path="agreement",
        priority=5,
    ),
)

#: The two shipped default contracted-value validation rules (design ›
#: Default-rule seed).
VALIDATION_RULES: tuple[SeededValidationRule, ...] = (
    SeededValidationRule(
        key="cvr-item-quantity",
        name="Ordered quantity within contracted quantity",
        description="Each ordered quantity must not exceed the contracted quantity.",
        ordered_value={"kind": "itemQuantity"},
        contracted_value={"kind": "agreementItemQuantity"},
        comparison="lte",
        priority=1,
    ),
    SeededValidationRule(
        key="cvr-completion-date",
        name="Requested completion within the agreement period",
        description="The requested completion date must fall within the agreement period.",
        ordered_value={"kind": "requestedCompletionDate"},
        contracted_value={"kind": "agreementPeriodEnd"},
        comparison="lte",
        priority=2,
    ),
)


def seed_ids() -> dict[str, str]:
    """The deterministic ids (UUIDv5 over fixed names)."""
    names: dict[str, str] = {}
    for rule in ROUTING_RULES:
        names[rule.key] = f"intake-routing-rule:{rule.key}"
    for validation_rule in VALIDATION_RULES:
        names[validation_rule.key] = (
            f"contracted-value-validation-rule:{validation_rule.key}"
        )
    return {k: str(uuid.uuid5(SEED_NAMESPACE, v)) for k, v in names.items()}


_INSERT_ROUTING_RULE = (
    "INSERT INTO intake_routing_rule "
    "(id, name, description, condition, target_path, enabled, priority, "
    "condition_version, seeded, created_at, updated_at, created_by) "
    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) "
    "ON CONFLICT DO NOTHING"
)
_INSERT_VALIDATION_RULE = (
    "INSERT INTO contracted_value_validation_rule "
    "(id, name, description, ordered_value, contracted_value, comparison, "
    "enabled, priority, seeded, created_at, updated_at, created_by) "
    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) "
    "ON CONFLICT DO NOTHING"
)


def seed(conn: Executor, *, now: datetime | None = None) -> None:
    """Seed the shipped default rule set in the caller's transaction.

    Idempotent: every insert is ``ON CONFLICT DO NOTHING`` keyed on the
    deterministic id, so a re-run is a no-op and a product-ops edit to a
    seeded row survives (the row exists → nothing is written).
    """
    ids = seed_ids()
    timestamp = now or datetime.now(UTC)
    for rule in ROUTING_RULES:
        # The vocabulary check is a build-time invariant (the seed is code-
        # owned); a violation here is a programming error, not user input.
        routing.validate_condition(rule.condition)
        conn.execute(
            _INSERT_ROUTING_RULE,
            (
                ids[rule.key],
                rule.name,
                rule.description,
                json.dumps(rule.condition),
                rule.target_path,
                True,
                rule.priority,
                routing.CONDITION_VERSION,
                True,
                timestamp,
                timestamp,
                SEED_AUTHOR,
            ),
        )
    for validation_rule in VALIDATION_RULES:
        conn.execute(
            _INSERT_VALIDATION_RULE,
            (
                ids[validation_rule.key],
                validation_rule.name,
                validation_rule.description,
                json.dumps(validation_rule.ordered_value),
                json.dumps(validation_rule.contracted_value),
                validation_rule.comparison,
                True,
                validation_rule.priority,
                True,
                timestamp,
                timestamp,
                SEED_AUTHOR,
            ),
        )


def _connect() -> Any:
    """Build the DSQL admin connection (lazy import; tests never need the
    runtime — the service-catalog seed precedent)."""
    from aurora_dsql_psycopg import connect

    conn = connect(
        host=os.environ["GALAXY_DSQL_HOST"],
        region=os.environ.get("GALAXY_DSQL_REGION", "us-east-2"),
        user=os.environ.get("GALAXY_DSQL_USER", "admin"),
    )
    # DSQL has no SAVEPOINT: with autocommit each transaction() is a real
    # BEGIN/COMMIT.
    conn.autocommit = True
    return conn


def lambda_handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    """CloudFormation Provider ``onEvent`` handler for the ContentSeed
    resource (the service-catalog pattern).

    Create/Update run the idempotent :func:`seed` in one transaction; Delete
    is a no-op (the rows go with the DSQL cluster). Returns
    ``{PhysicalResourceId, Data}``; failures are logged in full and re-raised
    generically so no internal detail reaches the CloudFormation ``Reason``.
    """
    physical_id = (
        event.get("PhysicalResourceId") or "product-ordering-intake-rules-seed"
    )
    if event.get("RequestType") == "Delete":
        return {"PhysicalResourceId": physical_id}
    try:
        conn = _connect()
        with conn.transaction():
            seed(conn)
    except Exception:
        _logger.exception("product-ordering intake rules seed failed")
        raise RuntimeError(
            "Product-ordering intake rules seed failed (see CloudWatch Logs)"
        ) from None
    _logger.info("product-ordering intake rules seed completed")
    return {"PhysicalResourceId": physical_id, "Data": {"status": "seeded"}}

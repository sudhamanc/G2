"""Idempotent seed of the demo product specification the agreement path needs
(design › Test design hooks — the catalog-validation seed; deploy-2).

The CPQ agreement-path templates and demo agreements reference a product
specification that must exist in the published catalog as an **active**
version, so agreement-path orders pass product-ordering's catalog validation
(ADR-0009 — product-ordering reads the catalog synchronously). Without this
seed the agreement-path submission is rejected ``400 InvalidInput`` ("product
specification version '<id>' does not exist in the published catalog").

This is the service-catalog / product-ordering ``ContentSeed`` pattern: a
deterministic UUIDv5 id from a fixed namespace, ``ON CONFLICT DO NOTHING``, so
a re-run is a no-op and never clobbers an edit. The spec is created **active**
at version 1 with the characteristics the agreement-path templates submit
(``bandwidthMbps`` integer 10–1000, ``ottSecurity`` boolean).

The deterministic id is the one ``simulators/cpq`` references
(``AGREEMENT_DEMO_PRODUCT_SPEC_ID``); the two derive it the same way
(``uuid5(SEED_NAMESPACE, "product-spec:agreement-demo-bundle")``) and must stay
in sync — the derivation is recorded in both modules.

The same seed also creates the **lifecycle-demo** spec
(``LIFECYCLE_DEMO_PRODUCT_SPEC_ID``, change
allow-retired-versions-for-lifecycle-orders › LLD §6.1): seeded active, the
demo/smoke retires it through the delivered TMF620 transition, and the CPQ
simulator's ``retired-*`` templates reference it (keep-in-sync with
``simulators/cpq/src/cpq_simulator/seed.py``).

Each seeded product specification version carries its archetype and modifier
declaration from :mod:`product_catalog.seed_declarations`, inserted directly in
final state — the seed makes no registry call and writes no outbox or audit
row (add-archetype-registry, design D9; the 0032 migration backfills
already-deployed seed rows).

The CloudFormation custom-resource handler (:func:`lambda_handler`) runs the
seed in one transaction on Create/Update and is a no-op on Delete (the rows go
with the DSQL cluster); the stack wiring is the deploy stage's (devops).
"""

from __future__ import annotations

import json
import logging
import os
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from galaxy_common.db import Executor

from product_catalog.seed_declarations import (
    AGREEMENT_DEMO_DECLARATION,
    EFFECTIVE_DATES_DEMO_DECLARATION,
    LIFECYCLE_DEMO_DECLARATION,
)

__all__ = [
    "DEMO_PRODUCT_SPEC_ID",
    "EFFECTIVE_DATES_DEMO_FAMILY",
    "EFFECTIVE_DATES_DEMO_FAMILY_KEY",
    "LIFECYCLE_DEMO_PRODUCT_SPEC_ID",
    "SEED_NAMESPACE",
    "lambda_handler",
    "seed",
    "seed_ids",
]

_logger = logging.getLogger(__name__)

#: The fixed UUIDv5 namespace for the demo catalog seed's deterministic ids
#: (the ContentSeed pattern — stable ids make the seed idempotent).
SEED_NAMESPACE = uuid.UUID("f1a2b3c4-d5e6-4f70-8192-a3b4c5d6e7f8")

#: The canonical name the deterministic spec id is derived from. ``simulators/
#: cpq`` (``AGREEMENT_DEMO_PRODUCT_SPEC_ID``) references the same id — keep the
#: derivation ``uuid5(SEED_NAMESPACE, DEMO_SPEC_NAME)`` in sync.
DEMO_SPEC_NAME = "product-spec:agreement-demo-bundle"

#: The demo product specification id the agreement-path templates + agreements
#: reference (design › Test design hooks: the catalog-validation seed).
#: Deterministic UUIDv5 — ``2649e528-4c24-5fdf-a6b7-995c8d204650``.
DEMO_PRODUCT_SPEC_ID = str(uuid.uuid5(SEED_NAMESPACE, DEMO_SPEC_NAME))

#: The lifecycle-demo spec (change allow-retired-versions-for-lifecycle-orders,
#: LLD §6.1): the dedicated spec the CPQ simulator's ``retired-*`` templates
#: cite. Seeded **active**; the demo/smoke retires it through the delivered
#: TMF620 transition — never seeded retired. Keep in sync with
#: ``simulators/cpq/src/cpq_simulator/seed.py``
#: (``LIFECYCLE_DEMO_PRODUCT_SPEC_ID``) — the derivation
#: ``uuid5(SEED_NAMESPACE, LIFECYCLE_DEMO_SPEC_NAME)`` is recorded in both.
LIFECYCLE_DEMO_SPEC_NAME = "product-spec:lifecycle-demo-connectivity"

#: The lifecycle-demo product specification id — deterministic UUIDv5 —
#: ``ee2ff0aa-fe4d-5c52-a316-25bac14436df`` (the id the contract's
#: ``retiredNewSalesVersion`` example and the CPQ templates carry).
LIFECYCLE_DEMO_PRODUCT_SPEC_ID = str(
    uuid.uuid5(SEED_NAMESPACE, LIFECYCLE_DEMO_SPEC_NAME)
)

#: The effective-dates/promotion demo family (add-catalog-effective-dates-and-
#: promotion › Test design hooks). A ``dev`` family with (a) v1 ``active`` and
#: ``valid_to`` already past (the expiry-sweep target), (b) v2 ``draft`` with a
#: future ``valid_from`` (the activation gate), and (c) a ``test`` predecessor
#: ``active`` version (the apply/rollback pair).
EFFECTIVE_DATES_DEMO_FAMILY = "Effective Dates Demo"
EFFECTIVE_DATES_DEMO_FAMILY_KEY = "effective-dates-demo"


def seed_ids() -> dict[str, str]:
    """The deterministic ids (UUIDv5 over fixed names)."""
    names = {
        "spec": DEMO_SPEC_NAME,
        "char_bandwidth": "product-characteristic:agreement-demo-bundle:bandwidthMbps",
        "char_ott": "product-characteristic:agreement-demo-bundle:ottSecurity",
        # The lifecycle-demo spec (LLD §6.1) — same derivation pattern.
        "lifecycle_spec": LIFECYCLE_DEMO_SPEC_NAME,
        "lifecycle_char_bandwidth": (
            "product-characteristic:lifecycle-demo-connectivity:bandwidthMbps"
        ),
        # The effective-dates/promotion demo fixtures (task 4.1).
        "edev_v1": "product-spec:effective-dates-demo:dev:1",
        "edev_v2": "product-spec:effective-dates-demo:dev:2",
        "etest_v1": "product-spec:effective-dates-demo:test:1",
    }
    return {k: str(uuid.uuid5(SEED_NAMESPACE, v)) for k, v in names.items()}


_INSERT_SPEC = (
    "INSERT INTO product_specification "
    "(id, family_key, family_name, version_number, name, description, "
    "lifecycle_status, environment, archetype_code, modifiers) "
    "VALUES (%s, %s, %s, %s, %s, %s, %s, 'dev', %s, %s) ON CONFLICT DO NOTHING"
)
_INSERT_CHARACTERISTIC = (
    "INSERT INTO product_characteristic "
    "(id, specification_id, name, value_type, required, min_cardinality, "
    "max_cardinality, value_constraints) "
    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s) ON CONFLICT DO NOTHING"
)
#: The effective-dates/promotion demo fixtures carry environment + effective
#: dates (add-catalog-effective-dates-and-promotion task 4.1).
_INSERT_SPEC_WITH_DATES = (
    "INSERT INTO product_specification "
    "(id, family_key, family_name, version_number, name, description, "
    "lifecycle_status, environment, valid_from, valid_to, archetype_code, "
    "modifiers) "
    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) "
    "ON CONFLICT DO NOTHING"
)


def _declaration_params(declaration: dict[str, Any]) -> tuple[str, str]:
    """The ``(archetype_code, modifiers)`` insert parameters for one seed
    declaration.

    The modifiers array is stored normalised (sorted by modifier code — the
    repository's declaration contract) and json-encoded for the ``modifiers``
    jsonb column (a bound parameter, never interpolated into the SQL text).
    """
    modifiers = sorted(
        declaration["modifiers"], key=lambda item: str(item.get("modifier", ""))
    )
    return str(declaration["archetype"]), json.dumps(modifiers)


def seed(conn: Executor) -> None:
    """Seed the demo product specification in the caller's transaction.

    Idempotent: every insert is ``ON CONFLICT DO NOTHING`` keyed on the
    deterministic id, so a re-run is a no-op. The spec is created **active**
    at version 1 with the characteristics the agreement-path templates submit
    (``bandwidthMbps`` integer required 10–1000, ``ottSecurity`` boolean), so
    catalog validation passes for the demo orders.
    """
    ids = seed_ids()
    conn.execute(
        _INSERT_SPEC,
        (
            ids["spec"],
            "agreement-demo-bundle",
            "Agreement Demo Bundle",
            1,
            "OTT Security + DIA bundle",
            (
                "Demo product specification the agreement-path templates "
                "reference (catalog-validation seed; "
                "add-intake-routing-and-agreement)."
            ),
            "active",
            *_declaration_params(AGREEMENT_DEMO_DECLARATION),
        ),
    )
    conn.execute(
        _INSERT_CHARACTERISTIC,
        (
            ids["char_bandwidth"],
            ids["spec"],
            "bandwidthMbps",
            "integer",
            True,
            1,
            1,
            json.dumps({"minValue": 10, "maxValue": 1000}),
        ),
    )
    conn.execute(
        _INSERT_CHARACTERISTIC,
        (
            ids["char_ott"],
            ids["spec"],
            "ottSecurity",
            "boolean",
            False,
            0,
            None,
            json.dumps({}),
        ),
    )
    # -- the lifecycle-demo spec (LLD §6.1) ---------------------------------
    # Seeded **active** at version 1; the demo/smoke retires it through the
    # delivered TMF620 transition (never seeded retired). One required integer
    # characteristic with the same constraint shape as the agreement-demo spec
    # (min 10, max 1000), so the spec scenario "min 10, max 1000, value 5000
    # rejected" maps 1:1 onto the seeded spec; the CPQ ``retired-*`` templates
    # submit ``bandwidthMbps: 1000`` (valid).
    conn.execute(
        _INSERT_SPEC,
        (
            ids["lifecycle_spec"],
            "lifecycle-demo-dia",
            "Lifecycle Demo DIA",
            1,
            "Enterprise DIA circuit (legacy)",
            (
                "Lifecycle-demo product specification the CPQ simulator's "
                "retired-* templates reference; seeded active and retired "
                "through the delivered TMF620 transition for the demo "
                "(allow-retired-versions-for-lifecycle-orders)."
            ),
            "active",
            *_declaration_params(LIFECYCLE_DEMO_DECLARATION),
        ),
    )
    conn.execute(
        _INSERT_CHARACTERISTIC,
        (
            ids["lifecycle_char_bandwidth"],
            ids["lifecycle_spec"],
            "bandwidthMbps",
            "integer",
            True,
            1,
            1,
            json.dumps({"minValue": 10, "maxValue": 1000}),
        ),
    )
    # -- the effective-dates/promotion demo fixtures (task 4.1) ---------------
    # A ``dev`` family with (a) v1 ``active`` and ``valid_to`` already past (the
    # expiry-sweep target), (b) v2 ``draft`` with a future ``valid_from`` (the
    # activation gate), and (c) a ``test`` predecessor ``active`` version (the
    # apply/rollback pair). The dates are computed relative to the seed run so
    # the sweep target stays past and the gate stays future.
    now = datetime.now(UTC)
    conn.execute(
        _INSERT_SPEC_WITH_DATES,
        (
            ids["edev_v1"],
            EFFECTIVE_DATES_DEMO_FAMILY_KEY,
            EFFECTIVE_DATES_DEMO_FAMILY,
            1,
            "Effective Dates Demo v1 (expired)",
            "Seeded active with valid_to in the past — the expiry-sweep target.",
            "active",
            "dev",
            now - timedelta(days=30),
            now - timedelta(days=1),
            *_declaration_params(EFFECTIVE_DATES_DEMO_DECLARATION),
        ),
    )
    conn.execute(
        _INSERT_SPEC_WITH_DATES,
        (
            ids["edev_v2"],
            EFFECTIVE_DATES_DEMO_FAMILY_KEY,
            EFFECTIVE_DATES_DEMO_FAMILY,
            2,
            "Effective Dates Demo v2 (not yet effective)",
            "Seeded draft with valid_from in the future — the activation gate.",
            "draft",
            "dev",
            now + timedelta(days=7),
            None,
            *_declaration_params(EFFECTIVE_DATES_DEMO_DECLARATION),
        ),
    )
    conn.execute(
        _INSERT_SPEC_WITH_DATES,
        (
            ids["etest_v1"],
            EFFECTIVE_DATES_DEMO_FAMILY_KEY,
            EFFECTIVE_DATES_DEMO_FAMILY,
            1,
            "Effective Dates Demo test predecessor",
            "Seeded active in test — the promotion apply/rollback predecessor.",
            "active",
            "test",
            None,
            None,
            *_declaration_params(EFFECTIVE_DATES_DEMO_DECLARATION),
        ),
    )


def _connect() -> Any:
    """Build the DSQL admin connection (lazy import; tests never need the
    runtime — the service-catalog / product-ordering seed precedent)."""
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
    """CloudFormation Provider ``onEvent`` handler for the ContentSeed resource.

    Create/Update run the idempotent :func:`seed` in one transaction; Delete is
    a no-op (the rows go with the DSQL cluster). Returns
    ``{PhysicalResourceId, Data}``; failures are logged in full and re-raised
    generically so no internal detail reaches the CloudFormation ``Reason``.
    """
    physical_id = event.get("PhysicalResourceId") or "product-catalog-demo-seed"
    if event.get("RequestType") == "Delete":
        return {"PhysicalResourceId": physical_id}
    try:
        conn = _connect()
        with conn.transaction():
            seed(conn)
    except Exception:
        _logger.exception("product-catalog demo seed failed")
        raise RuntimeError(
            "Product-catalog demo seed failed (see CloudWatch Logs)"
        ) from None
    _logger.info("product-catalog demo seed completed (spec %s)", DEMO_PRODUCT_SPEC_ID)
    return {
        "PhysicalResourceId": physical_id,
        "Data": {"status": "seeded", "specId": DEMO_PRODUCT_SPEC_ID},
    }

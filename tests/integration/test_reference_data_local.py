"""Local integration suite: the reference-data registry of both catalog
components (add-reference-data-management, task 6.2).

The real router + handler pipelines of ``product_catalog`` and
``service_catalog`` run in-process over the contract WSGI harnesses, with
moto for the DynamoDB idempotency data plane and the harness fakes for
DSQL/VP/hub (the ``test_integration_hub_local.py`` pattern). This is the
local half of task 6.2 — the deployed-dev legs are the task 8.2 smoke
(``tests/integration/test_*_dev.py`` pattern, pending deploy).

There is no local DSQL container in this repository (the migration suites
verify the DDL by SQL-parse conformance; the local data seam is the services'
in-memory fakes — galaxy-testing: "tests that need AWS use moto or local
fakes"). The fakes enforce the DDL's ``UNIQUE (type, code)`` with a real
``psycopg.errors.UniqueViolation`` (SQLSTATE 23505), so the race-safe
duplicate path runs end to end here.

Flows covered (each a spec-delta scenario or a threat-model verification
item — see ``factory/test-report.md``):

- **Cedar fail closed (E-2 / V-5):** ``GALAXY_POLICY_FORCE_FAIL=true`` →
  503 ``PolicyServiceUnavailable`` on EVERY mutation of both components;
  reads stay available; nothing stored; no events. The allow/deny fakes →
  201/403 (the deny changes nothing and publishes nothing).
- **Idempotency against moto DynamoDB:** replay returns the original result
  (same status + same id, exactly one entry, one event); a FAILED command
  does not consume its key (a 400 and a contained 500 are both followed by a
  successful retry under the same key); the key is principal-scoped (the
  same key under a different caller is not a replay).
- **Transactional outbox (V-3 / T-6):** exactly one event per accepted
  create/retirement; zero on every rejection path (400/403/409/503); none
  for content-only patches; ``assert_no_secrets`` exercised — a secret-shaped
  value fails closed (contained 500, no row, no event, key not consumed).
- **The demo story at the API level:** create → immediately readable →
  retire → excluded from ``status=active`` but present unfiltered (the
  "takes effect immediately without a code release" requirement).

Run (from the repository root)::

    uv run pytest tests/integration/test_reference_data_local.py -q
"""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Any

import pytest
from moto import mock_aws

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests" / "contract"))

import product_catalog_wsgi as pc
import service_catalog_wsgi as sc

#: The harnesses set fake AWS credentials via ``os.environ.setdefault`` at
#: import (the ``test_integration_hub_local.py`` precedent): scope the
#: pollution to this module so a combined run with the cloud suites keeps
#: real credentials for their own calls.
_AWS_ENV_KEYS = ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN")
for _k in _AWS_ENV_KEYS:
    if os.environ.get(_k) == "testing":
        os.environ.pop(_k, None)


@pytest.fixture(scope="module", autouse=True)
def _scoped_testing_credentials() -> Any:
    """This module's moto-backed tests run under the harnesses' fake
    credentials; real env credentials are preserved and restored afterwards."""
    saved = {k: os.environ.pop(k, None) for k in _AWS_ENV_KEYS}
    os.environ["AWS_ACCESS_KEY_ID"] = "testing"
    os.environ["AWS_SECRET_ACCESS_KEY"] = "testing"
    yield
    for k, v in saved.items():
        if v is not None:
            os.environ[k] = v
        else:
            os.environ.pop(k, None)


@pytest.fixture(scope="module", autouse=True)
def _moto_idempotency_table() -> Any:
    """A moto-backed DynamoDB idempotency table for the whole module.

    Both components' create handlers require an ``Idempotency-Key``; their
    records are principal-scoped (``{handler}#{principal}#{sha256(key)}``)
    and the two harnesses inject different caller subjects, so one table
    serves both without collisions. The env var is restored on teardown.
    """
    import boto3

    table = "galaxy-idempotency-rd-local"
    previous = os.environ.get("IDEMPOTENCY_TABLE_NAME")
    os.environ["IDEMPOTENCY_TABLE_NAME"] = table
    with mock_aws():
        boto3.client("dynamodb", region_name="us-east-2").create_table(
            TableName=table,
            KeySchema=[{"AttributeName": "id", "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": "id", "AttributeType": "S"}],
            BillingMode="PAY_PER_REQUEST",
        )
        try:
            yield
        finally:
            if previous is None:
                os.environ.pop("IDEMPOTENCY_TABLE_NAME", None)
            else:
                os.environ["IDEMPOTENCY_TABLE_NAME"] = previous


@pytest.fixture(autouse=True)
def _isolate() -> Any:
    """Fresh seeded state for both harnesses + an empty idempotency table
    before every test (the contract modules' pattern — a stale record would
    replay a previous test's stored response)."""
    pc.reset_harness()
    sc.reset_harness()
    _clear_idempotency_table()
    yield


def _clear_idempotency_table() -> None:
    """Empty the moto-backed idempotency table between tests."""
    import boto3

    client = boto3.client("dynamodb", region_name="us-east-2")
    table = os.environ["IDEMPOTENCY_TABLE_NAME"]
    desc = client.describe_table(TableName=table)["Table"]
    key_attrs = [k["AttributeName"] for k in desc["KeySchema"]]
    start_key: dict[str, Any] | None = None
    while True:
        resp = client.scan(
            TableName=table, **({"ExclusiveStartKey": start_key} if start_key else {})
        )
        for item in resp.get("Items", []):
            client.delete_item(TableName=table, Key={a: item[a] for a in key_attrs})
        start_key = resp.get("LastEvaluatedKey")
        if not start_key:
            break


PC_BASE = "/tmf-api/productCatalogManagement/v5/referenceData"
SC_BASE = "/tmf-api/serviceCatalogManagement/v5/referenceData"

#: A secret-shaped value (the AWS access-key-id pattern) — ``assert_no_secrets``
#: must fail closed on it before any outbox row is written (V-3 / I-3).
SECRET_SHAPED = "AKIAIOSFODNN7EXAMPLE"


def _pc_create(
    code: str = "ACME-FIBER",
    type_: str = "vendor",
    name: str = "Acme Fiber Co",
    key: str = "key-1",
    **extra: Any,
):
    body: dict[str, Any] = {"type": type_, "code": code, "name": name, **extra}
    return pc.call("POST", PC_BASE, headers={"Idempotency-Key": key}, json_body=body)


def _sc_create(
    code: str = "UNDERLAY_SLIP",
    type_: str = "jeopardyCode",
    name: str = "Underlay connectivity slipping past committed date",
    key: str = "key-1",
    **extra: Any,
):
    body: dict[str, Any] = {"type": type_, "code": code, "name": name, **extra}
    return sc.call("POST", SC_BASE, headers={"Idempotency-Key": key}, json_body=body)


def _pc_retire(entry_id: str):
    return pc.call(
        "PATCH",
        f"{PC_BASE}/{entry_id}",
        json_body={"status": "retired"},
        content_type="application/merge-patch+json",
    )


def _sc_retire(entry_id: str):
    return sc.call(
        "PATCH",
        f"{SC_BASE}/{entry_id}",
        json_body={"status": "retired"},
        content_type="application/merge-patch+json",
    )


def _pc_outbox() -> list[dict]:
    return pc.dsql().tables.get("product_catalog_outbox", [])


def _sc_outbox() -> list[dict]:
    return sc.reference_dsql().outbox


# ---------------------------------------------------------------------------
# Cedar gating — fail closed (E-2, V-5) and the allow/deny fakes
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("create", "retire_id", "outbox"),
    [
        pytest.param(
            _pc_create,
            "7c3d4e5f-0000-4000-8000-000000000001",
            _pc_outbox,
            id="product-catalog",
        ),
        pytest.param(
            _sc_create,
            "5a1c2d3e-0000-4000-8000-000000000001",
            _sc_outbox,
            id="service-catalog",
        ),
    ],
)
def test_reference_data_integration__policy_force_fail__every_mutation_503_fail_closed(
    monkeypatch: pytest.MonkeyPatch, create: Any, retire_id: str, outbox: Any
) -> None:
    """GALAXY_POLICY_FORCE_FAIL=true → 503 on every mutation; reads stay up."""
    monkeypatch.setenv("GALAXY_POLICY_FORCE_FAIL", "true")

    created = create(key="key-force-fail")
    assert created.status == 503, created.body
    assert created.body["reason"] == "PolicyServiceUnavailable"

    # PATCH on an entry is also gated BEFORE any load.
    harness = pc if create is _pc_create else sc
    base = PC_BASE if create is _pc_create else SC_BASE
    patched = harness.call(
        "PATCH",
        f"{base}/{retire_id}",
        json_body={"status": "retired"},
        content_type="application/merge-patch+json",
    )
    assert patched.status == 503, patched.body
    assert patched.body["reason"] == "PolicyServiceUnavailable"

    # Reads stay available (no Cedar call on reads — D5).
    listed = harness.call("GET", base)
    assert listed.status == 200

    # Nothing stored, nothing published.
    assert harness.call("GET", base).headers["x-total-count"] == "0"
    assert outbox() == []
    assert harness.published_envelopes() == []


@pytest.mark.parametrize(
    ("create", "outbox", "published"),
    [
        pytest.param(
            _pc_create, _pc_outbox, pc.published_envelopes, id="product-catalog"
        ),
        pytest.param(
            _sc_create, _sc_outbox, sc.published_envelopes, id="service-catalog"
        ),
    ],
)
def test_reference_data_integration__policy_deny__403_changes_nothing(
    create: Any, outbox: Any, published: Any
) -> None:
    """The deny fake → 403 on the mutation; nothing stored, no event."""
    harness = pc if create is _pc_create else sc
    harness.set_policy(decision="EXPLICIT_DENY")
    refused = create(key="key-deny")
    assert refused.status == 403, refused.body
    assert refused.body["reason"] == "Forbidden"
    assert (
        harness.call("GET", PC_BASE if create is _pc_create else SC_BASE).headers[
            "x-total-count"
        ]
        == "0"
    )
    assert outbox() == []
    assert published() == []


# ---------------------------------------------------------------------------
# Idempotency against moto DynamoDB
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("create", "harness", "base", "outbox"),
    [
        pytest.param(_pc_create, pc, PC_BASE, _pc_outbox, id="product-catalog"),
        pytest.param(_sc_create, sc, SC_BASE, _sc_outbox, id="service-catalog"),
    ],
)
def test_reference_data_integration__idempotency_replay__original_result_one_entry(
    create: Any, harness: Any, base: str, outbox: Any
) -> None:
    """Scenario: Re-submission with the same key returns the original result."""
    first = create(key="key-replay")
    assert first.status == 201
    replay = create(key="key-replay")
    assert replay.status == 201, "the original result is returned"
    assert replay.body["id"] == first.body["id"], "the same resource id"
    listed = harness.call("GET", base)
    assert listed.headers["x-total-count"] == "1", "exactly one entry"
    assert len(outbox()) == 1, "the replay writes no second outbox row"
    assert len(harness.published_envelopes()) == 1, (
        "the replay publishes no second event"
    )


@pytest.mark.parametrize(
    ("create", "harness", "base"),
    [
        pytest.param(_pc_create, pc, PC_BASE, id="product-catalog"),
        pytest.param(_sc_create, sc, SC_BASE, id="service-catalog"),
    ],
)
def test_reference_data_integration__idempotency_failed_command_does_not_consume_key(
    create: Any, harness: Any, base: str
) -> None:
    """A rejected command (400) does not consume its Idempotency-Key: the
    same key retried with a valid payload still creates (design › DynamoDB)."""
    # A catch-all name is a 400 — the command fails.
    failed = create(code="ACME-FIBER", name="Generic", key="key-fail")
    assert failed.status == 400
    # The same key with a valid payload is NOT a replay of the failure.
    retried = create(code="ACME-FIBER", name="Acme Fiber Co", key="key-fail")
    assert retried.status == 201, retried.body
    assert harness.call("GET", base).headers["x-total-count"] == "1"


def test_reference_data_integration__idempotency_secret_leak_does_not_consume_key() -> (
    None
):
    """V-3 / I-3: ``assert_no_secrets`` fails closed on a secret-shaped value —
    contained 500, no outbox row, no event — and the key survives for a clean
    retry (the idempotency decorator deletes the IN_PROGRESS record).

    NOTE: the in-memory DSQL fake does not emulate transaction rollback, so
    the entry INSERT issued before the guard's raise is still visible in the
    fake's table here. In production the INSERT and the outbox row share one
    DSQL transaction (``galaxy_common.db.transaction`` — "rollback happens via
    the transaction context manager"), so the exception rolls the INSERT back
    atomically; the fail-closed guarantees this suite CAN assert locally are
    the ones below (no row, no event, 500, key not consumed).
    """
    leaked = _pc_create(name=SECRET_SHAPED, key="key-leak")
    assert leaked.status == 500, leaked.body
    assert leaked.body["reason"] == "InternalServerError"
    assert SECRET_SHAPED not in str(leaked.body), "the response never echoes the value"
    assert _pc_outbox() == [], "no outbox row is written"
    assert pc.published_envelopes() == []

    # The failed command did not consume the key: a clean retry (a different
    # code, so the fake's un-rolled-back row cannot mask the replay) executes
    # and succeeds — had the key been consumed, the 500 would have replayed.
    retried = _pc_create(code="ACME-RETRY", name="Acme Fiber Co", key="key-leak")
    assert retried.status == 201, retried.body


def test_reference_data_integration__idempotency_key_is_principal_scoped() -> None:
    """The same key under a DIFFERENT caller is not a replay (principal-scoped
    records: ``{handler}#{principal}#{sha256(key)}``)."""
    from galaxy_common.auth import Caller

    first = _sc_create(
        code="DESIGN_APPROVED",
        type_="milestoneCode",
        name="Design approved",
        key="key-shared",
    )
    assert first.status == 201

    # A different principal re-using the key must NOT get the first caller's
    # stored result — it runs the command and hits the UNIQUE constraint.
    sc.set_caller(Caller(kind="user", subject="other-sub", roles=("order-operations",)))
    second = _sc_create(
        code="DESIGN_APPROVED",
        type_="milestoneCode",
        name="Design approved",
        key="key-shared",
    )
    assert second.status == 409, second.body
    assert second.body["reason"] == "StateConflict"
    assert sc.call("GET", SC_BASE).headers["x-total-count"] == "1"


# ---------------------------------------------------------------------------
# Transactional outbox (V-3 / T-6) — exactly one / zero counts
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("create", "retire", "outbox", "published"),
    [
        pytest.param(
            _pc_create,
            _pc_retire,
            _pc_outbox,
            pc.published_envelopes,
            id="product-catalog",
        ),
        pytest.param(
            _sc_create,
            _sc_retire,
            _sc_outbox,
            sc.published_envelopes,
            id="service-catalog",
        ),
    ],
)
def test_reference_data_integration__outbox_exactly_one_per_accepted_change(
    create: Any, retire: Any, outbox: Any, published: Any
) -> None:
    """Exactly one event per accepted create AND retirement; the outbox row
    is written in the same transaction (row id == envelope id)."""
    created = create(key="key-outbox")
    assert created.status == 201
    assert len(outbox()) == 1, "one row per accepted create"
    assert len(published()) == 1

    retired = retire(created.body["id"])
    assert retired.status == 200
    assert len(outbox()) == 2, "one row per accepted retirement"
    assert len(published()) == 2
    statuses = [e["data"]["event"]["referenceData"]["status"] for e in published()]
    assert statuses == ["active", "retired"]
    for row, envelope in zip(outbox(), published(), strict=True):
        assert row["id"] == envelope["id"], "the row id is the envelope eventId"


@pytest.mark.parametrize(
    ("create", "outbox", "published"),
    [
        pytest.param(
            _pc_create, _pc_outbox, pc.published_envelopes, id="product-catalog"
        ),
        pytest.param(
            _sc_create, _sc_outbox, sc.published_envelopes, id="service-catalog"
        ),
    ],
)
def test_reference_data_integration__outbox_zero_events_on_every_rejection(
    create: Any, outbox: Any, published: Any
) -> None:
    """Zero events on every rejection path: 400 (catch-all), 403 (deny),
    409 (duplicate), 503 (VP outage)."""
    harness = pc if create is _pc_create else sc
    base = PC_BASE if create is _pc_create else SC_BASE

    # 400 — catch-all name.
    assert create(code="ACME-FIBER", name="Misc", key="key-r400").status == 400
    # 403 — Cedar deny.
    harness.set_policy(decision="EXPLICIT_DENY")
    assert create(code="ACME2", name="Acme Two", key="key-r403").status == 403
    harness.reset_harness()  # fresh policy fake (ALLOW) + fresh DB
    # 409 — duplicate (type, code).
    first = create(code="ACME-FIBER", name="Acme Fiber Co", key="key-r-first")
    assert first.status == 201
    rows_after_first = len(outbox())
    assert (
        create(code="ACME-FIBER", name="Acme Fiber Co", key="key-r-dup").status == 409
    )
    assert len(outbox()) == rows_after_first, "the 409 writes no row"

    # The only rows/events belong to the one accepted create.
    assert len(outbox()) == 1
    assert len(published()) == 1
    assert harness.call("GET", base).headers["x-total-count"] == "1"

    # 503 — VP outage (last: the scripted raise is never cleared by the fake).
    harness.set_policy(raises=RuntimeError("VP timeout"))
    assert create(code="ACME3", name="Acme Three", key="key-r503").status == 503
    assert len(outbox()) == 1, "the 503 writes no row"
    assert len(published()) == 1


@pytest.mark.parametrize(
    ("create", "harness", "base", "outbox", "published"),
    [
        pytest.param(
            _pc_create,
            pc,
            PC_BASE,
            _pc_outbox,
            pc.published_envelopes,
            id="product-catalog",
        ),
        pytest.param(
            _sc_create,
            sc,
            SC_BASE,
            _sc_outbox,
            sc.published_envelopes,
            id="service-catalog",
        ),
    ],
)
def test_reference_data_integration__outbox_content_edit_publishes_nothing(
    create: Any, harness: Any, base: str, outbox: Any, published: Any
) -> None:
    """A content-only patch (name/description/attributes) publishes nothing."""
    created = create(key="key-content")
    assert created.status == 201
    rows_before, events_before = len(outbox()), len(published())

    edited = harness.call(
        "PATCH",
        f"{base}/{created.body['id']}",
        json_body={"name": "Renamed entry", "description": "A description."},
        content_type="application/merge-patch+json",
    )
    assert edited.status == 200
    assert edited.body["name"] == "Renamed entry"
    assert len(outbox()) == rows_before, "no new outbox row"
    assert len(published()) == events_before, "no new event"


# ---------------------------------------------------------------------------
# The demo story at the API level — "takes effect immediately, no code release"
# ---------------------------------------------------------------------------


def test_reference_data_integration__demo_story__create_read_retire_immediately() -> (
    None
):
    """The proposal's demo story through the API: create SITE_ACCESS_DENIED
    (reasonCode) → immediately readable and in the type-filtered collection →
    retire → excluded from status=active, present unfiltered with status
    retired — with no deploy or restart at any point (the registry is data)."""
    created = _pc_create(
        type_="reasonCode",
        code="SITE_ACCESS_DENIED",
        name="Site access denied at the customer premises",
        description="The technician could not access the customer site.",
        attributes={"autoNotify": True},
        key="key-demo",
    )
    assert created.status == 201

    # Immediately readable by id and in the type-filtered collection.
    read_back = pc.call("GET", f"{PC_BASE}/{created.body['id']}")
    assert read_back.status == 200
    assert read_back.body["status"] == "active"
    filtered = pc.call("GET", f"{PC_BASE}?type=reasonCode")
    assert created.body["id"] in [item["id"] for item in filtered.body]

    # Retire → excluded from the active view, present unfiltered.
    retired = _pc_retire(created.body["id"])
    assert retired.status == 200
    active_only = pc.call("GET", f"{PC_BASE}?status=active")
    assert created.body["id"] not in [item["id"] for item in active_only.body]
    unfiltered = pc.call("GET", PC_BASE)
    match = [item for item in unfiltered.body if item["id"] == created.body["id"]]
    assert match and match[0]["status"] == "retired"

    # Reactivation is refused — retirement is final.
    reactivated = pc.call(
        "PATCH",
        f"{PC_BASE}/{created.body['id']}",
        json_body={"status": "active"},
        content_type="application/merge-patch+json",
    )
    assert reactivated.status == 409

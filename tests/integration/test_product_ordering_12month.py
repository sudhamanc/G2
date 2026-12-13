"""The 12-month structural rule (task 8.3 of add-product-ordering).

Spec scenario: *"An order open for over 12 months stays valid"* — an order
MUST NOT be force-closed or aged out because of its duration; an order open
for more than 12 months remains valid and trackable. The design (D5) makes
this **structural**: there is no TTL, no expiry column, no sweeper and no
aging logic anywhere — the rule holds by construction, not by a timer.

Two independent legs (the test-engineer's own, not the developer's):

1. **Structural (schema assertion):** no ``product_order*`` migration nor
   outbox file declares a TTL / expiry / aging / closure / retention column.
   A migration that aged orders out would fail this assertion.
2. **Integration (read path):** an order seeded with ``created_at`` more than
   12 months ago reads back through the **real** router with its current
   state, and reports no expiry, closure or error — and still appears in the
   collection.

The integration leg runs against the in-memory DSQL fake through the real
handler (no AWS); the real-AWS confirmation is the deploy-gated task 8.4.

(req: product-ordering › ProductOrder state machine follows TMF622 — "An
order open for over 12 months stays valid"; design › §2, §12; threat-model
T-16.)
"""

from __future__ import annotations

import os
import re
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]

# Make the contract harness (and the service it drives) importable.
sys.path.insert(0, str(ROOT / "tests" / "contract"))

from product_ordering_wsgi import (
    ACTIVE_VERSION_ID,
    IDEMPOTENCY_TABLE,
    call,
    dsql,
    idempotency_table_env,
    reset_harness,
)

#: The contract harness sets fake AWS credentials via ``os.environ.setdefault``
#: at import (``AWS_ACCESS_KEY_ID``/``AWS_SECRET_ACCESS_KEY`` = "testing", for
#: its moto-backed flows). **Env credentials take precedence over the
#: profile** — so in a combined run (this module + the cloud suites in one
#: process) every later real AWS call would be signed with the fake credentials
#: and fail ``UnrecognizedClientException`` (board m-1437 final-run triage).
#: Scope the pollution to this module: clear it right after the import, and
#: re-apply the fake credentials for this module's tests only (the fixture
#: below preserves any real env credentials and restores them afterwards).
_AWS_ENV_KEYS = ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN")
for _k in _AWS_ENV_KEYS:
    if os.environ.get(_k) == "testing":
        os.environ.pop(_k, None)


@pytest.fixture(scope="module", autouse=True)
def _scoped_testing_credentials() -> Any:
    """This module's moto-backed tests run under the harness's fake
    credentials (the historical process-wide behavior, now module-scoped);
    real env credentials are preserved and restored afterwards."""
    saved = {k: os.environ.pop(k, None) for k in _AWS_ENV_KEYS}
    os.environ["AWS_ACCESS_KEY_ID"] = "testing"
    os.environ["AWS_SECRET_ACCESS_KEY"] = "testing"
    yield
    for k, v in saved.items():
        if v is not None:
            os.environ[k] = v
        else:
            os.environ.pop(k, None)


BASE = "/tmf-api/productOrderingManagement/v5"
COLLECTION = f"{BASE}/productOrder"

MIGRATIONS_DIR = ROOT / "services" / "product-ordering" / "migrations"
OUTBOX_DIR = ROOT / "services" / "product-ordering" / "outbox"

#: Column-name fragments that would age an order out. The 12-month rule is
#: structural (D5): none of these may appear as a column in any migration.
_FORBIDDEN = re.compile(
    r"\b(ttl|time_to_live|expires?|expiry|expired_at|expire_at|aged_out|"
    r"aging|closed_at|closes_at|close_date|retention|retention_days|purge|"
    r"purge_after|delete_after|auto_delete)\b",
    re.IGNORECASE,
)

#: 12 months + a margin — the order is unambiguously "open for over 12
#: months".
_OVER_12_MONTHS = timedelta(days=365 + 60)


def _strip_comments(sql: str) -> str:
    """Remove ``--`` line comments so a comment cannot mask a column."""
    return re.sub(r"--[^\n]*", "", sql)


def _clear_idempotency_table() -> None:
    import boto3

    client = boto3.client("dynamodb", region_name="us-east-2")
    table = os.environ["IDEMPOTENCY_TABLE_NAME"]
    desc = client.describe_table(TableName=table)["Table"]
    key_attrs = [k["AttributeName"] for k in desc["KeySchema"]]
    start_key: dict | None = None
    while True:
        resp = client.scan(
            TableName=table, **({"ExclusiveStartKey": start_key} if start_key else {})
        )
        for item in resp.get("Items", []):
            client.delete_item(TableName=table, Key={a: item[a] for a in key_attrs})
        start_key = resp.get("LastEvaluatedKey")
        if not start_key:
            break


@pytest.fixture(scope="module", autouse=True)
def _moto_idempotency_table() -> Any:
    """A moto-backed DynamoDB idempotency table for the whole module."""
    import boto3
    from moto import mock_aws

    with idempotency_table_env(), mock_aws():
        boto3.client("dynamodb", region_name="us-east-2").create_table(
            TableName=IDEMPOTENCY_TABLE,
            KeySchema=[{"AttributeName": "id", "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": "id", "AttributeType": "S"}],
            BillingMode="PAY_PER_REQUEST",
        )
        yield


@pytest.fixture(autouse=True)
def _isolate_operation_state() -> None:
    reset_harness()
    _clear_idempotency_table()


# ===========================================================================
# Leg 1 — structural: no TTL / expiry / aging column in any migration
# ===========================================================================


def test_12month__no_migration_declares_a_ttl_or_expiry_column() -> None:
    """The 12-month rule is structural: no migration may age orders out."""
    migration_files = sorted(MIGRATIONS_DIR.glob("*.sql"))
    assert migration_files, "no migration files found — the scan is vacuous"
    offenders: list[str] = []
    for path in migration_files:
        body = _strip_comments(path.read_text(encoding="utf-8"))
        match = _FORBIDDEN.search(body)
        if match:
            offenders.append(f"{path.name}: {match.group(0)!r}")
    assert not offenders, (
        "the 12-month rule is structural (D5) — no product_order* migration "
        f"may declare a TTL/expiry/aging column, found: {offenders}"
    )


def test_12month__no_outbox_file_declares_a_ttl_or_expiry_column() -> None:
    """The outbox files carry no aging column either."""
    outbox_files = sorted(OUTBOX_DIR.glob("*.sql"))
    assert outbox_files, "no outbox files found — the scan is vacuous"
    offenders: list[str] = []
    for path in outbox_files:
        body = _strip_comments(path.read_text(encoding="utf-8"))
        match = _FORBIDDEN.search(body)
        if match:
            offenders.append(f"{path.name}: {match.group(0)!r}")
    assert not offenders, f"no outbox file may declare a TTL/expiry column: {offenders}"


def test_12month__product_order_table_has_no_expiry_column_in_its_ddl() -> None:
    """The ``product_order`` DDL itself carries no expiry-like column."""
    ddl = (MIGRATIONS_DIR / "0001_product_order.sql").read_text(encoding="utf-8")
    # Every column definition line in the CREATE TABLE.
    column_lines = [
        line.strip()
        for line in ddl.splitlines()
        if line.strip()
        and not line.strip().startswith(("--", "CREATE", "CONSTRAINT", ")"))
    ]
    for line in column_lines:
        column_name = line.split()[0].lower()
        assert not _FORBIDDEN.search(column_name), (
            f"product_order column {column_name!r} looks like an expiry column"
        )


# ===========================================================================
# Leg 2 — integration: an order open > 12 months reads back valid
# ===========================================================================


def _create_in_progress_order() -> str:
    """Create an order and advance it to inProgress; return its id."""
    created = call(
        "POST",
        COLLECTION,
        headers={"Idempotency-Key": "key-12month"},
        json_body={
            "@type": "ProductOrder",
            "externalId": [
                {
                    "@type": "ExternalIdentifier",
                    "owner": "cpq-simulator",
                    "externalIdentifierType": "ProductOrder",
                    "id": "ext-12month",
                }
            ],
            "productOrderItem": [
                {
                    "id": "1",
                    "action": "add",
                    "product": {
                        "@type": "Product",
                        "productSpecification": {
                            "id": ACTIVE_VERSION_ID,
                            "version": "1",
                            "@type": "ProductSpecificationRef",
                        },
                        "productCharacteristic": [
                            {
                                "name": "bandwidthMbps",
                                "valueType": "integer",
                                "value": 1000,
                            }
                        ],
                    },
                }
            ],
        },
    )
    assert created.status == 201
    order_id = str(created.body["id"])
    report = call(
        "POST",
        f"{COLLECTION}/{order_id}/fulfillmentStatusReport",
        headers={"Idempotency-Key": "key-12month-report"},
        json_body={"signal": "firstActivity"},
    )
    assert report.status == 200
    assert report.body["state"] == "inProgress"
    return order_id


def _age_order(order_id: str) -> datetime:
    """Set the order's ``created_at`` to over 12 months ago; return it."""
    old = datetime.now(UTC) - _OVER_12_MONTHS
    dsql().execute(
        "UPDATE product_order SET created_at = %s WHERE id = %s",
        (old, order_id),
    )
    return old


def test_12month__order_open_over_12_months_reads_back_valid() -> None:
    """Scenario: An order open for over 12 months stays valid."""
    order_id = _create_in_progress_order()
    old = _age_order(order_id)

    read = call("GET", f"{COLLECTION}/{order_id}")
    assert read.status == 200, "an old order is still readable (not expired)"
    body = read.body
    assert body["state"] == "inProgress", "the current state is returned"
    assert body["id"] == order_id
    # No expiry, closure or error is reported.
    for forbidden_key in (
        "expiresAt",
        "expiry",
        "expiredAt",
        "closedAt",
        "closeDate",
        "agedOut",
        "error",
    ):
        assert forbidden_key not in body, f"no {forbidden_key!r} on an old order"
    # The creationDate reflects the (old) creation — it is not rewritten.
    from datetime import datetime as _dt

    assert _dt.fromisoformat(body["creationDate"]) == old


def test_12month__order_open_over_12_months_still_in_the_collection() -> None:
    """An old order is still listed (trackable), not dropped by any sweeper."""
    order_id = _create_in_progress_order()
    _age_order(order_id)

    listed = call("GET", COLLECTION)
    assert listed.status == 200
    listed_ids = {item["id"] for item in listed.body}
    assert order_id in listed_ids, "the old order is still in the collection"
    # And filterable by its state.
    filtered = call("GET", f"{COLLECTION}?state=inProgress")
    assert order_id in {item["id"] for item in filtered.body}


def test_12month__cancelling_an_old_order_still_works() -> None:
    """Age does not block the state machine: an old order cancels normally."""
    order_id = _create_in_progress_order()
    _age_order(order_id)

    cancel = call(
        "POST",
        f"{BASE}/cancelProductOrder",
        headers={"Idempotency-Key": "key-12month-cancel"},
        json_body={
            "@type": "CancelProductOrder",
            "productOrder": {"@type": "ProductOrderRef", "id": order_id},
            "cancellationReason": "Customer withdrew the request",
        },
    )
    assert cancel.status == 201, "an old order can still be cancelled"
    read = call("GET", f"{COLLECTION}/{order_id}")
    assert read.body["state"] == "pendingCancellation"

"""Unit tests for add-catalog-effective-dates-and-promotion task 8.1: the
product-catalog expiry sweep.

Invoked directly on the in-memory DSQL + fake publisher — no AWS. Covers the
expired ``active`` retirement (exactly one event), the non-active / non-expired
skip, overlapping-run idempotency and the no-content-change guarantee.
"""

from __future__ import annotations

import json
import uuid
from typing import Any

from product_catalog_principals import CATALOG_MANAGER  # noqa: F401  (auth unused)

from product_catalog import repository, router, sweep  # noqa: F401  (router imported for parity)

PAST = "2020-01-01T00:00:00+00:00"
FUTURE = "2030-01-01T00:00:00+00:00"


def _seed_spec(
    dsql: Any,
    *,
    spec_id: str | None = None,
    family_key: str = "family-a",
    version_number: int = 1,
    environment: str = "dev",
    lifecycle_status: str = "active",
    valid_to: str | None = None,
) -> str:
    spec_id = spec_id or str(uuid.uuid4())
    row: dict[str, Any] = {
        "id": spec_id,
        "family_key": family_key,
        "family_name": "Family A",
        "version_number": version_number,
        "name": "Spec A",
        "description": "desc",
        "lifecycle_status": lifecycle_status,
        "environment": environment,
        "created_at": "2026-12-05T10:00:00+00:00",
        "updated_at": "2026-12-05T10:00:00+00:00",
    }
    if valid_to is not None:
        row["valid_to"] = valid_to
    dsql.seed("product_specification", [row])
    return spec_id


def _specs(dsql: Any) -> list[dict[str, Any]]:
    return list(dsql.tables.get("product_specification", []))


def _spec_by_id(dsql: Any, spec_id: str) -> dict[str, Any]:
    return next(r for r in _specs(dsql) if r["id"] == spec_id)


def test_expired_active_version_is_retired_with_one_event(
    dsql: Any, publisher: Any
) -> None:
    # Spec scenario: "An expired active version is retired by maintenance".
    expired_id = _seed_spec(dsql, lifecycle_status="active", valid_to=PAST)
    result = sweep.handler({}, None)
    assert result["statusCode"] == 200
    body = json.loads(result["body"])
    assert body["retired"] == 1
    assert body["skipped"] == 0
    # The version is retired.
    assert _spec_by_id(dsql, expired_id)["lifecycle_status"] == "retired"
    # Exactly one state-change event (retired), subject = version id.
    assert len(publisher.published) == 1
    envelope = publisher.published[0]
    assert envelope["subject"] == expired_id
    assert (
        envelope["data"]["event"]["productSpecification"]["lifecycleStatus"]
        == "retired"
    )
    # The audit row (expiryRetired, actor product-catalog-sweep/system).
    audit_rows = list(dsql.tables.get("product_catalog_audit_record", []))
    assert len(audit_rows) == 1
    assert audit_rows[0]["action"] == "expiryRetired"
    assert audit_rows[0]["actor_id"] == "product-catalog-sweep"
    assert audit_rows[0]["actor_type"] == "system"


def test_non_expired_and_non_active_versions_untouched(
    dsql: Any, publisher: Any
) -> None:
    # Spec scenario: "Expiry maintenance ignores non-active versions".
    future_active = _seed_spec(dsql, lifecycle_status="active", valid_to=FUTURE)
    null_valid_to_active = _seed_spec(dsql, lifecycle_status="active", valid_to=None)
    retired_expired = _seed_spec(dsql, lifecycle_status="retired", valid_to=PAST)
    test_expired = _seed_spec(
        dsql, environment="test", lifecycle_status="active", valid_to=PAST
    )
    result = sweep.handler({}, None)
    body = json.loads(result["body"])
    # The test-environment expired active version IS retired (the sweep is not
    # environment-scoped); the dev future/null-active and retired are not.
    assert body["retired"] == 1
    assert _spec_by_id(dsql, future_active)["lifecycle_status"] == "active"
    assert _spec_by_id(dsql, null_valid_to_active)["lifecycle_status"] == "active"
    assert _spec_by_id(dsql, retired_expired)["lifecycle_status"] == "retired"
    assert _spec_by_id(dsql, test_expired)["lifecycle_status"] == "retired"
    # Exactly one event (the test-env version).
    assert len(publisher.published) == 1


def test_overlapping_runs_are_idempotent(dsql: Any, publisher: Any) -> None:
    # A re-run is a no-op: the conditional update matches 0 rows the second
    # time — exactly one retirement, exactly one event.
    expired_id = _seed_spec(dsql, lifecycle_status="active", valid_to=PAST)
    first = sweep.handler({}, None)
    assert json.loads(first["body"])["retired"] == 1
    published_after_first = len(publisher.published)

    second = sweep.handler({}, None)
    assert json.loads(second["body"])["retired"] == 0
    assert json.loads(second["body"])["skipped"] == 0
    # No additional event or audit row on the re-run.
    assert len(publisher.published) == published_after_first
    assert len(list(dsql.tables.get("product_catalog_audit_record", []))) == 1
    assert _spec_by_id(dsql, expired_id)["lifecycle_status"] == "retired"


def test_retirement_does_not_alter_content(dsql: Any, publisher: Any) -> None:
    # Spec scenario: "An in-flight order keeps the version content it started
    # with" — retirement writes no child rows; the content is unchanged.
    spec_id = _seed_spec(dsql, lifecycle_status="active", valid_to=PAST)
    dsql.seed(
        "product_characteristic",
        [
            {
                "id": str(uuid.uuid4()),
                "specification_id": spec_id,
                "name": "bandwidth",
                "value_type": "string",
                "required": True,
                "min_cardinality": 0,
                "max_cardinality": 1,
                "value_constraints": "{}",
            }
        ],
    )
    sweep.handler({}, None)
    assert _spec_by_id(dsql, spec_id)["lifecycle_status"] == "retired"
    # The characteristic row is untouched.
    chars = list(dsql.tables.get("product_characteristic", []))
    assert len(chars) == 1
    assert chars[0]["name"] == "bandwidth"


def test_multiple_expired_versions_retired_in_one_run(
    dsql: Any, publisher: Any
) -> None:
    id1 = _seed_spec(dsql, family_key="family-a", version_number=1, valid_to=PAST)
    id2 = _seed_spec(dsql, family_key="family-b", version_number=1, valid_to=PAST)
    result = sweep.handler({}, None)
    body = json.loads(result["body"])
    assert body["retired"] == 2
    assert _spec_by_id(dsql, id1)["lifecycle_status"] == "retired"
    assert _spec_by_id(dsql, id2)["lifecycle_status"] == "retired"
    assert len(publisher.published) == 2


# -- D-1 regression (smoke 12.2): the first-batch keyset cursor ---------------

_FIRST_ID = "00000000-0000-4000-8000-000000000001"
_SECOND_ID = "00000000-0000-4000-8000-000000000002"


def _seed_two_expired(dsql: Any) -> None:
    _seed_spec(dsql, spec_id=_FIRST_ID, family_key="family-a", valid_to=PAST)
    _seed_spec(
        dsql,
        spec_id=_SECOND_ID,
        family_key="family-b",
        version_number=1,
        valid_to=PAST,
    )


def test_first_batch_omits_the_keyset_predicate(dsql: Any) -> None:
    # The first batch must NOT run ``id > %s`` with an empty cursor — '' is
    # not a valid uuid on real DSQL (InvalidTextRepresentation). The first
    # page omits the predicate; the fake's string comparison would mask the
    # defect, so the executed SQL text is the regression guard.
    _seed_two_expired(dsql)
    batch = repository.query_expired_batch(dsql, cursor=None, limit=10)
    assert [spec["id"] for spec in batch] == [_FIRST_ID, _SECOND_ID]
    sweep_queries = [
        (sql, params)
        for sql, params in dsql.executed
        if "product_specification" in sql and "valid_to <= now()" in sql
    ]
    assert len(sweep_queries) == 1
    sql, params = sweep_queries[0]
    assert "id >" not in sql  # no keyset predicate on the first page
    assert params == (10,)


def test_subsequent_batches_are_keyset_paginated(dsql: Any) -> None:
    # After the first page, pagination stays keyset on the last row's id.
    _seed_two_expired(dsql)
    first = repository.query_expired_batch(dsql, cursor=None, limit=1)
    assert [spec["id"] for spec in first] == [_FIRST_ID]
    second = repository.query_expired_batch(dsql, cursor=_FIRST_ID, limit=10)
    assert [spec["id"] for spec in second] == [_SECOND_ID]
    keyset_queries = [
        (sql, params) for sql, params in dsql.executed if "id > %s" in sql
    ]
    assert len(keyset_queries) == 1
    assert keyset_queries[0][1] == (_FIRST_ID, 10)

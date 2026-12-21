"""Unit tests for add-catalog-effective-dates-and-promotion task 8.2: the
service-catalog expiry sweep + the reference-guard.

Invoked directly on the in-memory SQL engine + fake publisher — no AWS. Covers
the expired ``active`` retirement (exactly one event), the non-active /
non-expired skip, the reference-guard (an active rule in the same environment
targets the spec → skip, no event), the same-environment scoping (a dev rule
does not guard a ``test`` spec) and overlapping-run idempotency.
"""

from __future__ import annotations

import json
import uuid
from typing import Any

from sc_fakedb import FakeDSQL

from service_catalog import repository, sweep

PAST = "2020-01-01T00:00:00+00:00"
FUTURE = "2030-01-01T00:00:00+00:00"


def _seed_spec(
    dsql: FakeDSQL,
    *,
    spec_id: str | None = None,
    family_key: str = "family-a",
    version_number: int = 1,
    environment: str = "dev",
    lifecycle_status: str = "active",
    valid_to: str | None = None,
    service_role: str = "CFS",
) -> str:
    spec_id = spec_id or str(uuid.uuid4())
    row: dict[str, Any] = {
        "id": spec_id,
        "family_key": family_key,
        "family_name": "Family A",
        "version_number": version_number,
        "name": "Spec A",
        "description": "desc",
        "service_role": service_role,
        "lifecycle_status": lifecycle_status,
        "fulfillment_pattern_id": None,
        "row_version": 0,
        "created_at": "2026-12-05T10:00:00+00:00",
        "updated_at": "2026-12-05T10:00:00+00:00",
        "environment": environment,
        "valid_from": None,
        "valid_to": valid_to,
    }
    dsql.seed("service_catalog_spec", [row])
    return spec_id


def _seed_rule(dsql: FakeDSQL, *, environment: str = "dev", spec_id: str) -> str:
    """An active rule in ``environment`` targeting ``spec_id``."""
    rule_id = str(uuid.uuid4())
    dsql.seed(
        "service_catalog_rule",
        [
            {
                "id": rule_id,
                "product_spec_id": "ps-1",
                "version_number": 1,
                "lifecycle_status": "active",
                "condition_version": "1",
                "condition": [],
                "row_version": 0,
                "created_at": "2026-12-05T10:00:00+00:00",
                "updated_at": "2026-12-05T10:00:00+00:00",
                "environment": environment,
            }
        ],
    )
    dsql.seed(
        "service_catalog_rule_target",
        [
            {
                "id": str(uuid.uuid4()),
                "rule_id": rule_id,
                "position": 0,
                "spec_id": spec_id,
                "service_role": "CFS",
                "multiplicity": "perItem",
                "mappings": [],
                "product_link_check": "linked",
            }
        ],
    )
    return rule_id


def _specs(dsql: FakeDSQL) -> list[dict[str, Any]]:
    return list(dsql.tables.get("service_catalog_spec", []))


def _spec_by_id(dsql: FakeDSQL, spec_id: str) -> dict[str, Any]:
    return next(r for r in _specs(dsql) if r["id"] == spec_id)


def test_expired_active_version_is_retired_with_one_event(
    dsql: FakeDSQL, publisher: Any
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
        envelope["data"]["event"]["serviceSpecification"]["lifecycleStatus"]
        == "retired"
    )
    # The audit row (expiryRetired, actor service-catalog-sweep/system).
    audit_rows = list(dsql.tables.get("service_catalog_audit_record", []))
    assert len(audit_rows) == 1
    assert audit_rows[0]["action"] == "expiryRetired"
    assert audit_rows[0]["actor_id"] == "service-catalog-sweep"
    assert audit_rows[0]["actor_type"] == "system"


def test_non_expired_and_non_active_versions_untouched(
    dsql: FakeDSQL, publisher: Any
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


def test_expired_spec_used_by_active_rule_is_not_retired(
    dsql: FakeDSQL, publisher: Any
) -> None:
    # Spec scenario: "An expired specification used by an active rule is not
    # retired" — the reference-guard skips it (counted as ExpirySweepSkipped).
    expired_id = _seed_spec(dsql, lifecycle_status="active", valid_to=PAST)
    _seed_rule(dsql, environment="dev", spec_id=expired_id)
    result = sweep.handler({}, None)
    body = json.loads(result["body"])
    # The candidate is skipped (guarded by an active dev rule).
    assert body["retired"] == 0
    assert body["skipped"] == 1
    # The version remains active; no event is published for it.
    assert _spec_by_id(dsql, expired_id)["lifecycle_status"] == "active"
    assert len(publisher.published) == 0
    # No audit row.
    assert list(dsql.tables.get("service_catalog_audit_record", [])) == []


def test_reference_guard_same_environment_scoping(
    dsql: FakeDSQL, publisher: Any
) -> None:
    # A dev rule does NOT guard a test-environment spec: the test spec is
    # retired even though a dev rule targets it.
    test_expired = _seed_spec(
        dsql, environment="test", lifecycle_status="active", valid_to=PAST
    )
    _seed_rule(dsql, environment="dev", spec_id=test_expired)
    result = sweep.handler({}, None)
    body = json.loads(result["body"])
    # The test spec is retired (the dev rule is a different environment).
    assert body["retired"] == 1
    assert body["skipped"] == 0
    assert _spec_by_id(dsql, test_expired)["lifecycle_status"] == "retired"
    assert len(publisher.published) == 1


def test_reference_guard_inactive_rule_does_not_guard(
    dsql: FakeDSQL, publisher: Any
) -> None:
    # A retired rule does not guard the spec — the sweep retires it.
    expired_id = _seed_spec(dsql, lifecycle_status="active", valid_to=PAST)
    rule_id = _seed_rule(dsql, environment="dev", spec_id=expired_id)
    # Make the rule retired (not active).
    next(r for r in dsql.tables["service_catalog_rule"] if r["id"] == rule_id)[
        "lifecycle_status"
    ] = "retired"
    result = sweep.handler({}, None)
    body = json.loads(result["body"])
    assert body["retired"] == 1
    assert _spec_by_id(dsql, expired_id)["lifecycle_status"] == "retired"


def test_overlapping_runs_are_idempotent(dsql: FakeDSQL, publisher: Any) -> None:
    # A re-run is a no-op: the conditional update matches 0 rows the second
    # time — exactly one retirement, exactly one event.
    expired_id = _seed_spec(dsql, lifecycle_status="active", valid_to=PAST)
    first = sweep.handler({}, None)
    assert json.loads(first["body"])["retired"] == 1
    published_after_first = len(publisher.published)

    second = sweep.handler({}, None)
    assert json.loads(second["body"])["retired"] == 0
    assert json.loads(second["body"])["skipped"] == 0
    # Still exactly one event (no duplicate).
    assert len(publisher.published) == published_after_first
    assert _spec_by_id(dsql, expired_id)["lifecycle_status"] == "retired"


def test_retirement_never_alters_content(dsql: FakeDSQL, publisher: Any) -> None:
    # Spec scenario: "Decomposition of an in-flight order is unaffected by
    # expiry" — retirement writes no child rows (characteristics unchanged).
    expired_id = _seed_spec(dsql, lifecycle_status="active", valid_to=PAST)
    dsql.seed(
        "service_catalog_characteristic",
        [
            {
                "id": str(uuid.uuid4()),
                "spec_id": expired_id,
                "position": 0,
                "name": "bandwidthMbps",
                "value_type": "integer",
                "required": True,
                "min_value": 10,
                "max_value": 1000,
                "allowed_values": None,
            }
        ],
    )
    chars_before = list(dsql.tables.get("service_catalog_characteristic", []))
    sweep.handler({}, None)
    assert _spec_by_id(dsql, expired_id)["lifecycle_status"] == "retired"
    # The characteristic rows are untouched.
    assert list(dsql.tables.get("service_catalog_characteristic", [])) == chars_before


# -- D-1 regression (smoke 12.2): the first-batch keyset cursor ---------------

_FIRST_ID = "00000000-0000-4000-8000-000000000001"
_SECOND_ID = "00000000-0000-4000-8000-000000000002"


def _seed_two_expired(dsql: FakeDSQL) -> None:
    _seed_spec(dsql, spec_id=_FIRST_ID, family_key="family-a", valid_to=PAST)
    _seed_spec(
        dsql,
        spec_id=_SECOND_ID,
        family_key="family-b",
        version_number=1,
        valid_to=PAST,
    )


def test_first_batch_omits_the_keyset_predicate(dsql: FakeDSQL) -> None:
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
        if "service_catalog_spec" in sql and "valid_to <= now()" in sql
    ]
    assert len(sweep_queries) == 1
    sql, params = sweep_queries[0]
    assert "id >" not in sql  # no keyset predicate on the first page
    assert params == (10,)


def test_subsequent_batches_are_keyset_paginated(dsql: FakeDSQL) -> None:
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

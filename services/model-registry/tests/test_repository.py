"""Unit tests for the model-registry repository (task 2.2).

Driven against the in-memory ``FakeDSQL`` (real commit/rollback semantics,
no cluster) for: the duplicate-name/agent ``UniqueViolation`` propagation
(the handler maps it to the documented 409 — design §2), the merge-patch
update (only the addressed fields change), the state transition, the
delete-protection reference-check queries, the audit filters (newest first),
and the conditional outbox publish mark.
"""

from __future__ import annotations

from typing import Any

import psycopg
import pytest
from fakedb import FakeDSQL

from model_registry import repository


@pytest.fixture
def conn() -> FakeDSQL:
    return FakeDSQL()


def _insert_profile(
    conn: FakeDSQL, name: str = "reasoning", **overrides: Any
) -> dict[str, Any]:
    fields: dict[str, Any] = {
        "name": name,
        "provider": "openai",
        "base_url": "https://api.openai.com/v1",
        "model_id": "gpt-4o",
        "auth_type": "apiKey",
        "secret_reference": "arn:aws:secretsmanager:us-east-2:111122223333:secret:galaxy-model-openai-a1b2c3",
        "timeout_seconds": 60,
        "max_tokens": 4096,
        "fallback_profile_name": None,
    }
    fields.update(overrides)
    with conn.transaction():
        return repository.insert_profile(conn, **fields)


# --------------------------------------------------------------------------
# Profiles
# --------------------------------------------------------------------------


def test_insert_profile_returns_the_row(conn: FakeDSQL) -> None:
    row = _insert_profile(conn)
    assert row["name"] == "reasoning"
    assert row["state"] == "active"
    assert row["provider"] == "openai"
    assert row["timeout_seconds"] == 60
    assert row["fallback_profile_name"] is None


def test_duplicate_profile_name_propagates_unique_violation(conn: FakeDSQL) -> None:
    """The natural-key duplicate (design §2): the UniqueViolation aborts the
    transaction and propagates — it is NOT retried and NOT converted inside
    the aborted transaction; the handler maps it to the 409."""
    _insert_profile(conn, "reasoning")
    conn._unique_violation_on = "INSERT INTO model_registry_profile"
    with pytest.raises(psycopg.errors.UniqueViolation), conn.transaction():
        repository.insert_profile(
            conn,
            name="reasoning",
            provider="anthropic",
            base_url="https://api.anthropic.com",
            model_id="claude",
            auth_type="apiKey",
            secret_reference="arn:aws:secretsmanager:us-east-2:111122223333:secret:galaxy-model-anthropic-x",
            timeout_seconds=30,
            max_tokens=2048,
            fallback_profile_name=None,
        )
    # The aborted transaction stored nothing (rollback semantics).
    assert len(conn.tables["model_registry_profile"]) == 1


def test_get_profile_by_id_and_name(conn: FakeDSQL) -> None:
    row = _insert_profile(conn)
    assert repository.get_profile_by_id(conn, str(row["id"]))["name"] == "reasoning"
    assert repository.get_profile_by_name(conn, "reasoning")["id"] == row["id"]
    assert repository.get_profile_by_name(conn, "turbo") is None
    assert (
        repository.get_profile_by_id(conn, "00000000-0000-0000-0000-000000000000")
        is None
    )


def test_list_profiles_filters_and_pages(conn: FakeDSQL) -> None:
    _insert_profile(conn, "reasoning")
    _insert_profile(conn, "fast", provider="anthropic")
    # Seed an inactive profile directly (the insert path always starts active).
    conn.seed(
        "model_registry_profile",
        [
            {
                "id": "11111111-1111-1111-1111-111111111111",
                "name": "off",
                "provider": "anthropic",
                "base_url": "https://api.anthropic.com",
                "model_id": "claude",
                "auth_type": "apiKey",
                "secret_reference": "galaxy-model-off",
                "timeout_seconds": 30,
                "max_tokens": 2048,
                "fallback_profile_name": None,
                "state": "inactive",
                "created_at": "2026-12-08T10:00:00+00:00",
                "updated_at": "2026-12-08T10:00:00+00:00",
            }
        ],
    )
    total, rows = repository.list_profiles(conn)
    assert total == 3
    total, rows = repository.list_profiles(conn, state="inactive")
    assert total == 1 and rows[0]["name"] == "off"
    total, rows = repository.list_profiles(conn, provider="anthropic")
    assert total == 2
    total, rows = repository.list_profiles(conn, offset=1, limit=1)
    assert total == 3 and len(rows) == 1


def test_update_profile_changes_only_the_addressed_fields(conn: FakeDSQL) -> None:
    row = _insert_profile(conn)
    updated = repository.update_profile(
        conn, str(row["id"]), {"modelId": "gpt-4.1", "timeoutSeconds": 90}
    )
    assert updated is not None
    assert updated["model_id"] == "gpt-4.1"
    assert updated["timeout_seconds"] == 90
    # Every other field is unchanged (spec: update changes only the addressed
    # fields).
    assert updated["name"] == "reasoning"
    assert updated["provider"] == "openai"
    assert updated["base_url"] == "https://api.openai.com/v1"
    assert updated["auth_type"] == "apiKey"
    assert updated["max_tokens"] == 4096
    assert updated["state"] == "active"


def test_update_profile_missing_row_returns_none(conn: FakeDSQL) -> None:
    assert (
        repository.update_profile(
            conn, "11111111-1111-1111-1111-111111111111", {"modelId": "x"}
        )
        is None
    )


def test_set_profile_state(conn: FakeDSQL) -> None:
    row = _insert_profile(conn)
    updated = repository.set_profile_state(
        conn, str(row["id"]), "inactive", expected_state="active"
    )
    assert updated is not None and updated["state"] == "inactive"
    assert (
        repository.set_profile_state(
            conn,
            "11111111-1111-1111-1111-111111111111",
            "active",
            expected_state="active",
        )
        is None
    )


def test_set_profile_state_guard_rejects_a_stale_expected_state(
    conn: FakeDSQL,
) -> None:
    """review-code-4: the guarded transition matches only while the state is
    the expected one — a stale ``expected_state`` (a concurrent transition
    already moved it) matches zero rows and returns None, so the caller never
    writes a second transition."""
    row = _insert_profile(conn)  # state = active
    # A concurrent transition already moved it to inactive.
    repository.set_profile_state(
        conn, str(row["id"]), "inactive", expected_state="active"
    )
    # The stale reader (expected active) matches nothing.
    assert (
        repository.set_profile_state(
            conn, str(row["id"]), "inactive", expected_state="active"
        )
        is None
    )
    # The row is unchanged (still inactive, one transition only).
    current = repository.get_profile_by_id(conn, str(row["id"]))
    assert current is not None and current["state"] == "inactive"


def test_delete_profile(conn: FakeDSQL) -> None:
    row = _insert_profile(conn)
    assert repository.delete_profile(conn, str(row["id"])) is True
    assert repository.get_profile_by_id(conn, str(row["id"])) is None
    assert repository.delete_profile(conn, str(row["id"])) is False


# --------------------------------------------------------------------------
# Bindings
# --------------------------------------------------------------------------


def _insert_binding(
    conn: FakeDSQL, agent: str = "order-intake", profile: str = "reasoning"
) -> dict[str, Any]:
    with conn.transaction():
        return repository.insert_binding(conn, agent=agent, profile_name=profile)


def test_insert_binding_returns_the_row(conn: FakeDSQL) -> None:
    row = _insert_binding(conn)
    assert row["agent"] == "order-intake"
    assert row["profile_name"] == "reasoning"


def test_duplicate_agent_propagates_unique_violation(conn: FakeDSQL) -> None:
    _insert_binding(conn)
    conn._unique_violation_on = "INSERT INTO model_registry_binding"
    with pytest.raises(psycopg.errors.UniqueViolation), conn.transaction():
        repository.insert_binding(conn, agent="order-intake", profile_name="fast")
    assert len(conn.tables["model_registry_binding"]) == 1


def test_get_and_list_bindings(conn: FakeDSQL) -> None:
    row = _insert_binding(conn)
    _insert_binding(conn, agent="catalog-design", profile="fast")
    assert repository.get_binding_by_id(conn, str(row["id"]))["agent"] == "order-intake"
    total, rows = repository.list_bindings(conn, agent="order-intake")
    assert total == 1 and rows[0]["profile_name"] == "reasoning"
    total, rows = repository.list_bindings(conn)
    assert total == 2


def test_update_binding_profile_name_is_the_rebind(conn: FakeDSQL) -> None:
    row = _insert_binding(conn)
    updated = repository.update_binding_profile_name(conn, str(row["id"]), "fast")
    assert updated is not None
    assert updated["profile_name"] == "fast"
    # The agent is immutable (D5) — the UPDATE never touches it.
    assert updated["agent"] == "order-intake"
    assert (
        repository.update_binding_profile_name(
            conn, "11111111-1111-1111-1111-111111111111", "fast"
        )
        is None
    )


def test_delete_binding(conn: FakeDSQL) -> None:
    row = _insert_binding(conn)
    assert repository.delete_binding(conn, str(row["id"])) is True
    assert repository.get_binding_by_id(conn, str(row["id"])) is None


# --------------------------------------------------------------------------
# Delete-protection reference checks (design §2)
# --------------------------------------------------------------------------


def test_bindings_referencing_profile(conn: FakeDSQL) -> None:
    _insert_binding(conn, agent="order-intake", profile="reasoning")
    _insert_binding(conn, agent="catalog-design", profile="fast")
    referencing = repository.bindings_referencing_profile(conn, "reasoning")
    assert [row["agent"] for row in referencing] == ["order-intake"]
    assert repository.bindings_referencing_profile(conn, "turbo") == []


def test_profiles_referencing_fallback(conn: FakeDSQL) -> None:
    _insert_profile(conn, "fast")
    _insert_profile(conn, "reasoning", fallback_profile_name="fast")
    referencing = repository.profiles_referencing_fallback(conn, "fast")
    assert [row["name"] for row in referencing] == ["reasoning"]
    assert repository.profiles_referencing_fallback(conn, "fast2") == []


# --------------------------------------------------------------------------
# Audit
# --------------------------------------------------------------------------


def _insert_audit(conn: FakeDSQL, **overrides: Any) -> dict[str, Any]:
    fields: dict[str, Any] = {
        "actor": "user-admin",
        "actor_kind": "user",
        "action": "profile.update",
        "target_type": "modelProfile",
        "target_id": "9c1f4a2e-0000-4000-8000-000000000001",
        "target_name": "reasoning",
        "changed_fields": [
            {"field": "modelId", "oldValue": "model-a", "newValue": "model-b"}
        ],
        "correlation_id": "corr-1",
    }
    fields.update(overrides)
    with conn.transaction():
        return repository.insert_audit(conn, **fields)


def test_insert_and_get_audit(conn: FakeDSQL) -> None:
    row = _insert_audit(conn)
    fetched = repository.get_audit_by_id(conn, str(row["id"]))
    assert fetched is not None
    assert fetched["actor"] == "user-admin"
    # jsonb comes back parsed (psycopg behaviour the fake mirrors).
    assert fetched["changed_fields"] == [
        {"field": "modelId", "oldValue": "model-a", "newValue": "model-b"}
    ]
    assert (
        repository.get_audit_by_id(conn, "11111111-1111-1111-1111-111111111111") is None
    )


def test_insert_audit_with_null_changed_fields(conn: FakeDSQL) -> None:
    row = _insert_audit(conn, changed_fields=None)
    assert repository.get_audit_by_id(conn, str(row["id"]))["changed_fields"] is None


def test_list_audit_filters_and_newest_first(conn: FakeDSQL) -> None:
    _insert_audit(conn, action="profile.create", target_id="id-1")
    _insert_audit(
        conn, action="binding.rebind", target_type="agentModelBinding", target_id="id-2"
    )
    _insert_audit(conn, action="profile.deactivate", target_id="id-1")
    total, rows = repository.list_audit(conn)
    assert total == 3
    # Newest first: the fake stores insertion order with equal created_at;
    # the DESC created_at + DESC id ordering is exercised by the SQL text.
    selects = [
        sql for sql, _ in conn.sql_for("FROM model_registry_audit") if "ORDER BY" in sql
    ]
    assert selects and "ORDER BY created_at DESC, id DESC" in selects[0]
    total, rows = repository.list_audit(conn, action="profile.create")
    assert total == 1 and rows[0]["action"] == "profile.create"
    total, rows = repository.list_audit(conn, target_type="agentModelBinding")
    assert total == 1 and rows[0]["target_id"] == "id-2"
    total, rows = repository.list_audit(conn, target_id="id-1")
    assert total == 2


# --------------------------------------------------------------------------
# Outbox publish mark (conditional)
# --------------------------------------------------------------------------


def test_mark_outbox_published_is_conditional(conn: FakeDSQL) -> None:
    """The publish mark is ``UPDATE … WHERE id = %s AND published_at IS NULL``
    — a second mark matches no row (OCC-safe by construction)."""
    conn.seed(
        "model_registry_outbox",
        [{"id": "row-1", "published_at": None}],
    )
    repository.mark_outbox_published(conn, "row-1")
    assert conn.tables["model_registry_outbox"][0]["published_at"] is not None
    sql = conn.sql_for("model_registry_outbox")[-1][0]
    assert "published_at IS NULL" in sql
    # A second mark on an already-published row matches nothing (the row is
    # unchanged — the fake's rowcount is 0).
    result = repository.mark_outbox_published(conn, "row-1")
    assert result is None
    second = conn.sql_for("model_registry_outbox")[-1][0]
    assert "published_at IS NULL" in second

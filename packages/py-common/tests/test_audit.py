"""Unit tests for galaxy_common.audit (add-entity-audit-trail task 3.1).

Covers the design › Shared library surface: the record shape, ``resolve_actor``
(all four paths, never anonymous), the TM-1-finalized redaction list implemented
verbatim (case-insensitive substring of every key name at any depth; ``[redacted]``
on both sides; addresses NOT redacted), the fail-closed secret guard (a
``SecretLeakError`` aborts before any row is built), the parameterized INSERT on
the caller's connection, and the per-component vocabulary constants cross-checked
against the three DDL CHECK enums (design › Data model).
"""

from __future__ import annotations

import json
from dataclasses import FrozenInstanceError
from typing import Any

import pytest
from fakes import FakeExecutor

from galaxy_common.audit import (
    ACTOR_TYPES,
    CATALOG_ACTIONS,
    CATALOG_ENVIRONMENTS,
    ORCHESTRATION_ACTIONS,
    ORCHESTRATION_ENTITY_TYPES,
    PRODUCT_CATALOG_ENTITY_TYPES,
    PRODUCT_ORDERING_ACTIONS,
    PRODUCT_ORDERING_ENTITY_TYPES,
    PROJECT_MANAGEMENT_ACTIONS,
    PROJECT_MANAGEMENT_ENTITY_TYPES,
    REDACTED_VALUE,
    REDACTION_FIELD_PATTERNS,
    SERVICE_CATALOG_ENTITY_TYPES,
    AuditEntry,
    AuditWriter,
    PatternRedactionClassifier,
    redact_values,
    resolve_actor,
)
from galaxy_common.auth import Caller
from galaxy_common.secrets import SecretLeakError

CORRELATION_ID = "corr-audit-1"


def _entry(**overrides: Any) -> AuditEntry:
    base: dict[str, Any] = {
        "entity_type": "productOrder",
        "entity_id": "po-1001",
        "action": "create",
        "actor_id": "user-1",
        "actor_type": "human",
        "correlation_id": CORRELATION_ID,
    }
    base.update(overrides)
    return AuditEntry(**base)


def _writer(table: str = "audit_record") -> AuditWriter:
    return AuditWriter(
        table,
        entity_types=PRODUCT_ORDERING_ENTITY_TYPES,
        actions=PRODUCT_ORDERING_ACTIONS,
    )


# --------------------------------------------------------------------------
# AuditEntry — record shape
# --------------------------------------------------------------------------


def test_entry_is_frozen_with_defaults() -> None:
    """The record shape is a frozen dataclass; order_id defaults to None."""
    entry = _entry()
    assert entry.order_id is None
    assert entry.old_values == {}
    assert entry.new_values == {}
    assert entry.context == {}
    with pytest.raises(FrozenInstanceError):
        entry.entity_id = "other"  # type: ignore[misc]


# --------------------------------------------------------------------------
# Redaction — the TM-1-finalized list, verbatim
# --------------------------------------------------------------------------


def test_pattern_list_carries_the_tm1_email_pattern() -> None:
    """The v1 list includes the 1.1 email pattern and the identity fields."""
    assert "email" in REDACTION_FIELD_PATTERNS
    for pattern in (
        "telephone",
        "phone",
        "mobile",
        "fax",
        "contactName",
        "contact_name",
    ):
        assert pattern in REDACTION_FIELD_PATTERNS
    for pattern in (
        "idNumber",
        "passport",
        "ssn",
        "taxId",
        "identityDocument",
        "nameOnDocument",
    ):
        assert pattern in REDACTION_FIELD_PATTERNS


def test_contact_email_redacted_both_sides_any_depth() -> None:
    """THE TM-1 case: contactEmail at any depth, on both old and new sides."""
    old = {"contact": {"contactEmail": "old.person@example.com"}}
    new = {"site": {"details": {"contactEmail": "new.person@example.com"}}}

    redacted_old = redact_values(old)
    redacted_new = redact_values(new)

    assert redacted_old["contact"]["contactEmail"] == REDACTED_VALUE
    assert redacted_new["site"]["details"]["contactEmail"] == REDACTED_VALUE
    # The real value appears nowhere in the redacted result.
    assert "old.person@example.com" not in str(redacted_old)
    assert "new.person@example.com" not in str(redacted_new)


def test_phone_extension_matched_via_substring() -> None:
    """phoneExtension matches the phone pattern by case-insensitive substring."""
    values = {
        "phoneExtension": "8042",
        "telephoneNumber": "+1 777",
        "mobilePhone": "+1 888",
        "faxNumber": "+1 999",
        "PHONE": "+1 555",  # case-insensitive
    }
    redacted = redact_values(values)
    for key in values:
        assert redacted[key] == REDACTED_VALUE, key


def test_email_substring_covers_billing_and_contact_emails() -> None:
    """The email pattern covers email/contactEmail/billingEmail (TM-1)."""
    values = {
        "email": "a@b.c",
        "contactEmail": "c@d.e",
        "billingEmail": "b@b.b",
        "Email": "upper@x.y",
    }
    redacted = redact_values(values)
    assert all(value == REDACTED_VALUE for value in redacted.values())


def test_identity_and_contact_name_fields_redacted() -> None:
    """Identity-document fields and contactName/contact_name are redacted."""
    values = {
        "idNumber": "X123",
        "passportNumber": "P9",
        "ssn": "000-00-0000",
        "taxId": "T-1",
        "identityDocument": {"type": "passport"},
        "nameOnDocument": "Jane Doe",
        "contactName": "Jane Doe",
        "contact_name": "John Doe",
    }
    redacted = redact_values(values)
    assert all(value == REDACTED_VALUE for value in redacted.values())


def test_addresses_are_not_redacted() -> None:
    """The demo decision: address values stay visible (no-address rule)."""
    values = {
        "address": {"street": "1 Main St", "city": "Columbus", "postalCode": "43004"},
        "geographicAddress": {"siteName": "site-a"},
        "streetName": "1 Main St",
    }
    redacted = redact_values(values)
    assert redacted == values  # nothing redacted


def test_non_pii_keys_untouched() -> None:
    """Ordinary business fields pass through unchanged."""
    values = {"quantity": 3, "state": "acknowledged", "itemKey": "po-1001-item-2"}
    assert redact_values(values) == values


def test_context_keys_are_redacted_too() -> None:
    """The redactor applies to context keys at any depth, not just old/new."""
    context = {"reason": {"contactEmail": "x@y.z", "reasonCode": "INVALID"}}
    redacted = redact_values(context)
    assert redacted["reason"]["contactEmail"] == REDACTED_VALUE
    assert redacted["reason"]["reasonCode"] == "INVALID"


def test_redaction_does_not_mutate_the_input() -> None:
    """redact_values returns a copy; the entry's own maps stay intact."""
    original = {"contact": {"contactEmail": "x@y.z"}}
    redact_values(original)
    assert original == {"contact": {"contactEmail": "x@y.z"}}


def test_injectable_classifier_replaces_the_builtin() -> None:
    """Change #9's data-driven classifications plug in via the protocol."""

    class _DataDriven:
        def should_redact(self, key: str) -> bool:
            return key == "internalRef"

    values = {"internalRef": "r-1", "contactEmail": "x@y.z"}
    redacted = redact_values(values, _DataDriven())
    assert redacted["internalRef"] == REDACTED_VALUE
    # The built-in email pattern is NOT applied when a classifier is injected.
    assert redacted["contactEmail"] == "x@y.z"


def test_pattern_classifier_is_injectable_via_writer() -> None:
    """AuditWriter accepts an injected classifier (design D3)."""
    writer = AuditWriter(
        "audit_record",
        entity_types=PRODUCT_ORDERING_ENTITY_TYPES,
        actions=PRODUCT_ORDERING_ACTIONS,
        classifier=PatternRedactionClassifier(("secretField",)),
    )
    conn = FakeExecutor()
    writer.write(
        conn,
        _entry(
            new_values={"secretField": "v", "contactEmail": "x@y.z"},
        ),
    )
    params = conn.executed[0][1]
    assert params is not None
    assert '"secretField": "[redacted]"' in str(params[8])
    # The built-in email pattern does not fire under the injected classifier.
    assert "x@y.z" in str(params[8])


# --------------------------------------------------------------------------
# Secret guard — fail-closed, row never built
# --------------------------------------------------------------------------


def test_secret_shaped_value_aborts_before_any_insert() -> None:
    """A secret-shaped value raises SecretLeakError; no row is ever inserted."""
    conn = FakeExecutor()
    writer = _writer()
    with pytest.raises(SecretLeakError):
        writer.write(
            conn,
            _entry(new_values={"note": "secret=SuperSecret123"}),
        )
    assert conn.executed == []


def test_secret_in_context_aborts() -> None:
    """The guard covers context as well as old/new values."""
    conn = FakeExecutor()
    writer = _writer()
    with pytest.raises(SecretLeakError):
        writer.write(conn, _entry(context={"detail": "password=hunter2secret"}))
    assert conn.executed == []


def test_secret_in_scalar_fields_aborts() -> None:
    """The guard covers the full row — entity_id and actor_id included."""
    conn = FakeExecutor()
    writer = _writer()
    with pytest.raises(SecretLeakError):
        writer.write(conn, _entry(entity_id="AKIA" + "A" * 16))
    assert conn.executed == []


def test_redaction_runs_before_the_guard() -> None:
    """A secret-shaped value under a redacted key is redacted, never stored.

    Proves the redact → guard ordering: the real value is replaced before
    ``assert_no_secrets`` sees the row, so the write proceeds with the marker.
    """
    conn = FakeExecutor()
    writer = _writer()
    writer.write(
        conn,
        _entry(old_values={"contactEmail": "Bearer abcdefghijklmnop"}),
    )
    params = conn.executed[0][1]
    assert params is not None
    assert REDACTED_VALUE in str(params[7])
    assert "abcdefghijklmnop" not in str(params)


# --------------------------------------------------------------------------
# resolve_actor — all four paths, never anonymous
# --------------------------------------------------------------------------


def test_resolve_actor_user() -> None:
    """kind == user → (sub, human)."""
    caller = Caller(kind="user", subject="user-42", roles=("orderOperations",))
    assert resolve_actor(caller, component="product-ordering") == ("user-42", "human")


def test_resolve_actor_client() -> None:
    """kind == client → (client_id, system) — subject IS the client_id (TM-01)."""
    caller = Caller(kind="client", subject="cpq-sim")
    assert resolve_actor(caller, component="product-ordering") == ("cpq-sim", "system")


def test_resolve_actor_no_caller_uses_component() -> None:
    """No caller (coordinator/sweeper/consumer) → (component id, system)."""
    assert resolve_actor(None, component="orchestration") == ("orchestration", "system")


def test_resolve_actor_fallback_wins_over_component() -> None:
    """The async consumer's configured identity attributes the submitting system."""
    result = resolve_actor(None, component="product-ordering", fallback="cpq-sim")
    assert result == ("cpq-sim", "system")


def test_resolve_actor_never_anonymous() -> None:
    """An empty component (or empty subject) raises — never anonymous."""
    with pytest.raises(ValueError):
        resolve_actor(None, component="")
    with pytest.raises(ValueError):
        resolve_actor(Caller(kind="user", subject=""), component="product-ordering")


# --------------------------------------------------------------------------
# Vocabulary constants — cross-checked against the three DDL CHECK enums
# (design › Data model; the migrations land in groups 4/5/6 with these exact
# CHECK vocabularies)
# --------------------------------------------------------------------------


def test_product_ordering_vocabularies_match_the_ddl_check_enums() -> None:
    assert PRODUCT_ORDERING_ENTITY_TYPES == frozenset(
        {"productOrder", "productOrderItem"}
    )
    assert PRODUCT_ORDERING_ACTIONS == frozenset(
        {"create", "update", "stateChange", "revise", "reject"}
    )


def test_project_management_vocabularies_match_the_ddl_check_enums() -> None:
    assert PROJECT_MANAGEMENT_ENTITY_TYPES == frozenset(
        {"projectSite", "projectTask", "raItem"}
    )
    assert PROJECT_MANAGEMENT_ACTIONS == frozenset({"create", "update", "stateChange"})


def test_orchestration_vocabularies_match_the_ddl_check_enums() -> None:
    # add-capability-registry: the entity_type vocabulary widened with
    # ``manualTask`` (orchestration audit CHECK 0032 and the contract
    # ``AuditEntityType`` enum stay in lock-step); actions are unchanged.
    assert ORCHESTRATION_ENTITY_TYPES == frozenset({"plan", "planItem", "manualTask"})
    # The 12-value action vocabulary INCLUDING cancel (the LLD refinement).
    assert ORCHESTRATION_ACTIONS == frozenset(
        {
            "stateChange",
            "retry",
            "skip",
            "compensate",
            "cancel",
            "jeopardyRaised",
            "jeopardyCleared",
            "revisionUntouched",
            "revisionAdded",
            "revisionAmended",
            "revisionCancelled",
            "revisionRejected",
        }
    )
    assert len(ORCHESTRATION_ACTIONS) == 12


def test_orchestration_writer_accepts_manual_task_state_change() -> None:
    """add-capability-registry: a ``manualTask`` ``stateChange`` entry validates
    against the orchestration vocabulary (the entity_type was widened; the
    action vocabulary is unchanged)."""
    writer = AuditWriter(
        "orchestration_audit_record",
        entity_types=ORCHESTRATION_ENTITY_TYPES,
        actions=ORCHESTRATION_ACTIONS,
    )
    conn = FakeExecutor()
    writer.write(
        conn,
        _entry(
            entity_type="manualTask",
            entity_id="mt-1",
            action="stateChange",
            order_id="ord-1",
            new_values={"state": "open"},
        ),
    )
    assert len(conn.executed) == 1
    sql, params = conn.executed[0]
    assert sql.startswith("INSERT INTO orchestration_audit_record (")
    assert params is not None
    assert params[0] == "manualTask"
    assert params[1] == "mt-1"
    assert params[2] == "ord-1"
    assert params[3] == "stateChange"
    assert json.loads(str(params[8])) == {"state": "open"}


def test_orchestration_writer_rejects_unknown_entity_type() -> None:
    """The widened vocabulary is still closed: an unknown entity type raises
    before any SQL."""
    writer = AuditWriter(
        "orchestration_audit_record",
        entity_types=ORCHESTRATION_ENTITY_TYPES,
        actions=ORCHESTRATION_ACTIONS,
    )
    conn = FakeExecutor()
    with pytest.raises(ValueError):
        writer.write(conn, _entry(entity_type="unknownEntity", action="stateChange"))
    assert conn.executed == []


def test_actor_type_vocabulary() -> None:
    assert ACTOR_TYPES == frozenset({"human", "system", "agent"})


# --------------------------------------------------------------------------
# AuditWriter — constructor validation and the parameterized INSERT
# --------------------------------------------------------------------------


def test_writer_rejects_invalid_table_names() -> None:
    """Same identifier regex as OutboxWriter, pinned to fullmatch (no \\n)."""
    for bad in (
        "Audit-Record",
        "audit record",
        "1table",
        "",
        "audit_record\n",  # trailing-newline acceptance is explicitly rejected
        "audit_record; DROP TABLE x",
        "schema.table",
    ):
        with pytest.raises(ValueError):
            AuditWriter(
                bad,
                entity_types=PRODUCT_ORDERING_ENTITY_TYPES,
                actions=PRODUCT_ORDERING_ACTIONS,
            )


def test_writer_accepts_valid_table_names() -> None:
    for good in ("audit_record", "project_audit_record", "orchestration_audit_record"):
        AuditWriter(
            good,
            entity_types=PRODUCT_ORDERING_ENTITY_TYPES,
            actions=PRODUCT_ORDERING_ACTIONS,
        )


def test_write_inserts_parameterized_on_the_callers_connection() -> None:
    """One INSERT on the caller's conn; every value parameterized, never in SQL."""
    conn = FakeExecutor()
    writer = _writer()
    writer.write(
        conn,
        _entry(
            order_id="ord-uuid-1",
            old_values={"state": "acknowledged"},
            new_values={"state": "inProgress"},
            context={"reasonCode": "OK"},
        ),
    )
    assert len(conn.executed) == 1
    sql, params = conn.executed[0]
    assert sql.startswith("INSERT INTO audit_record (")
    assert params is not None
    assert len(params) == 10
    assert params[0] == "productOrder"
    assert params[1] == "po-1001"
    assert params[2] == "ord-uuid-1"
    assert params[3] == "create"
    assert params[4] == "user-1"
    assert params[5] == "human"
    assert params[6] == CORRELATION_ID
    # jsonb columns are serialized JSON strings.
    assert json.loads(str(params[7])) == {"state": "acknowledged"}
    assert json.loads(str(params[8])) == {"state": "inProgress"}
    assert json.loads(str(params[9])) == {"reasonCode": "OK"}
    # No value is interpolated into the SQL text (§8.4 rule 10).
    assert "po-1001" not in sql
    assert "user-1" not in sql


def test_write_redacts_before_inserting() -> None:
    """The stored row carries [redacted]; the real value is nowhere."""
    conn = FakeExecutor()
    writer = _writer()
    writer.write(
        conn,
        _entry(
            old_values={"contact": {"contactEmail": "old@x.com"}},
            new_values={"contact": {"contactEmail": "new@x.com"}},
        ),
    )
    params = conn.executed[0][1]
    assert params is not None
    assert "old@x.com" not in str(params)
    assert "new@x.com" not in str(params)
    assert REDACTED_VALUE in str(params[7])
    assert REDACTED_VALUE in str(params[8])


def test_write_order_id_none_is_parameterized_as_null() -> None:
    """PM entries and reject-only orders carry order_id NULL."""
    conn = FakeExecutor()
    writer = _writer()
    writer.write(conn, _entry(order_id=None))
    params = conn.executed[0][1]
    assert params is not None
    assert params[2] is None


def test_write_validates_vocabularies_fail_closed() -> None:
    """Out-of-vocabulary entries raise ValueError before any SQL."""
    writer = _writer()
    conn = FakeExecutor()
    with pytest.raises(ValueError):
        writer.write(conn, _entry(entity_type="unknownEntity"))
    with pytest.raises(ValueError):
        writer.write(conn, _entry(action="explode"))
    with pytest.raises(ValueError):
        writer.write(conn, _entry(actor_type="robot"))
    assert conn.executed == []


# --------------------------------------------------------------------------
# AuditWriter.write_if_absent — the conditional INSERT (RC-AUD-1 fold, m-2139)
# --------------------------------------------------------------------------

#: The reject entry's natural-key fold predicate (the product-ordering
#: caller's shape — ``SELECT 1 FROM <table> WHERE …`` with %s placeholders).
_FOLD_SQL = (
    "SELECT 1 FROM audit_record "
    "WHERE entity_type = %s AND entity_id = %s AND action = %s "
    "AND context->>'reasonCode' = %s"
)
_FOLD_PARAMS = ("productOrder", "po-1001", "reject", "InvalidInput")


def test_write_if_absent_issues_one_conditional_parameterized_insert() -> None:
    """One statement: ``INSERT … SELECT %s… WHERE NOT EXISTS (fold)`` — the
    row values first, the fold predicate's params after; no value is
    interpolated into the SQL text."""
    conn = FakeExecutor()
    writer = _writer()
    writer.write_if_absent(
        conn,
        _entry(
            action="reject",
            order_id=None,
            context={"reasonCode": "InvalidInput"},
        ),
        fold_sql=_FOLD_SQL,
        fold_params=_FOLD_PARAMS,
    )
    assert len(conn.executed) == 1
    sql, params = conn.executed[0]
    assert sql.startswith("INSERT INTO audit_record (")
    assert "WHERE NOT EXISTS (" in sql
    assert _FOLD_SQL in sql
    assert params is not None
    # 10 row values + 4 fold params, in order.
    assert len(params) == 14
    assert params[:7] == (
        "productOrder",
        "po-1001",
        None,
        "reject",
        "user-1",
        "human",
        CORRELATION_ID,
    )
    assert json.loads(str(params[9])) == {"reasonCode": "InvalidInput"}
    assert params[10:] == _FOLD_PARAMS
    # No value is interpolated into the SQL text (§8.4 rule 10).
    assert "po-1001" not in sql
    assert "user-1" not in sql


def test_write_if_absent_runs_the_same_guard_pipeline() -> None:
    """The non-negotiable ordering holds for the conditional variant too:
    redact → ``assert_no_secrets`` → parameterized INSERT. A secret-shaped
    value aborts BEFORE any SQL; an out-of-vocabulary entry raises ValueError
    before any SQL."""
    writer = _writer()
    conn = FakeExecutor()
    with pytest.raises(SecretLeakError):
        writer.write_if_absent(
            conn,
            _entry(action="reject", new_values={"note": "secret=SuperSecret123"}),
            fold_sql=_FOLD_SQL,
            fold_params=_FOLD_PARAMS,
        )
    with pytest.raises(ValueError):
        writer.write_if_absent(
            conn,
            _entry(action="explode"),
            fold_sql=_FOLD_SQL,
            fold_params=_FOLD_PARAMS,
        )
    assert conn.executed == []
    # Redaction still applies: a PII-classified key is [redacted] in the row.
    conn2 = FakeExecutor()
    writer.write_if_absent(
        conn2,
        _entry(
            action="reject",
            context={
                "contactEmail": "person@example.com",
                "reasonCode": "InvalidInput",
            },
        ),
        fold_sql=_FOLD_SQL,
        fold_params=_FOLD_PARAMS,
    )
    params = conn2.executed[0][1]
    assert params is not None
    assert "person@example.com" not in str(params)
    assert REDACTED_VALUE in str(params[9])


def test_entries_never_enter_the_outbox() -> None:
    """The writer's only statement is the audit INSERT — no outbox row."""
    conn = FakeExecutor()
    writer = _writer()
    writer.write(conn, _entry())
    statements = [sql for sql, _ in conn.executed]
    assert len(statements) == 1
    assert "outbox" not in statements[0]


# --------------------------------------------------------------------------
# Catalog shape (add-catalog-effective-dates-and-promotion): environment column,
# no order_id — the catalogs' audit tables carry environment, not order_id.
# --------------------------------------------------------------------------


#: The catalog vocabularies cross-checked against the two DDL CHECK enums.
def test_catalog_vocabularies_match_the_ddl_checks() -> None:
    assert CATALOG_ACTIONS == frozenset(
        {
            "created",
            "updated",
            "lifecycleTransition",
            "deleted",
            "expiryRetired",
            "promotionCreated",
            "promotionApproved",
            "promotionRejected",
            "promotionCancelled",
            "promotionApplied",
            "promotionRolledBack",
        }
    )
    assert PRODUCT_CATALOG_ENTITY_TYPES == frozenset(
        {"productSpecification", "promotionRequest"}
    )
    assert SERVICE_CATALOG_ENTITY_TYPES == frozenset(
        {
            "serviceSpecification",
            "decompositionRule",
            "promotionRequest",
            "archetype",
            "modifier",
        }
    )
    assert CATALOG_ENVIRONMENTS == frozenset({"dev", "test", "prod"})


def _catalog_writer(table: str = "product_catalog_audit_record") -> AuditWriter:
    return AuditWriter(
        table,
        entity_types=PRODUCT_CATALOG_ENTITY_TYPES,
        actions=CATALOG_ACTIONS,
        environments=CATALOG_ENVIRONMENTS,
    )


def _catalog_entry(**overrides: Any) -> AuditEntry:
    base: dict[str, Any] = {
        "entity_type": "productSpecification",
        "entity_id": "ps-1001",
        "action": "created",
        "actor_id": "user-1",
        "actor_type": "human",
        "correlation_id": CORRELATION_ID,
        "environment": "dev",
    }
    base.update(overrides)
    return AuditEntry(**base)


def test_catalog_writer_inserts_environment_shape_without_order_id() -> None:
    """The catalog INSERT carries the environment column and NO order_id; every
    value is parameterized."""
    conn = FakeExecutor()
    _catalog_writer().write(
        conn,
        _catalog_entry(
            old_values={"description": "old"},
            new_values={"description": "new"},
            context={"reason": "r"},
        ),
    )
    assert len(conn.executed) == 1
    sql, params = conn.executed[0]
    assert sql.startswith("INSERT INTO product_catalog_audit_record (")
    assert "order_id" not in sql
    assert "environment" in sql
    assert params is not None
    # Column order: entity_type, entity_id, environment, action, actor_id,
    # actor_type, correlation_id, old_values, new_values, context.
    assert len(params) == 10
    assert params[0] == "productSpecification"
    assert params[1] == "ps-1001"
    assert params[2] == "dev"
    assert params[3] == "created"
    assert params[6] == CORRELATION_ID
    assert json.loads(str(params[7])) == {"description": "old"}
    assert json.loads(str(params[8])) == {"description": "new"}
    assert json.loads(str(params[9])) == {"reason": "r"}
    assert "ps-1001" not in sql


def test_catalog_writer_requires_an_in_vocabulary_environment() -> None:
    """A missing or out-of-vocabulary environment is a fail-closed ValueError
    before any SQL."""
    writer = _catalog_writer()
    conn = FakeExecutor()
    with pytest.raises(ValueError):
        writer.write(conn, _catalog_entry(environment=None))
    with pytest.raises(ValueError):
        writer.write(conn, _catalog_entry(environment="staging"))
    assert conn.executed == []


def test_catalog_writer_runs_the_same_guard_pipeline() -> None:
    """Redact → assert_no_secrets → parameterized INSERT holds for the catalog
    shape too: a secret-shaped value aborts before any SQL; a PII-classified key
    is redacted on both sides."""
    writer = _catalog_writer()
    conn = FakeExecutor()
    with pytest.raises(SecretLeakError):
        writer.write(
            conn,
            _catalog_entry(new_values={"note": "secret=SuperSecret123"}),
        )
    assert conn.executed == []
    conn2 = FakeExecutor()
    writer.write(
        conn2,
        _catalog_entry(
            old_values={"contactEmail": "old@x.com"},
            new_values={"contactEmail": "new@x.com"},
        ),
    )
    params = conn2.executed[0][1]
    assert params is not None
    assert "old@x.com" not in str(params)
    assert "new@x.com" not in str(params)
    assert REDACTED_VALUE in str(params[7])
    assert REDACTED_VALUE in str(params[8])


def test_catalog_write_if_absent_uses_environment_shape() -> None:
    """The conditional variant carries the environment column and no order_id;
    the row values come first, the fold params after."""
    conn = FakeExecutor()
    _catalog_writer().write_if_absent(
        conn,
        _catalog_entry(action="promotionCancelled", context={"reason": "r"}),
        fold_sql=(
            "SELECT 1 FROM product_catalog_audit_record "
            "WHERE entity_type = %s AND entity_id = %s AND action = %s"
        ),
        fold_params=("productSpecification", "ps-1001", "promotionCancelled"),
    )
    assert len(conn.executed) == 1
    sql, params = conn.executed[0]
    assert sql.startswith("INSERT INTO product_catalog_audit_record (")
    assert "order_id" not in sql
    assert "WHERE NOT EXISTS (" in sql
    assert params is not None
    # 10 row values + 3 fold params.
    assert len(params) == 13
    assert params[2] == "dev"
    assert params[:7] == (
        "productSpecification",
        "ps-1001",
        "dev",
        "promotionCancelled",
        "user-1",
        "human",
        CORRELATION_ID,
    )
    assert params[10:] == (
        "productSpecification",
        "ps-1001",
        "promotionCancelled",
    )


# --------------------------------------------------------------------------
# Composed-statement goldens (task 8.1 — design §E.0.5 / §E.3)
# --------------------------------------------------------------------------

#: Captured pre-migration order-shape INSERT (``AuditWriter._ORDER_COLUMNS``).
_ORDER_WRITE_SQL = (
    "INSERT INTO audit_record (entity_type, entity_id, order_id, action, "
    "actor_id, actor_type, correlation_id, old_values, new_values, context) "
    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)"
)
#: Captured pre-migration catalog-shape INSERT (``AuditWriter._CATALOG_COLUMNS``).
_CATALOG_WRITE_SQL = (
    "INSERT INTO product_catalog_audit_record (entity_type, entity_id, "
    "environment, action, actor_id, actor_type, correlation_id, old_values, "
    "new_values, context) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)"
)
#: Captured pre-migration order-shape conditional INSERT.
_ORDER_FOLD_INSERT_SQL = (
    "INSERT INTO audit_record (entity_type, entity_id, order_id, action, "
    "actor_id, actor_type, correlation_id, old_values, new_values, context) "
    "SELECT %s, %s, %s, %s, %s, %s, %s, %s, %s, %s WHERE NOT EXISTS ("
    "SELECT 1 FROM audit_record WHERE entity_type = %s AND entity_id = %s "
    "AND action = %s AND context->>'reasonCode' = %s)"
)
#: The catalog fold subquery (a caller-provided SELECT 1 subquery).
_CATALOG_FOLD_QUERY = (
    "SELECT 1 FROM product_catalog_audit_record "
    "WHERE entity_type = %s AND entity_id = %s AND action = %s"
)
#: Captured pre-migration catalog-shape conditional INSERT.
_CATALOG_FOLD_INSERT_SQL = (
    "INSERT INTO product_catalog_audit_record (entity_type, entity_id, "
    "environment, action, actor_id, actor_type, correlation_id, old_values, "
    "new_values, context) SELECT %s, %s, %s, %s, %s, %s, %s, %s, %s, %s "
    "WHERE NOT EXISTS (SELECT 1 FROM product_catalog_audit_record "
    "WHERE entity_type = %s AND entity_id = %s AND action = %s)"
)


def test_golden_write_sql_order_shape_is_byte_identical() -> None:
    conn = FakeExecutor()
    _writer().write(conn, _entry())
    sql, _params = conn.executed[0]
    assert sql == _ORDER_WRITE_SQL


def test_golden_write_sql_catalog_shape_is_byte_identical() -> None:
    conn = FakeExecutor()
    _catalog_writer().write(conn, _catalog_entry())
    sql, _params = conn.executed[0]
    assert sql == _CATALOG_WRITE_SQL


def test_golden_write_if_absent_sql_order_shape_is_byte_identical() -> None:
    conn = FakeExecutor()
    _writer().write_if_absent(
        conn,
        _entry(action="reject", order_id=None, context={"reasonCode": "InvalidInput"}),
        fold_sql=_FOLD_SQL,
        fold_params=_FOLD_PARAMS,
    )
    sql, _params = conn.executed[0]
    assert sql == _ORDER_FOLD_INSERT_SQL


def test_golden_write_if_absent_sql_catalog_shape_is_byte_identical() -> None:
    conn = FakeExecutor()
    _catalog_writer().write_if_absent(
        conn,
        _catalog_entry(action="promotionCancelled", context={"reason": "r"}),
        fold_sql=_CATALOG_FOLD_QUERY,
        fold_params=("productSpecification", "ps-1001", "promotionCancelled"),
    )
    sql, _params = conn.executed[0]
    assert sql == _CATALOG_FOLD_INSERT_SQL


@pytest.mark.parametrize(
    "forbidden",
    [
        "x; DROP TABLE audit_record",
        "x -- comment",
        "x /* comment",
    ],
)
def test_write_if_absent_rejects_hostile_fold_fragment_before_any_sql(
    forbidden: str,
) -> None:
    """Task 8.1: the conditional composer validates ``fold_sql`` as a clause
    fragment — a hostile fold rejects with ``ValueError`` before any SQL is
    executed, and the rejected value is never echoed."""
    conn = FakeExecutor()
    fold_sql = f"SELECT 1 FROM audit_record WHERE entity_id = %s {forbidden}"
    with pytest.raises(ValueError) as exc_info:
        _writer().write_if_absent(
            conn,
            _entry(action="reject", order_id=None),
            fold_sql=fold_sql,
            fold_params=("po-1001",),
        )
    assert fold_sql not in str(exc_info.value)
    assert conn.executed == []


# --------------------------------------------------------------------------
# Registry vocabulary extension (add-archetype-registry task 2.2): the
# service-catalog audit vocabulary gains archetype and modifier additively.
# --------------------------------------------------------------------------


def test_service_catalog_entity_types_include_archetype_and_modifier() -> None:
    """The service-catalog entity-type vocabulary gains archetype and modifier;
    the existing three types stay and the catalog action/environment
    vocabularies are unchanged."""
    assert SERVICE_CATALOG_ENTITY_TYPES == frozenset(
        {
            "serviceSpecification",
            "decompositionRule",
            "promotionRequest",
            "archetype",
            "modifier",
        }
    )
    # Registry definitions reuse the delivered catalog actions (no new action).
    assert {"created", "updated", "lifecycleTransition"} <= CATALOG_ACTIONS
    # ... and carry the catalog environment vocabulary ('dev').
    assert "dev" in CATALOG_ENVIRONMENTS


def test_service_catalog_writer_accepts_archetype_and_modifier_entries() -> None:
    """The shared writer validates against the extended vocabulary: archetype
    and modifier entries for created/updated/lifecycleTransition in environment
    'dev' insert; an unknown entity type still raises before any SQL."""
    writer = AuditWriter(
        "service_catalog_audit_record",
        entity_types=SERVICE_CATALOG_ENTITY_TYPES,
        actions=CATALOG_ACTIONS,
        environments=CATALOG_ENVIRONMENTS,
    )
    for entity_type, action in (
        ("archetype", "created"),
        ("archetype", "updated"),
        ("archetype", "lifecycleTransition"),
        ("modifier", "created"),
        ("modifier", "updated"),
        ("modifier", "lifecycleTransition"),
    ):
        conn = FakeExecutor()
        writer.write(
            conn,
            _catalog_entry(
                entity_type=entity_type,
                entity_id="def-1",
                action=action,
            ),
        )
        assert len(conn.executed) == 1
        sql, params = conn.executed[0]
        assert sql.startswith("INSERT INTO service_catalog_audit_record (")
        assert params is not None
        assert params[0] == entity_type
        assert params[2] == "dev"
        assert params[3] == action
        assert "def-1" not in sql

    conn = FakeExecutor()
    with pytest.raises(ValueError):
        writer.write(conn, _catalog_entry(entity_type="archetypeVariant"))
    assert conn.executed == []

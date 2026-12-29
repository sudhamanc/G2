"""auditRecord read routes (add-catalog-effective-dates-and-promotion task 5.2).

Auth-only reads through the router: filters, paging headers, ``fields=``
selection, the 405 refusal on every write method on both paths, and 401 without
a token. The audit SELECTs are scripted on the unit-of-work ScriptedDB (the read
route reads the audit table directly — no MemStore patching applies).
"""

from __future__ import annotations

import json
import re
import uuid
from pathlib import Path
from typing import Any

import pytest
from conftest import BASE, Api
from galaxy_common.audit import SERVICE_CATALOG_ENTITY_TYPES
from service_catalog_fakedb import ScriptedDB

from service_catalog import audit, deps
from service_catalog.audit import _AUDIT_ENTITY_TYPES

AUDIT_TABLE = "service_catalog_audit_record"
SRC = Path(__file__).parents[1] / "src" / "service_catalog"
MIGRATIONS = Path(__file__).parents[1] / "migrations"


def audit_row(
    id_: str,
    *,
    entity_type: str = "serviceSpecification",
    entity_id: str = "ent-1",
    action: str = "updated",
    actor_id: str = "actor-1",
    actor_type: str = "human",
    environment: str = "dev",
    correlation_id: str = "corr-1",
    old: dict[str, Any] | None = None,
    new: dict[str, Any] | None = None,
    context: dict[str, Any] | None = None,
    recorded_at: str = "2026-12-05T10:00:00+00:00",
) -> tuple[Any, ...]:
    # _AUDIT_COLUMNS order: id, entity_type, entity_id, action, actor_id,
    # actor_type, environment, correlation_id, old_values, new_values, context,
    # recorded_at.
    return (
        id_,
        entity_type,
        entity_id,
        action,
        actor_id,
        actor_type,
        environment,
        correlation_id,
        json.dumps(old or {}),
        json.dumps(new or {}),
        json.dumps(context or {}),
        recorded_at,
    )


def _script_list(
    api: Api, rows: list[tuple[Any, ...]], total: int | None = None
) -> None:
    db = deps.get_provider().db  # type: ignore[union-attr]
    db.on(
        "SELECT COUNT(*) FROM service_catalog_audit_record",
        [(total if total is not None else len(rows),)],
    )
    db.on("ORDER BY recorded_at DESC", rows)


def _script_by_id(api: Api, row: tuple[Any, ...] | None) -> None:
    db = deps.get_provider().db  # type: ignore[union-attr]
    db.on("service_catalog_audit_record WHERE id", [row] if row else [])


# -- list -----------------------------------------------------------------------------------------


def test_list_audit_records_filters_paging_headers(api: Api) -> None:
    rid = str(uuid.uuid4())
    _script_list(api, [audit_row(rid, entity_id="spec-7", environment="test")])
    status, body, headers = api.call(
        "GET",
        "auditRecord",
        query="entityId=spec-7&environment=test&offset=0&limit=10",
    )
    assert status == 200
    assert headers["x-total-count"] == "1" and headers["x-result-count"] == "1"
    assert body[0]["id"] == rid
    assert body[0]["entityId"] == "spec-7"
    assert body[0]["environment"] == "test"
    assert body[0]["@type"] == "AuditRecord"
    assert body[0]["href"] == f"{BASE}/auditRecord/{rid}"


def test_list_audit_records_paging_offset_limit(api: Api) -> None:
    rows = [audit_row(str(uuid.uuid4())) for _ in range(3)]
    _script_list(api, rows[1:], total=3)
    status, body, headers = api.call("GET", "auditRecord", query="offset=1&limit=2")
    assert status == 200
    assert headers["x-total-count"] == "3" and headers["x-result-count"] == "2"
    assert len(body) == 2


def test_list_audit_records_fields_selection(api: Api) -> None:
    rid = str(uuid.uuid4())
    _script_list(api, [audit_row(rid)])
    status, body, _ = api.call("GET", "auditRecord", query="fields=action,entityId")
    assert status == 200
    # Identity fields are always present; only the selection is kept.
    assert set(body[0]) == {"id", "href", "@type", "action", "entityId"}


def test_list_audit_records_unknown_field_returns_400(api: Api) -> None:
    status, body, _ = api.call("GET", "auditRecord", query="fields=secretColumn")
    assert status == 400
    assert body["reason"] == "InvalidInput"


def test_list_audit_records_invalid_enum_filter_returns_400(api: Api) -> None:
    status, body, _ = api.call("GET", "auditRecord", query="entityType=bogus")
    assert status == 400
    assert body["reason"] == "InvalidInput"
    status, _, _ = api.call("GET", "auditRecord", query="environment=staging")
    assert status == 400


# -- registry entity-type vocabulary (add-archetype-registry task 2.2) ---------------------------


@pytest.mark.parametrize("entity_type", ["archetype", "modifier"])
def test_list_audit_records_accepts_registry_entity_types(
    api: Api, entity_type: str
) -> None:
    """Spec: Archetype and modifier configuration changes are audited › the audit
    collection accepts the new entity types as filters. The filter is bound as a
    parameter, never interpolated, and an unknown type still answers 400."""
    rid = str(uuid.uuid4())
    _script_list(api, [audit_row(rid, entity_type=entity_type, entity_id="def-1")])
    status, body, _ = api.call("GET", "auditRecord", query=f"entityType={entity_type}")
    assert status == 200
    assert body[0]["id"] == rid
    assert body[0]["entityType"] == entity_type
    db = deps.get_provider().db  # type: ignore[union-attr]
    filtered = [(s, p) for s, p in db.executed if "entity_type = %s" in s]
    assert filtered, "the entityType filter was not applied"
    assert entity_type in filtered[-1][1]
    assert entity_type not in filtered[-1][0]


def test_list_audit_records_unknown_entity_type_error_names_the_vocabulary(
    api: Api,
) -> None:
    """An unknown entity type is still a 400 InvalidInput and the message names
    the extended vocabulary (archetype, modifier included)."""
    status, body, _ = api.call(
        "GET", "auditRecord", query="entityType=archetypeVariant"
    )
    assert status == 400
    assert body["reason"] == "InvalidInput"
    assert "archetype" in body["message"]
    assert "modifier" in body["message"]


# -- writer accepts the registry entity types ----------------------------------------------------


def test_audit_writer_accepts_archetype_and_modifier_entries() -> None:
    """Registry audit rows carry entity_type archetype/modifier, environment
    'dev' and the delivered catalog actions created/updated/lifecycleTransition;
    the component writer inserts them on the caller's connection."""
    for entity_type, action in (
        ("archetype", "created"),
        ("archetype", "updated"),
        ("archetype", "lifecycleTransition"),
        ("modifier", "created"),
        ("modifier", "updated"),
        ("modifier", "lifecycleTransition"),
    ):
        db = ScriptedDB()
        audit.write(
            db,
            entity_type=entity_type,
            entity_id="def-1",
            action=action,
            actor=("designer-1", "human"),
            correlation_id="corr-7",
            environment="dev",
            old_values={"name": "Ship & Bill"} if action == "updated" else {},
            new_values={"name": "Ship and Bill"} if action == "updated" else {},
        )
        assert len(db.executed) == 1
        sql, params = db.executed[0]
        assert sql.startswith(f"INSERT INTO {AUDIT_TABLE} (")
        assert params[0] == entity_type
        assert params[2] == "dev"
        assert params[3] == action
        assert "def-1" not in sql

    db = ScriptedDB()
    with pytest.raises(ValueError):
        audit.write(
            db,
            entity_type="archetypeVariant",
            entity_id="def-1",
            action="created",
            actor=("designer-1", "human"),
            correlation_id="corr-7",
            environment="dev",
        )
    assert db.executed == []


# -- vocabulary parity: migration 0064 DDL CHECK = py-common = service-catalog -------------------


def _migration_0064_entity_types() -> frozenset[str]:
    sql = (MIGRATIONS / "0064_sc_audit_entity_type_check_add.sql").read_text()
    assert "ck_sc_audit_entity_type" in sql
    match = re.search(
        r"CHECK\s*\(\s*entity_type\s+IN\s+\(([^)]*)\)", sql, re.IGNORECASE
    )
    assert match is not None, "0064 must add the ck_sc_audit_entity_type CHECK"
    return frozenset(re.findall(r"'([^']+)'", match.group(1)))


def test_audit_entity_type_vocabulary_parity_with_migration_0064() -> None:
    """Task 2.2 parity: the migration 0064 DDL CHECK vocabulary equals the
    shared ``SERVICE_CATALOG_ENTITY_TYPES`` equals this component's
    ``_AUDIT_ENTITY_TYPES``."""
    ddl_types = _migration_0064_entity_types()
    assert ddl_types == frozenset(
        {
            "serviceSpecification",
            "decompositionRule",
            "promotionRequest",
            "archetype",
            "modifier",
        }
    )
    assert ddl_types == SERVICE_CATALOG_ENTITY_TYPES
    assert ddl_types == frozenset(_AUDIT_ENTITY_TYPES)


# -- item ---------------------------------------------------------------------------------------


def test_get_audit_record_returns_values(api: Api) -> None:
    rid = str(uuid.uuid4())
    _script_by_id(
        api,
        audit_row(
            rid,
            old={"description": "old"},
            new={"description": "new"},
            context={"reason": "merge-patch"},
        ),
    )
    status, body, _ = api.call("GET", f"auditRecord/{rid}")
    assert status == 200
    assert body["id"] == rid
    assert body["oldValues"] == {"description": "old"}
    assert body["newValues"] == {"description": "new"}
    assert body["context"] == {"reason": "merge-patch"}
    assert body["@type"] == "AuditRecord"


def test_get_unknown_audit_record_returns_404(api: Api) -> None:
    _script_by_id(api, None)
    status, _, _ = api.call("GET", f"auditRecord/{uuid.uuid4()}")
    assert status == 404


def test_get_non_uuid_audit_record_returns_404(api: Api) -> None:
    status, _, _ = api.call("GET", "auditRecord/not-a-uuid")
    assert status == 404


# -- write refusal (405) --------------------------------------------------------------------------


@pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "DELETE"])
def test_collection_write_methods_are_refused_with_405(api: Api, method: str) -> None:
    status, body, _ = api.call(method, "auditRecord", body={"x": 1})
    assert status == 405
    assert body["reason"] == "MethodNotAllowed"
    assert body["code"] == "405"


@pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "DELETE"])
def test_item_write_methods_are_refused_with_405(api: Api, method: str) -> None:
    status, body, _ = api.call(method, f"auditRecord/{uuid.uuid4()}", body={"x": 1})
    assert status == 405
    assert body["reason"] == "MethodNotAllowed"


# -- auth-only ------------------------------------------------------------------------------------


def test_unauthenticated_audit_reads_are_rejected() -> None:
    # Auth-only reads: no token → TMF 401 (driven like test_api_router's
    # unauthenticated cases — the real authenticate runs, no caller is set).
    from galaxy_common.testing import make_api_event

    from service_catalog import router

    for path in ("auditRecord", f"auditRecord/{uuid.uuid4()}"):
        result = router.handler(
            make_api_event(method="GET", path=f"{BASE}/{path}"), None
        )
        assert result["statusCode"] == 401


# -- structural: no DML path against the audit table ----------------------------------------------


def test_no_update_or_delete_statement_targets_the_audit_table() -> None:
    # The audit table is append-only: the only statement against it is the
    # shared AuditWriter's INSERT (and the read routes' SELECTs). No UPDATE or
    # DELETE targets it anywhere in the service source.
    offenders = []
    for path in SRC.glob("*.py"):
        lowered = path.read_text().lower()
        if f"update {AUDIT_TABLE.lower()}" in lowered:
            offenders.append(f"{path.name}: UPDATE {AUDIT_TABLE}")
        if f"delete from {AUDIT_TABLE.lower()}" in lowered:
            offenders.append(f"{path.name}: DELETE FROM {AUDIT_TABLE}")
    assert offenders == []

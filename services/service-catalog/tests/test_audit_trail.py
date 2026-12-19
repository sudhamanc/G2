"""Audit-trail writer wiring (add-catalog-effective-dates-and-promotion task 5.1).

Service-level tests over the in-memory work-function store: the audit INSERT is
issued on the caller's connection (the ScriptedDB the unit of work runs on), so
its parameter tuple is inspected directly. Covers the spec scenarios — an update
is audited with prior/new values + the request's correlation id + environment; a
rejected transition writes no record; a rule activation is audited with the prior
version's retirement — plus the shared ``AuditWriter``'s redaction + secret guard
exercised on a context field.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Iterator
from typing import Any

import pytest
from galaxy_common.observability import use_correlation
from galaxy_common.secrets import SecretLeakError
from galaxy_common.tmf import TmfApiError, TmfErrorKind
from memstore import MemStore, RecordingSink, install
from service_catalog_fakedb import ScriptedDB

from service_catalog import audit
from service_catalog.product_catalog_client import ProductSpecView
from service_catalog.rules import RuleService
from service_catalog.specs import SpecService

AUDIT_INSERT = "INSERT INTO service_catalog_audit_record"
PSV = str(uuid.uuid4())
AUTH = "Bearer test-token"


def _audit_rows(db: ScriptedDB) -> list[tuple[str, tuple[Any, ...]]]:
    return [(s, p) for s, p in db.executed if AUDIT_INSERT in s]


def _audit_entry(db: ScriptedDB, index: int = -1) -> dict[str, Any]:
    """One audit INSERT's parameter tuple as a dict (catalog column order:
    entity_type, entity_id, environment, action, actor_id, actor_type,
    correlation_id, old_values, new_values, context)."""
    rows = _audit_rows(db)
    assert rows, "no audit record was written"
    p = rows[index][1]
    return {
        "entity_type": p[0],
        "entity_id": p[1],
        "environment": p[2],
        "action": p[3],
        "actor_id": p[4],
        "actor_type": p[5],
        "correlation_id": p[6],
        "old_values": json.loads(p[7]),
        "new_values": json.loads(p[8]),
        "context": json.loads(p[9]),
    }


class FakeCatalog:
    """Minimal product-catalog double for the rule-activation scenario."""

    def __init__(self) -> None:
        self.specs: dict[str, ProductSpecView] = {}

    def put(self, state: str = "active", spec_id: str = PSV) -> None:
        self.specs[spec_id] = ProductSpecView(
            spec_id, state, {"bandwidthMbps": "integer"}, ()
        )

    def get_product_spec(
        self,
        spec_id: str,
        *,
        authorization: str,
        correlation_id: str | None = None,
        traceparent: str | None = None,
    ) -> ProductSpecView:
        if spec_id not in self.specs:
            raise TmfApiError(
                TmfErrorKind.VALIDATION,
                reason="UnknownReference",
                message=f"{spec_id} not found",
            )
        return self.specs[spec_id]


class Env:
    def __init__(self, monkeypatch: pytest.MonkeyPatch, db: ScriptedDB) -> None:
        self.store = MemStore()
        self.db = db
        repo = install(monkeypatch, self.store, db)
        self.sink = RecordingSink()
        self.catalog = FakeCatalog()
        self.catalog.put()
        self.specs = SpecService(repo, sink=self.sink)
        self.rules = RuleService(repo, self.catalog, sink=self.sink)

    def spec(self, role: str = "CFS", name: str = "svc", state: str = "active") -> str:
        sid = str(
            self.specs.create(
                {
                    "name": name,
                    "serviceRole": role,
                    "characteristics": [{"name": "bandwidth", "valueType": "integer"}],
                }
            )["id"]
        )
        for step in ("test", "active", "retired"):
            if state == "draft":
                break
            self.specs.update(sid, {"lifecycleStatus": step})
            if step == state:
                break
        return sid

    def create_rule(self, target_spec: str, **kw: Any) -> dict[str, Any]:
        return self.rules.create(
            {
                "productSpecificationVersionId": PSV,
                "targets": [
                    {
                        "serviceSpecificationId": target_spec,
                        "serviceRole": "CFS",
                        "multiplicity": "perItem",
                    }
                ],
                **kw,
            },
            authorization=AUTH,
            correlation_id="corr-rule",
        )


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch) -> Iterator[Env]:
    yield Env(monkeypatch, ScriptedDB())


# -- spec create / update -----------------------------------------------------------------------


def test_create_is_audited_with_environment_and_new_values(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    env = Env(monkeypatch, ScriptedDB())
    with use_correlation("corr-create-1"):
        spec = env.specs.create({"name": "Spec A", "serviceRole": "CFS"})
    entry = _audit_entry(env.db)
    assert entry["entity_type"] == "serviceSpecification"
    assert entry["entity_id"] == spec["id"]
    assert entry["action"] == "created"
    assert entry["environment"] == "dev"
    assert entry["correlation_id"] == "corr-create-1"
    assert entry["actor_type"] == "system"  # no verified caller in a unit test
    assert entry["new_values"]["name"] == "Spec A"
    assert entry["new_values"]["lifecycleStatus"] == "draft"


def test_update_is_audited_with_prior_and_new_values_correlation_and_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Spec scenario: "An update is audited with prior and new values".
    env = Env(monkeypatch, ScriptedDB())
    with use_correlation("corr-1"):
        spec = env.specs.create(
            {"name": "Spec A", "serviceRole": "CFS", "description": "old"}
        )
    env.db.executed.clear()
    with use_correlation("corr-update-9"):
        env.specs.update(spec["id"], {"description": "new"})
    entry = _audit_entry(env.db)
    assert entry["action"] == "updated"
    assert entry["entity_id"] == spec["id"]
    assert entry["environment"] == "dev"
    assert entry["correlation_id"] == "corr-update-9"
    assert entry["old_values"]["description"] == "old"
    assert entry["new_values"]["description"] == "new"


def test_lifecycle_transition_is_audited_with_status_change(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    env = Env(monkeypatch, ScriptedDB())
    spec = env.specs.create({"name": "Spec A", "serviceRole": "CFS"})
    env.db.executed.clear()
    env.specs.update(spec["id"], {"lifecycleStatus": "test"})
    entry = _audit_entry(env.db)
    assert entry["action"] == "lifecycleTransition"
    assert entry["old_values"]["lifecycleStatus"] == "draft"
    assert entry["new_values"]["lifecycleStatus"] == "test"


def test_rejected_transition_writes_no_audit_record(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Spec scenario: a rejected transition writes nothing (structural).
    env = Env(monkeypatch, ScriptedDB())
    spec = env.specs.create({"name": "Spec A", "serviceRole": "CFS"})
    env.db.executed.clear()
    # draft → retired skips test/active: invalid, 409 before any write.
    with pytest.raises(TmfApiError):
        env.specs.update(spec["id"], {"lifecycleStatus": "retired"})
    assert _audit_rows(env.db) == []


def test_delete_is_audited(monkeypatch: pytest.MonkeyPatch) -> None:
    env = Env(monkeypatch, ScriptedDB())
    spec = env.specs.create({"name": "Spec A", "serviceRole": "CFS"})
    env.db.executed.clear()
    env.specs.delete(spec["id"])
    entry = _audit_entry(env.db)
    assert entry["action"] == "deleted"
    assert entry["old_values"]["lifecycleStatus"] == "draft"


# -- rule activation ----------------------------------------------------------------------------


def test_rule_activation_is_audited_with_prior_retirement(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Spec scenario: "a rule activation is audited with the prior version's
    # retirement" — the activation's audit records the predecessor in context.
    env = Env(monkeypatch, ScriptedDB())
    target = env.spec("CFS", "target")
    r1 = env.create_rule(target)
    r2 = env.create_rule(target)
    env.db.executed.clear()
    env.rules.update(r1["id"], {"lifecycleStatus": "active"}, authorization=AUTH)
    env.rules.update(r2["id"], {"lifecycleStatus": "active"}, authorization=AUTH)
    # The second activation retires r1; its audit records the retirement.
    entry = _audit_entry(env.db)
    assert entry["entity_type"] == "decompositionRule"
    assert entry["entity_id"] == r2["id"]
    assert entry["action"] == "lifecycleTransition"
    assert entry["old_values"]["lifecycleStatus"] == "draft"
    assert entry["new_values"]["lifecycleStatus"] == "active"
    assert entry["context"]["predecessorRetired"] == r1["id"]


# -- shared AuditWriter redaction + secret guard on a context field ------------------------------


def test_audit_writer_redacts_pii_and_guards_secrets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The shared writer's redaction + fail-closed secret guard run on the
    # catalog shape via this component's writer (design D8, TM-1 / I-4).
    env = Env(monkeypatch, ScriptedDB())
    conn = env.db
    audit.write(
        conn,
        entity_type="serviceSpecification",
        entity_id=str(uuid.uuid4()),
        action="updated",
        actor=("tester", "human"),
        correlation_id="corr-redact",
        environment="dev",
        context={"reason": "contactEmail changed", "contactEmail": "a@b.c"},
    )
    entry = _audit_entry(env.db)
    # The PII-classified key is redacted on the built row (the real value is
    # nowhere in the entry).
    assert entry["context"]["contactEmail"] == "[redacted]"
    assert entry["context"]["reason"] == "contactEmail changed"

    # A secret-shaped value aborts the transaction (fail-closed, I-4).
    with pytest.raises(SecretLeakError):
        audit.write(
            conn,
            entity_type="serviceSpecification",
            entity_id=str(uuid.uuid4()),
            action="updated",
            actor=("tester", "human"),
            correlation_id="corr-secret",
            environment="dev",
            context={"apiKey": "AKIAIOSFODNN7EXAMPLE"},
        )

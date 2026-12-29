"""Unit tests for ``project_management.domain.checklists`` (task 4.4).

Selection rule (explicit vs default vs none), gate counts, double completion as
an idempotent no-op with no event, the immutable + retrievable acceptance and
the ``TemplateInUse`` deletion guard — against the in-memory DSQL fake.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

import pytest
from fakedb import FakeDSQL, FakeDSQLProvider
from galaxy_common import db
from galaxy_common.tmf import TmfApiError

from project_management import deps
from project_management.domain import checklists

NOW = datetime(2026, 12, 14, 9, 0, 0, tzinfo=UTC)


def _project(project_id: str = "proj-1", *, customer: str = "c-1") -> dict[str, Any]:
    return {
        "id": project_id,
        "customer_external_id": customer,
        "name": "Acme",
        "description": None,
        "state": "active",
        "source": "orderFeed",
        "created_at": NOW,
        "updated_at": NOW,
        "owner_user_id": "pm-1",
        "execution_readiness": "pending",
    }


def _template(
    template_id: str, kind: str, *, priority: int = 0, active: bool = True
) -> dict[str, Any]:
    return {
        "id": template_id,
        "kind": kind,
        "name": f"{kind} template",
        "priority": priority,
        "active": active,
        "created_at": NOW,
        "updated_at": NOW,
    }


def _template_item(
    item_id: str,
    template_id: str,
    label: str,
    *,
    mandatory: bool = False,
    item_key: str | None = None,
    position: int = 0,
) -> dict[str, Any]:
    return {
        "id": item_id,
        "template_id": template_id,
        "label": label,
        "mandatory": mandatory,
        "item_key": item_key,
        "default_owner_user_id": None,
        "document_type_binding": None,
        "position": position,
    }


def _checklist(
    checklist_id: str, project_id: str, kind: str, template_id: str | None
) -> dict[str, Any]:
    return {
        "id": checklist_id,
        "customer_project_id": project_id,
        "kind": kind,
        "template_id": template_id,
        "created_at": NOW,
    }


def _item(
    item_id: str,
    checklist_id: str,
    label: str,
    *,
    mandatory: bool = False,
    state: str = "open",
    item_key: str | None = None,
) -> dict[str, Any]:
    return {
        "id": item_id,
        "project_checklist_id": checklist_id,
        "template_item_id": None,
        "item_key": item_key,
        "label": label,
        "mandatory": mandatory,
        "state": state,
        "assigned_to_user_id": None,
        "completed_by_user_id": None,
        "completed_at": None,
        "created_at": NOW,
    }


@pytest.fixture
def conn() -> FakeDSQL:
    connection = FakeDSQL()
    deps.set_provider(FakeDSQLProvider(connection))
    return connection


@pytest.fixture
def provider(conn: FakeDSQL) -> Any:
    return deps.get_provider()


# --------------------------------------------------------------------------
# Template CRUD + TemplateInUse
# --------------------------------------------------------------------------


def test_create_template_copies_items_and_audits(conn: FakeDSQL, provider: Any) -> None:
    template = checklists.create_template(
        provider,
        kind="handoff",
        name="Standard handoff",
        priority=0,
        active=True,
        items=[
            {"label": "Confirm access", "mandatory": True},
            {"label": "Collect drawings", "mandatory": True, "item_key": "drawings"},
        ],
    )
    assert template["kind"] == "handoff"
    assert len(template["items"]) == 2
    audits = [
        row
        for row in conn.tables.get("identity_audit_entry", [])
        if row.get("action") == "template.create"
    ]
    assert len(audits) == 1


def test_delete_template_in_use_is_409(conn: FakeDSQL, provider: Any) -> None:
    template = checklists.create_template(
        provider, kind="handoff", name="T", priority=0, active=True, items=[]
    )
    # An instance references the template → deletion is refused.
    conn.seed(
        "project_checklist",
        [_checklist("cl-1", "proj-1", "handoff", template["id"])],
    )
    with pytest.raises(TmfApiError) as exc_info:
        checklists.delete_template(provider, template_id=template["id"])
    assert exc_info.value.reason == "TemplateInUse"
    # The template is kept.
    assert checklists.get_template(provider, template["id"]) is not None


def test_delete_unused_template_succeeds(conn: FakeDSQL, provider: Any) -> None:
    template = checklists.create_template(
        provider,
        kind="closure",
        name="T",
        priority=0,
        active=True,
        items=[
            {
                "label": "Customer acceptance",
                "mandatory": True,
                "item_key": "customerAcceptance",
            }
        ],
    )
    checklists.delete_template(provider, template_id=template["id"])
    assert checklists.get_template(provider, template["id"]) is None
    assert any(
        row.get("action") == "template.delete"
        for row in conn.tables.get("identity_audit_entry", [])
    )


# --------------------------------------------------------------------------
# Instantiation — selection rule (explicit vs default vs none)
# --------------------------------------------------------------------------


def test_instantiate_default_template_lowest_priority(conn: FakeDSQL) -> None:
    conn.seed(
        "project_checklist_template",
        [
            _template("tpl-high", "handoff", priority=20),
            _template("tpl-low", "handoff", priority=5),  # lowest priority → default
        ],
    )
    conn.seed(
        "project_checklist_template_item",
        [
            _template_item("ti-1", "tpl-low", "Item A", mandatory=True),
            _template_item("ti-2", "tpl-high", "Item B"),
        ],
    )
    conn.seed("project_customer_project", [_project("proj-1")])

    def work(connection: Any) -> None:
        checklists.instantiate_checklists(connection, project_id="proj-1")

    from galaxy_common import db

    db.transaction(work, provider=deps.get_provider())

    checklists_rows = conn.tables["project_checklist"]
    assert len(checklists_rows) == 1  # only the handoff kind has a template
    assert checklists_rows[0]["template_id"] == "tpl-low"  # lowest priority
    items = conn.tables["project_checklist_item"]
    assert len(items) == 1
    assert items[0]["label"] == "Item A"  # copied from the default template
    assert items[0]["mandatory"] is True
    assert items[0]["state"] == "open"


def test_instantiate_explicit_template(conn: FakeDSQL) -> None:
    conn.seed(
        "project_checklist_template",
        [
            _template("tpl-a", "handoff", priority=1),
            _template("tpl-b", "handoff", priority=2),
        ],
    )
    conn.seed(
        "project_checklist_template_item",
        [_template_item("ti-b", "tpl-b", "Explicit item")],
    )
    conn.seed("project_customer_project", [_project("proj-1")])

    def work(connection: Any) -> None:
        checklists.instantiate_checklists(
            connection, project_id="proj-1", handoff_template_id="tpl-b"
        )

    from galaxy_common import db

    db.transaction(work, provider=deps.get_provider())
    assert conn.tables["project_checklist"][0]["template_id"] == "tpl-b"
    assert conn.tables["project_checklist_item"][0]["label"] == "Explicit item"


def test_instantiate_no_template_no_instance(conn: FakeDSQL) -> None:
    # No active template of either kind → no instance (the gate passes trivially).
    conn.seed("project_customer_project", [_project("proj-1")])

    def work(connection: Any) -> None:
        checklists.instantiate_checklists(connection, project_id="proj-1")

    from galaxy_common import db

    db.transaction(work, provider=deps.get_provider())
    assert conn.tables.get("project_checklist", []) == []
    assert (
        checklists.count_open_mandatory_items(
            deps.get_provider(), project_id="proj-1", kind="handoff"
        )
        == 0
    )


def test_instantiate_is_idempotent(conn: FakeDSQL) -> None:
    conn.seed("project_checklist_template", [_template("tpl-1", "handoff")])
    conn.seed("project_checklist_template_item", [_template_item("ti-1", "tpl-1", "A")])
    conn.seed("project_customer_project", [_project("proj-1")])

    from galaxy_common import db

    def work(connection: Any) -> None:
        checklists.instantiate_checklists(connection, project_id="proj-1")

    db.transaction(work, provider=deps.get_provider())
    # A redelivered creation event observes the committed instance (no second copy).
    db.transaction(work, provider=deps.get_provider())
    assert len(conn.tables["project_checklist"]) == 1
    assert len(conn.tables["project_checklist_item"]) == 1


# --------------------------------------------------------------------------
# Gate counts (D6)
# --------------------------------------------------------------------------


def test_gate_counts_open_mandatory_items(conn: FakeDSQL, provider: Any) -> None:
    conn.seed("project_customer_project", [_project("proj-1")])
    conn.seed("project_checklist", [_checklist("cl-1", "proj-1", "handoff", None)])
    conn.seed(
        "project_checklist_item",
        [
            _item("ci-1", "cl-1", "Mandatory A", mandatory=True, state="open"),
            _item("ci-2", "cl-1", "Mandatory B", mandatory=True, state="complete"),
            _item("ci-3", "cl-1", "Optional", mandatory=False, state="open"),
        ],
    )
    assert (
        checklists.count_open_mandatory_items(
            provider, project_id="proj-1", kind="handoff"
        )
        == 1
    )
    open_items = checklists.list_open_mandatory_items(
        provider, project_id="proj-1", kind="handoff"
    )
    assert [item["id"] for item in open_items] == ["ci-1"]
    assert open_items[0]["label"] == "Mandatory A"


# --------------------------------------------------------------------------
# Closure gate — pinned order inside the close transaction (4.10)
# --------------------------------------------------------------------------


def test_closure_gate_no_checklist_is_409_no_closure_checklist(
    conn: FakeDSQL, provider: Any
) -> None:
    """Step 1: no closure checklist → 409 ``NoClosureChecklist`` (precedes the
    missing-acceptance check; no acceptance record exists here)."""
    conn.seed("project_customer_project", [_project("proj-1")])
    with pytest.raises(TmfApiError) as exc_info:
        db.transaction(
            lambda connection: checklists.ensure_closure_gate(
                connection, project_id="proj-1"
            ),
            provider=provider,
        )
    exc = exc_info.value
    assert exc.kind.value == 409
    assert exc.reason == "NoClosureChecklist"
    assert "closure checklist" in (exc.message or "")
    assert exc.extra is None


def test_closure_gate_open_mandatory_items_is_409_naming_each_item(
    conn: FakeDSQL, provider: Any
) -> None:
    """Step 2: open mandatory closure items → 409
    ``OpenMandatoryClosureItems`` naming each open mandatory item
    (``openItems[]`` + message), before the missing-acceptance check; open
    optional items never block and complete items are not named."""
    conn.seed("project_customer_project", [_project("proj-1")])
    conn.seed("project_checklist", [_checklist("cl-1", "proj-1", "closure", None)])
    conn.seed(
        "project_checklist_item",
        [
            _item("cc-1", "cl-1", "Supplier invoice clearance", mandatory=True),
            _item("cc-2", "cl-1", "Final site sign-off", mandatory=True),
            _item(
                "cc-3",
                "cl-1",
                "Handover pack",
                mandatory=True,
                state="complete",
            ),
            _item("cc-4", "cl-1", "Nice to have", mandatory=False),
        ],
    )
    with pytest.raises(TmfApiError) as exc_info:
        db.transaction(
            lambda connection: checklists.ensure_closure_gate(
                connection, project_id="proj-1"
            ),
            provider=provider,
        )
    exc = exc_info.value
    assert exc.kind.value == 409
    assert exc.reason == "OpenMandatoryClosureItems"
    assert exc.extra is not None
    open_items = exc.extra["openItems"]
    assert {item["id"]: item["label"] for item in open_items} == {
        "cc-1": "Supplier invoice clearance",
        "cc-2": "Final site sign-off",
    }
    assert all(item["mandatory"] is True for item in open_items)
    message = exc.message or ""
    assert message.startswith("Closure refused: open mandatory closure items:")
    for expected in (
        "cc-1",
        "Supplier invoice clearance",
        "cc-2",
        "Final site sign-off",
    ):
        assert expected in message
    assert "customer acceptance" not in message.lower()


def test_closure_gate_complete_items_no_acceptance_is_409_missing_acceptance(
    conn: FakeDSQL, provider: Any
) -> None:
    """Step 3: no ``project_customer_acceptance`` row → 409
    ``MissingCustomerAcceptance`` naming the missing acceptance — the gate
    checks the acceptance record itself, not only the completed item."""
    conn.seed("project_customer_project", [_project("proj-1")])
    conn.seed("project_checklist", [_checklist("cl-1", "proj-1", "closure", None)])
    conn.seed(
        "project_checklist_item",
        [
            _item(
                "cc-acc",
                "cl-1",
                "Customer acceptance",
                mandatory=True,
                state="complete",
                item_key="customerAcceptance",
            ),
            _item(
                "cc-1",
                "cl-1",
                "Supplier invoice clearance",
                mandatory=True,
                state="complete",
            ),
        ],
    )
    with pytest.raises(TmfApiError) as exc_info:
        db.transaction(
            lambda connection: checklists.ensure_closure_gate(
                connection, project_id="proj-1"
            ),
            provider=provider,
        )
    exc = exc_info.value
    assert exc.kind.value == 409
    assert exc.reason == "MissingCustomerAcceptance"
    assert "customer acceptance" in (exc.message or "").lower()
    assert exc.extra is None


def test_closure_gate_passes_with_complete_items_and_captured_acceptance(
    conn: FakeDSQL, provider: Any
) -> None:
    """All mandatory items complete + acceptance record captured → the gate
    passes (an open optional item never blocks)."""
    conn.seed("project_customer_project", [_project("proj-1")])
    conn.seed("project_checklist", [_checklist("cl-1", "proj-1", "closure", None)])
    conn.seed(
        "project_checklist_item",
        [
            _item(
                "cc-acc",
                "cl-1",
                "Customer acceptance",
                mandatory=True,
                state="complete",
                item_key="customerAcceptance",
            ),
            _item(
                "cc-opt",
                "cl-1",
                "Nice to have",
                mandatory=False,
                state="open",
            ),
        ],
    )
    conn.seed(
        "project_customer_acceptance",
        [
            {
                "id": "acc-1",
                "customer_project_id": "proj-1",
                "accepted_by_user_id": "pm-1",
                "accepted_at": NOW,
                "evidence_reference": "ev-1",
            }
        ],
    )
    db.transaction(
        lambda connection: checklists.ensure_closure_gate(
            connection, project_id="proj-1"
        ),
        provider=provider,
    )


# --------------------------------------------------------------------------
# Completion — idempotent no-op + acceptance capture
# --------------------------------------------------------------------------


def test_complete_open_item_publishes_one_event(conn: FakeDSQL, provider: Any) -> None:
    conn.seed("project_checklist", [_checklist("cl-1", "proj-1", "handoff", None)])
    conn.seed("project_checklist_item", [_item("ci-1", "cl-1", "A", mandatory=True)])
    item, outbox = checklists.complete_checklist_item(
        provider, item_id="ci-1", actor="pm-1"
    )
    assert item["state"] == "complete"
    assert item["completed_by_user_id"] == "pm-1"
    assert len(outbox) == 1
    assert outbox[0].envelope["subject"] == "cl-1"  # the checklist id
    assert (
        outbox[0].envelope["type"]
        == "galaxy.project-management.ProjectChecklistStateChangeEvent"
    )


def test_double_completion_is_idempotent_noop_no_event(
    conn: FakeDSQL, provider: Any
) -> None:
    conn.seed("project_checklist", [_checklist("cl-1", "proj-1", "handoff", None)])
    conn.seed("project_checklist_item", [_item("ci-1", "cl-1", "A")])
    _, first_outbox = checklists.complete_checklist_item(
        provider, item_id="ci-1", actor="pm-1"
    )
    assert len(first_outbox) == 1
    # Completing the complete item again: idempotent 200, NO second event.
    item, second_outbox = checklists.complete_checklist_item(
        provider, item_id="ci-1", actor="pm-1"
    )
    assert item["state"] == "complete"
    assert second_outbox == []


def test_acceptance_captured_with_actor_time_evidence(
    conn: FakeDSQL, provider: Any
) -> None:
    conn.seed("project_customer_project", [_project("proj-1")])
    conn.seed("project_checklist", [_checklist("cl-1", "proj-1", "closure", None)])
    conn.seed(
        "project_checklist_item",
        [
            _item(
                "ci-acc",
                "cl-1",
                "Customer acceptance",
                mandatory=True,
                item_key="customerAcceptance",
            )
        ],
    )
    item, outbox = checklists.complete_checklist_item(
        provider, item_id="ci-acc", actor="pm-1", evidence_reference="ev-1"
    )
    assert item["state"] == "complete"
    # The acceptance row exists with actor + evidence.
    acceptances = conn.tables["project_customer_acceptance"]
    assert len(acceptances) == 1
    assert acceptances[0]["accepted_by_user_id"] == "pm-1"
    assert acceptances[0]["evidence_reference"] == "ev-1"
    assert len(outbox) == 1  # the checklist event (the acceptance rides the same txn)


def test_acceptance_completed_twice_with_different_key_is_409(
    conn: FakeDSQL, provider: Any
) -> None:
    conn.seed("project_customer_project", [_project("proj-1")])
    conn.seed("project_checklist", [_checklist("cl-1", "proj-1", "closure", None)])
    conn.seed(
        "project_checklist_item",
        [_item("ci-acc", "cl-1", "Customer acceptance", item_key="customerAcceptance")],
    )
    checklists.complete_checklist_item(
        provider, item_id="ci-acc", actor="pm-1", evidence_reference="ev-1"
    )
    # Completing it again (the acceptance already exists) → 409 ImmutableRecord.
    with pytest.raises(TmfApiError) as exc_info:
        checklists.complete_checklist_item(
            provider, item_id="ci-acc", actor="pm-2", evidence_reference="ev-2"
        )
    assert exc_info.value.reason == "ImmutableRecord"
    # The record is unchanged (still ev-1, pm-1).
    acceptance = conn.tables["project_customer_acceptance"][0]
    assert acceptance["evidence_reference"] == "ev-1"
    assert acceptance["accepted_by_user_id"] == "pm-1"


def test_acceptance_retrievable_after_closure(conn: FakeDSQL, provider: Any) -> None:
    conn.seed(
        "project_customer_project",
        [
            _project(
                "proj-1",
            )
        ],
    )
    conn.seed("project_checklist", [_checklist("cl-1", "proj-1", "closure", None)])
    conn.seed(
        "project_checklist_item",
        [_item("ci-acc", "cl-1", "Customer acceptance", item_key="customerAcceptance")],
    )
    checklists.complete_checklist_item(
        provider, item_id="ci-acc", actor="pm-1", evidence_reference="ev-1"
    )
    # The project closes (state → closed); the acceptance stays retrievable.
    conn.tables["project_customer_project"][0]["state"] = "closed"
    total, acceptances = checklists.list_acceptances(
        provider, offset=0, limit=10, customer_project_id="proj-1"
    )
    assert total == 1
    assert acceptances[0]["evidence_reference"] == "ev-1"
    fetched = checklists.get_acceptance(provider, acceptances[0]["id"])
    assert fetched is not None and fetched["accepted_by_user_id"] == "pm-1"


# --------------------------------------------------------------------------
# Revised-spec closure template invariant + template selection (task 4.8)
# --------------------------------------------------------------------------


def test_closure_template_create_without_acceptance_item_is_400(
    conn: FakeDSQL, provider: Any
) -> None:
    with pytest.raises(TmfApiError) as exc_info:
        checklists.create_template(
            provider,
            kind="closure",
            name="Bad closure",
            priority=1,
            active=True,
            items=[{"label": "Supplier invoice clearance", "mandatory": True}],
        )
    assert exc_info.value.kind.value == 400
    assert exc_info.value.reason == "ClosureAcceptanceItemRequired"
    # Nothing created, no audit row, no event.
    assert conn.tables.get("project_checklist_template", []) == []
    assert conn.tables.get("project_checklist_template_item", []) == []
    assert conn.tables.get("identity_audit_entry", []) == []
    assert conn.tables.get("project_outbox", []) == []


def test_closure_template_create_with_optional_acceptance_item_is_400(
    conn: FakeDSQL, provider: Any
) -> None:
    with pytest.raises(TmfApiError) as exc_info:
        checklists.create_template(
            provider,
            kind="closure",
            name="Optional acceptance",
            priority=1,
            active=True,
            items=[
                {
                    "label": "Customer acceptance",
                    "mandatory": False,
                    "item_key": "customerAcceptance",
                }
            ],
        )
    assert exc_info.value.kind.value == 400
    assert exc_info.value.reason == "ClosureAcceptanceItemRequired"
    assert conn.tables.get("project_checklist_template", []) == []
    assert conn.tables.get("identity_audit_entry", []) == []


def test_closure_template_create_with_mandatory_acceptance_item_succeeds(
    conn: FakeDSQL, provider: Any
) -> None:
    template = checklists.create_template(
        provider,
        kind="closure",
        name="Standard closure",
        priority=1,
        active=True,
        items=[
            {
                "label": "Customer acceptance",
                "mandatory": True,
                "item_key": "customerAcceptance",
            },
            {"label": "Supplier invoice clearance", "mandatory": True},
        ],
    )
    assert template["kind"] == "closure"
    assert [item["item_key"] for item in template["items"]] == [
        "customerAcceptance",
        None,
    ]
    assert template["items"][0]["mandatory"] is True
    assert len(conn.tables["project_checklist_template"]) == 1
    assert any(
        row.get("action") == "template.create"
        for row in conn.tables.get("identity_audit_entry", [])
    )


def test_closure_template_update_without_acceptance_item_is_400_unchanged(
    conn: FakeDSQL, provider: Any
) -> None:
    # A legacy closure template without the mandatory customerAcceptance item
    # (seeded directly — create refuses such a template).
    conn.seed(
        "project_checklist_template",
        [_template("tpl-legacy", "closure", priority=1)],
    )
    conn.seed(
        "project_checklist_template_item",
        [
            _template_item(
                "ti-legacy", "tpl-legacy", "Supplier invoice clearance", mandatory=True
            )
        ],
    )
    with pytest.raises(TmfApiError) as exc_info:
        checklists.update_template(
            provider, template_id="tpl-legacy", name="Renamed", active=False
        )
    assert exc_info.value.kind.value == 400
    assert exc_info.value.reason == "ClosureAcceptanceItemRequired"
    # Nothing changed: name/active intact, no update audit row.
    row = conn.tables["project_checklist_template"][0]
    assert row["name"] == "closure template"
    assert row["active"] is True
    assert not any(
        entry.get("action") == "template.update"
        for entry in conn.tables.get("identity_audit_entry", [])
    )


def test_closure_template_update_with_acceptance_item_succeeds(
    conn: FakeDSQL, provider: Any
) -> None:
    template = checklists.create_template(
        provider,
        kind="closure",
        name="Standard closure",
        priority=1,
        active=True,
        items=[
            {
                "label": "Customer acceptance",
                "mandatory": True,
                "item_key": "customerAcceptance",
            }
        ],
    )
    updated = checklists.update_template(
        provider,
        template_id=str(template["id"]),
        name="Retired closure",
        active=False,
    )
    assert updated["name"] == "Retired closure"
    assert updated["active"] is False
    assert any(
        row.get("action") == "template.update"
        for row in conn.tables.get("identity_audit_entry", [])
    )


def test_handoff_template_update_needs_no_acceptance_item(
    conn: FakeDSQL, provider: Any
) -> None:
    template = checklists.create_template(
        provider,
        kind="handoff",
        name="Standard handoff",
        priority=0,
        active=True,
        items=[],
    )
    updated = checklists.update_template(
        provider,
        template_id=str(template["id"]),
        name="Renamed handoff",
        active=False,
    )
    assert updated["name"] == "Renamed handoff"
    assert updated["active"] is False


def test_instantiate_explicit_unknown_template_is_404(conn: FakeDSQL) -> None:
    conn.seed("project_customer_project", [_project("proj-1")])
    with pytest.raises(TmfApiError) as exc_info:
        db.transaction(
            lambda connection: checklists.instantiate_checklists(
                connection, project_id="proj-1", handoff_template_id="missing-template"
            ),
            provider=deps.get_provider(),
        )
    assert exc_info.value.kind.value == 404
    assert exc_info.value.reason == "NotFound"
    assert conn.tables.get("project_checklist", []) == []


def test_instantiate_explicit_wrong_kind_template_is_404(conn: FakeDSQL) -> None:
    # A closure template id passed as handoffTemplateId → 404, no instance.
    conn.seed(
        "project_checklist_template",
        [_template("tpl-closure", "closure", priority=1)],
    )
    conn.seed(
        "project_checklist_template_item",
        [
            _template_item(
                "ti-acc",
                "tpl-closure",
                "Customer acceptance",
                mandatory=True,
                item_key="customerAcceptance",
            )
        ],
    )
    conn.seed("project_customer_project", [_project("proj-1")])
    with pytest.raises(TmfApiError) as exc_info:
        db.transaction(
            lambda connection: checklists.instantiate_checklists(
                connection, project_id="proj-1", handoff_template_id="tpl-closure"
            ),
            provider=deps.get_provider(),
        )
    assert exc_info.value.kind.value == 404
    assert exc_info.value.reason == "NotFound"
    assert conn.tables.get("project_checklist", []) == []


def test_instantiate_explicit_handoff_template_as_closure_is_404(
    conn: FakeDSQL,
) -> None:
    conn.seed(
        "project_checklist_template", [_template("tpl-handoff", "handoff", priority=1)]
    )
    conn.seed("project_customer_project", [_project("proj-1")])
    with pytest.raises(TmfApiError) as exc_info:
        db.transaction(
            lambda connection: checklists.instantiate_checklists(
                connection, project_id="proj-1", closure_template_id="tpl-handoff"
            ),
            provider=deps.get_provider(),
        )
    assert exc_info.value.kind.value == 404
    assert exc_info.value.reason == "NotFound"
    assert conn.tables.get("project_checklist", []) == []


def test_instantiate_inactive_only_template_no_instance(conn: FakeDSQL) -> None:
    # No *active* template of the kind → no checklist instance.
    conn.seed(
        "project_checklist_template",
        [_template("tpl-inactive", "handoff", active=False)],
    )
    conn.seed(
        "project_checklist_template_item",
        [_template_item("ti-1", "tpl-inactive", "A")],
    )
    conn.seed("project_customer_project", [_project("proj-1")])
    db.transaction(
        lambda connection: checklists.instantiate_checklists(
            connection, project_id="proj-1"
        ),
        provider=deps.get_provider(),
    )
    assert conn.tables.get("project_checklist", []) == []


# --------------------------------------------------------------------------
# Revised-spec acceptance integrity and scoping (task 4.9)
# --------------------------------------------------------------------------


def test_handoff_item_with_acceptance_key_never_captures_acceptance(
    conn: FakeDSQL, provider: Any
) -> None:
    """Only the closure checklist's reserved ``customerAcceptance`` item
    captures the acceptance: a handoff item carrying the same key is an
    ordinary checklist item (no acceptance row, one checklist event)."""
    conn.seed("project_customer_project", [_project("proj-1")])
    conn.seed("project_checklist", [_checklist("cl-1", "proj-1", "handoff", None)])
    conn.seed(
        "project_checklist_item",
        [
            _item(
                "ci-acc",
                "cl-1",
                "Customer acceptance",
                mandatory=True,
                item_key="customerAcceptance",
            )
        ],
    )
    item, outbox = checklists.complete_checklist_item(
        provider, item_id="ci-acc", actor="pm-1", evidence_reference="ev-1"
    )
    assert item["state"] == "complete"
    assert conn.tables.get("project_customer_acceptance", []) == []
    assert len(outbox) == 1


def test_only_reserved_closure_item_completion_inserts_acceptance(
    conn: FakeDSQL, provider: Any
) -> None:
    """The reserved closure item's completion is the only INSERT path into
    ``project_customer_acceptance``; no UPDATE/DELETE statement touches it."""
    conn.seed("project_customer_project", [_project("proj-1")])
    conn.seed("project_checklist", [_checklist("cl-1", "proj-1", "closure", None)])
    conn.seed(
        "project_checklist_item",
        [
            _item(
                "ci-acc",
                "cl-1",
                "Customer acceptance",
                mandatory=True,
                item_key="customerAcceptance",
            ),
            _item("ci-other", "cl-1", "Supplier invoice clearance", mandatory=True),
        ],
    )
    checklists.complete_checklist_item(provider, item_id="ci-other", actor="pm-1")
    assert conn.tables.get("project_customer_acceptance", []) == []
    checklists.complete_checklist_item(
        provider, item_id="ci-acc", actor="pm-1", evidence_reference="ev-1"
    )
    assert len(conn.tables["project_customer_acceptance"]) == 1
    acceptance_sql = [
        sql for sql, _params in conn.executed if "project_customer_acceptance" in sql
    ]
    inserts = [
        sql for sql in acceptance_sql if sql.lstrip().upper().startswith("INSERT")
    ]
    assert len(inserts) == 1
    assert "INSERT INTO project_customer_acceptance" in inserts[0]
    assert not any(
        statement in sql.upper()
        for sql in acceptance_sql
        for statement in ("UPDATE", "DELETE")
    )


def test_second_acceptance_capture_leaves_one_row_unchanged(
    conn: FakeDSQL, provider: Any
) -> None:
    conn.seed("project_customer_project", [_project("proj-1")])
    conn.seed("project_checklist", [_checklist("cl-1", "proj-1", "closure", None)])
    conn.seed(
        "project_checklist_item",
        [
            _item(
                "ci-acc",
                "cl-1",
                "Customer acceptance",
                mandatory=True,
                item_key="customerAcceptance",
            )
        ],
    )
    checklists.complete_checklist_item(
        provider, item_id="ci-acc", actor="pm-1", evidence_reference="ev-1"
    )
    first_row = dict(conn.tables["project_customer_acceptance"][0])
    with pytest.raises(TmfApiError) as exc_info:
        checklists.complete_checklist_item(
            provider, item_id="ci-acc", actor="pm-2", evidence_reference="ev-2"
        )
    assert exc_info.value.kind.value == 409
    assert exc_info.value.reason == "ImmutableRecord"
    assert conn.tables["project_customer_acceptance"] == [first_row]


def test_list_acceptances_filters_by_customer_project_ids(
    conn: FakeDSQL, provider: Any
) -> None:
    conn.seed(
        "project_customer_acceptance",
        [
            {
                "id": "acc-1",
                "customer_project_id": "proj-1",
                "accepted_by_user_id": "pm-1",
                "accepted_at": NOW,
                "evidence_reference": "ev-1",
            },
            {
                "id": "acc-2",
                "customer_project_id": "proj-2",
                "accepted_by_user_id": "pm-2",
                "accepted_at": NOW,
                "evidence_reference": "ev-2",
            },
        ],
    )
    total, rows = checklists.list_acceptances(
        provider, offset=0, limit=10, customer_project_ids=["proj-1"]
    )
    assert total == 1
    assert [row["id"] for row in rows] == ["acc-1"]


# --------------------------------------------------------------------------
# SQL composition (design §E.0.5 / §F.1; task 8.5)
# --------------------------------------------------------------------------


def _flagged_sql_constructions(source: str) -> list[tuple[int, str]]:
    """The §F.1 SQL-shape approximation over construction nodes in a source."""
    import ast
    import re

    sql_shape = re.compile(
        r"SELECT\b|INSERT\s+INTO|DELETE\s+FROM|UPDATE\s+\S+\s+SET|ORDER\s+BY|WHERE"
    )
    tree = ast.parse(source)
    consts: dict[str, str] = {}
    for node in tree.body:
        val: ast.expr | None = None
        targets: list[ast.expr] = []
        if isinstance(node, ast.Assign):
            val = node.value
            targets = list(node.targets)
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            val = node.value
            targets = [node.target]
        if isinstance(val, ast.Constant) and isinstance(val.value, str):
            for target in targets:
                if isinstance(target, ast.Name):
                    consts[target.id] = val.value

    def is_static(node: ast.AST) -> bool:
        if isinstance(node, ast.Constant):
            return isinstance(node.value, str)
        if isinstance(node, ast.Name):
            return node.id in consts
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
            return is_static(node.left) and is_static(node.right)
        return False

    def text_of(node: ast.AST) -> str:
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return node.value
        if isinstance(node, ast.Name):
            return consts.get(node.id, "<dyn>")
        if isinstance(node, ast.JoinedStr):
            return "".join(
                v.value
                if isinstance(v, ast.Constant) and isinstance(v.value, str)
                else "<dyn>"
                for v in node.values
            )
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
            return text_of(node.left) + text_of(node.right)
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Mod):
            return text_of(node.left) + "<dyn>"
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            if node.func.attr == "format":
                return text_of(node.func.value) + "<dyn>"
            if node.func.attr == "join":
                return "<dyn>"
        return "<dyn>"

    found: list[tuple[int, str]] = []

    def walk(node: ast.AST) -> None:
        kind: str | None = None
        if isinstance(node, ast.JoinedStr):
            kind = "f-string"
        elif isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
            if is_static(node):
                return  # statically-constant concatenation stays unflagged (§E.1(f))
            kind = "concatenation"
        elif isinstance(node, ast.BinOp) and isinstance(node.op, ast.Mod):
            kind = "percent-format"
        elif (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr in ("format", "join")
        ):
            kind = f".{node.func.attr}"
        if kind is not None and sql_shape.search(text_of(node)):
            found.append((getattr(node, "lineno", 0), kind))
            return
        for child in ast.iter_child_nodes(node):
            walk(child)

    walk(tree)
    return found


def test_module_carries_no_flagged_sql_constructions() -> None:
    """Task 8.5 (design §E.0.5 / §E.1(b), §F.1): the domain module composes
    every statement through the validated ``galaxy_common.db`` helpers — no
    f-string or dynamically-concatenated SQL construction remains."""
    from pathlib import Path

    source = Path(checklists.__file__).read_text()
    assert _flagged_sql_constructions(source) == []


# --------------------------------------------------------------------------
# composed-statement goldens (design §E.3; task 8.5)
# --------------------------------------------------------------------------

#: Pre-migration SQL text captured from the module constants before the
#: §E.0.5 migration (m-3184): exact equality proves ``select_from``/
#: ``count_from`` regenerate every statement byte-identically.
_CHECKLIST_CONSTANT_GOLDENS: dict[str, str] = {
    "_SELECT_TEMPLATE_BY_ID": (
        "SELECT id, kind, name, priority, active, created_at, updated_at "
        "FROM project_checklist_template WHERE id = %s"
    ),
    "_SELECT_TEMPLATES_BY_KIND": (
        "SELECT id, kind, name, priority, active, created_at, updated_at "
        "FROM project_checklist_template WHERE kind = %s AND active = %s "
        "ORDER BY priority ASC"
    ),
    "_SELECT_TEMPLATE_ITEMS": (
        "SELECT id, template_id, label, mandatory, item_key, default_owner_user_id, "
        "document_type_binding, position FROM project_checklist_template_item "
        "WHERE template_id = %s ORDER BY position ASC"
    ),
    "_SELECT_CHECKLIST_BY_ID": (
        "SELECT id, customer_project_id, kind, template_id, created_at "
        "FROM project_checklist WHERE id = %s"
    ),
    "_SELECT_CHECKLIST_BY_PROJECT_KIND": (
        "SELECT id, customer_project_id, kind, template_id, created_at "
        "FROM project_checklist WHERE customer_project_id = %s AND kind = %s"
    ),
    "_COUNT_CHECKLISTS_BY_TEMPLATE": (
        "SELECT COUNT(*) FROM project_checklist WHERE template_id = %s"
    ),
    "_SELECT_ITEM_BY_ID": (
        "SELECT id, project_checklist_id, template_item_id, item_key, label, "
        "mandatory, state, assigned_to_user_id, completed_by_user_id, "
        "completed_at, created_at FROM project_checklist_item WHERE id = %s"
    ),
    "_SELECT_ITEMS_BY_CHECKLIST": (
        "SELECT id, project_checklist_id, template_item_id, item_key, label, "
        "mandatory, state, assigned_to_user_id, completed_by_user_id, "
        "completed_at, created_at FROM project_checklist_item "
        "WHERE project_checklist_id = %s"
    ),
    "_COUNT_OPEN_MANDATORY": (
        "SELECT COUNT(*) FROM project_checklist_item WHERE project_checklist_id = %s "
        "AND mandatory = %s AND state = %s"
    ),
    "_LIST_OPEN_MANDATORY": (
        "SELECT id, project_checklist_id, template_item_id, item_key, label, "
        "mandatory, state, assigned_to_user_id, completed_by_user_id, "
        "completed_at, created_at FROM project_checklist_item "
        "WHERE project_checklist_id = %s AND mandatory = %s AND state = %s "
        "ORDER BY created_at ASC"
    ),
    "_SELECT_ACCEPTANCE_BY_ID": (
        "SELECT id, customer_project_id, accepted_by_user_id, accepted_at, "
        "evidence_reference FROM project_customer_acceptance WHERE id = %s"
    ),
    "_SELECT_ACCEPTANCE_BY_PROJECT": (
        "SELECT id, customer_project_id, accepted_by_user_id, accepted_at, "
        "evidence_reference FROM project_customer_acceptance "
        "WHERE customer_project_id = %s"
    ),
}

#: The captured count + page statements per list helper for zero, one and all
#: filters (offset 2, limit 5) — parameter order is pinned alongside the text.
_CHECKLIST_LIST_GOLDENS: tuple[
    tuple[str, Callable[..., Any], dict[str, Any], list[tuple[str, Any]]], ...
] = (
    (
        "list_templates_zero_filters",
        checklists.list_templates,
        {},
        [
            ("SELECT COUNT(*) FROM project_checklist_template", ()),
            (
                (
                    "SELECT id, kind, name, priority, active, created_at, updated_at "
                    "FROM project_checklist_template ORDER BY priority ASC "
                    "LIMIT %s OFFSET %s"
                ),
                (5, 2),
            ),
        ],
    ),
    (
        "list_templates_kind",
        checklists.list_templates,
        {"kind": "handoff"},
        [
            (
                "SELECT COUNT(*) FROM project_checklist_template WHERE kind = %s",
                ("handoff",),
            ),
            (
                (
                    "SELECT id, kind, name, priority, active, created_at, updated_at "
                    "FROM project_checklist_template WHERE kind = %s "
                    "ORDER BY priority ASC LIMIT %s OFFSET %s"
                ),
                ("handoff", 5, 2),
            ),
        ],
    ),
    (
        "list_templates_active",
        checklists.list_templates,
        {"active": True},
        [
            (
                "SELECT COUNT(*) FROM project_checklist_template WHERE active = %s",
                (True,),
            ),
            (
                (
                    "SELECT id, kind, name, priority, active, created_at, updated_at "
                    "FROM project_checklist_template WHERE active = %s "
                    "ORDER BY priority ASC LIMIT %s OFFSET %s"
                ),
                (True, 5, 2),
            ),
        ],
    ),
    (
        "list_templates_all_filters",
        checklists.list_templates,
        {"kind": "handoff", "active": True},
        [
            (
                (
                    "SELECT COUNT(*) FROM project_checklist_template "
                    "WHERE kind = %s AND active = %s"
                ),
                ("handoff", True),
            ),
            (
                (
                    "SELECT id, kind, name, priority, active, created_at, updated_at "
                    "FROM project_checklist_template "
                    "WHERE kind = %s AND active = %s ORDER BY priority ASC "
                    "LIMIT %s OFFSET %s"
                ),
                ("handoff", True, 5, 2),
            ),
        ],
    ),
    (
        "list_checklists_zero_filters",
        checklists.list_checklists,
        {},
        [
            ("SELECT COUNT(*) FROM project_checklist", ()),
            (
                (
                    "SELECT id, customer_project_id, kind, template_id, created_at "
                    "FROM project_checklist ORDER BY created_at ASC "
                    "LIMIT %s OFFSET %s"
                ),
                (5, 2),
            ),
        ],
    ),
    (
        "list_checklists_project",
        checklists.list_checklists,
        {"customer_project_id": "p-1"},
        [
            (
                (
                    "SELECT COUNT(*) FROM project_checklist "
                    "WHERE customer_project_id = %s"
                ),
                ("p-1",),
            ),
            (
                (
                    "SELECT id, customer_project_id, kind, template_id, created_at "
                    "FROM project_checklist WHERE customer_project_id = %s "
                    "ORDER BY created_at ASC LIMIT %s OFFSET %s"
                ),
                ("p-1", 5, 2),
            ),
        ],
    ),
    (
        "list_checklists_kind",
        checklists.list_checklists,
        {"kind": "handoff"},
        [
            (
                "SELECT COUNT(*) FROM project_checklist WHERE kind = %s",
                ("handoff",),
            ),
            (
                (
                    "SELECT id, customer_project_id, kind, template_id, created_at "
                    "FROM project_checklist WHERE kind = %s "
                    "ORDER BY created_at ASC LIMIT %s OFFSET %s"
                ),
                ("handoff", 5, 2),
            ),
        ],
    ),
    (
        "list_checklists_all_filters",
        checklists.list_checklists,
        {"customer_project_id": "p-1", "kind": "handoff"},
        [
            (
                (
                    "SELECT COUNT(*) FROM project_checklist "
                    "WHERE customer_project_id = %s AND kind = %s"
                ),
                ("p-1", "handoff"),
            ),
            (
                (
                    "SELECT id, customer_project_id, kind, template_id, created_at "
                    "FROM project_checklist WHERE customer_project_id = %s AND kind = %s "
                    "ORDER BY created_at ASC LIMIT %s OFFSET %s"
                ),
                ("p-1", "handoff", 5, 2),
            ),
        ],
    ),
    (
        "list_checklist_items_zero_filters",
        checklists.list_checklist_items,
        {},
        [
            ("SELECT COUNT(*) FROM project_checklist_item", ()),
            (
                (
                    "SELECT id, project_checklist_id, template_item_id, item_key, label, "
                    "mandatory, state, assigned_to_user_id, completed_by_user_id, "
                    "completed_at, created_at FROM project_checklist_item "
                    "ORDER BY created_at ASC LIMIT %s OFFSET %s"
                ),
                (5, 2),
            ),
        ],
    ),
    (
        "list_checklist_items_checklist",
        checklists.list_checklist_items,
        {"project_checklist_id": "cl-1"},
        [
            (
                (
                    "SELECT COUNT(*) FROM project_checklist_item "
                    "WHERE project_checklist_id = %s"
                ),
                ("cl-1",),
            ),
            (
                (
                    "SELECT id, project_checklist_id, template_item_id, item_key, label, "
                    "mandatory, state, assigned_to_user_id, completed_by_user_id, "
                    "completed_at, created_at FROM project_checklist_item "
                    "WHERE project_checklist_id = %s ORDER BY created_at ASC "
                    "LIMIT %s OFFSET %s"
                ),
                ("cl-1", 5, 2),
            ),
        ],
    ),
    (
        "list_checklist_items_state",
        checklists.list_checklist_items,
        {"state": "open"},
        [
            (
                "SELECT COUNT(*) FROM project_checklist_item WHERE state = %s",
                ("open",),
            ),
            (
                (
                    "SELECT id, project_checklist_id, template_item_id, item_key, label, "
                    "mandatory, state, assigned_to_user_id, completed_by_user_id, "
                    "completed_at, created_at FROM project_checklist_item "
                    "WHERE state = %s ORDER BY created_at ASC LIMIT %s OFFSET %s"
                ),
                ("open", 5, 2),
            ),
        ],
    ),
    (
        "list_checklist_items_all_filters",
        checklists.list_checklist_items,
        {"project_checklist_id": "cl-1", "state": "open"},
        [
            (
                (
                    "SELECT COUNT(*) FROM project_checklist_item "
                    "WHERE project_checklist_id = %s AND state = %s"
                ),
                ("cl-1", "open"),
            ),
            (
                (
                    "SELECT id, project_checklist_id, template_item_id, item_key, label, "
                    "mandatory, state, assigned_to_user_id, completed_by_user_id, "
                    "completed_at, created_at FROM project_checklist_item "
                    "WHERE project_checklist_id = %s AND state = %s "
                    "ORDER BY created_at ASC LIMIT %s OFFSET %s"
                ),
                ("cl-1", "open", 5, 2),
            ),
        ],
    ),
    (
        "list_acceptances_zero_filters",
        checklists.list_acceptances,
        {},
        [
            ("SELECT COUNT(*) FROM project_customer_acceptance", ()),
            (
                (
                    "SELECT id, customer_project_id, accepted_by_user_id, accepted_at, "
                    "evidence_reference FROM project_customer_acceptance "
                    "ORDER BY accepted_at ASC LIMIT %s OFFSET %s"
                ),
                (5, 2),
            ),
        ],
    ),
    (
        "list_acceptances_project",
        checklists.list_acceptances,
        {"customer_project_id": "p-1"},
        [
            (
                (
                    "SELECT COUNT(*) FROM project_customer_acceptance "
                    "WHERE customer_project_id = %s"
                ),
                ("p-1",),
            ),
            (
                (
                    "SELECT id, customer_project_id, accepted_by_user_id, accepted_at, "
                    "evidence_reference FROM project_customer_acceptance "
                    "WHERE customer_project_id = %s ORDER BY accepted_at ASC "
                    "LIMIT %s OFFSET %s"
                ),
                ("p-1", 5, 2),
            ),
        ],
    ),
)


def test_composed_select_constants_match_captured_sql() -> None:
    """Byte-identity proof (§E.3; task 8.5): every migrated SELECT/COUNT
    constant equals the text captured before the migration."""
    for name, expected in _CHECKLIST_CONSTANT_GOLDENS.items():
        assert getattr(checklists, name) == expected


@pytest.mark.parametrize(
    ("call", "filters", "expected"),
    [
        (call, filters, expected)
        for _name, call, filters, expected in _CHECKLIST_LIST_GOLDENS
    ],
    ids=[name for name, *_rest in _CHECKLIST_LIST_GOLDENS],
)
def test_list_helpers_compose_captured_sql(
    call: Callable[..., Any],
    filters: dict[str, Any],
    expected: list[tuple[str, Any]],
) -> None:
    """Byte-identity proof (§E.3; task 8.5): each list helper composes the
    captured count + page statements for zero, one and all filters, with every
    filter value bound in parameter order (limit 5, offset 2 at the tail)."""
    conn = FakeDSQL()
    total, rows = call(FakeDSQLProvider(conn), offset=2, limit=5, **filters)
    assert total == 0
    assert rows == []
    assert conn.executed == expected

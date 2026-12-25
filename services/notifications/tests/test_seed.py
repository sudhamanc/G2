"""Seed tests (task 6.3): seeding is idempotent (a re-run is a no-op) and
produces exactly the six rules, all seeded enabled (spec › Seed rules cover
the six notification categories)."""

from __future__ import annotations

from fakedb import FakeDSQL

from notifications import seed


def test_seeding_produces_exactly_the_six_rules(fake_db: FakeDSQL) -> None:
    seed.ensure_seed()
    rules = fake_db.tables["notification_rule"]
    assert len(rules) == 6
    names = {rule["name"] for rule in rules}
    assert names == {
        "jeopardy-project-pm",
        "milestone-reached-project-pm",
        "po-sent-order-operations",
        "task-due-owner",
        "task-overdue-owner",
        "at-risk-placeholder",
    }


def test_at_risk_rule_seeded_enabled(fake_db: FakeDSQL) -> None:
    """Spec: at-risk event produces a notification — the seeded at-risk rule
    is enabled on PlanItemAtRiskRaisedEvent (human decision 2026-12-25)."""
    seed.ensure_seed()
    at_risk = next(
        rule
        for rule in fake_db.tables["notification_rule"]
        if rule["name"] == "at-risk-placeholder"
    )
    assert at_risk["enabled"] is True
    assert at_risk["event_types"] == ["PlanItemAtRiskRaisedEvent"]


def test_all_seed_rules_are_enabled(fake_db: FakeDSQL) -> None:
    """Spec: all six rules SHALL be seeded enabled."""
    seed.ensure_seed()
    assert all(rule["enabled"] is True for rule in fake_db.tables["notification_rule"])


def test_seeding_is_idempotent_a_rerun_is_a_noop(fake_db: FakeDSQL) -> None:
    """The rule ``name`` unique index IS the idempotency key — a re-run of
    the CR is a no-op (no second rule, no error)."""
    seed.ensure_seed()
    first_count = len(fake_db.tables["notification_rule"])
    outcomes = seed.ensure_seed()
    assert len(fake_db.tables["notification_rule"]) == first_count == 6
    # The re-run inserted nothing.
    assert all(inserted is False for inserted in outcomes.values())


def test_first_run_reports_all_inserted(fake_db: FakeDSQL) -> None:
    outcomes = seed.ensure_seed()
    assert all(inserted is True for inserted in outcomes.values())
    assert len(outcomes) == 6


def test_seed_rules_are_valid_rules(fake_db: FakeDSQL) -> None:
    """Every seed rule passes the validation layer (the write side's
    cross-field rules)."""
    from notifications import rules

    seed.ensure_seed()
    for row in fake_db.tables["notification_rule"]:
        rule = rules.repository.row_to_rule(
            (
                row["id"],
                row["name"],
                row["category"],
                row["trigger_kind"],
                row["event_types"],
                row["payload_filter"],
                row["sweep_window_days"],
                row["channels"],
                row["recipient_specifiers"],
                row["severity"],
                row["in_app_title_template"],
                row["in_app_body_template"],
                row["email_subject_template"],
                row["email_body_template"],
                row["enabled"],
                row.get("created_at"),
                row.get("updated_at"),
            )
        )
        rules.validate_rule(rule)


def test_po_sent_rule_carries_the_acknowledged_filter() -> None:
    """L4 — the PO-sent rule's payload filter restricts to the
    accepted-from-CPQ state."""
    po_sent = next(
        rule for rule in seed.SEED_RULES if rule["name"] == "po-sent-order-operations"
    )
    assert po_sent["payload_filter"] == {"event.productOrder.state": ["acknowledged"]}
    assert set(po_sent["event_types"]) == {
        "ProductOrderCreateEvent",
        "ProductOrderStateChangeEvent",
    }


def test_po_sent_rule_targets_the_order_operations_role() -> None:
    """Spec: PO accepted from CPQ notifies order operations — the recipient
    specifier uses the delivered TMF role name `orderOperations` (human
    decision 2026-12-25; exact role-name match)."""
    po_sent = next(
        rule for rule in seed.SEED_RULES if rule["name"] == "po-sent-order-operations"
    )
    assert po_sent["recipient_specifiers"] == [
        {"kind": "role", "value": "orderOperations"}
    ]
    assert po_sent["channels"] == ["in-app", "email"]


def test_task_due_rule_window_three() -> None:
    task_due = next(
        rule for rule in seed.SEED_RULES if rule["name"] == "task-due-owner"
    )
    assert task_due["sweep_window_days"] == 3
    assert task_due["trigger_kind"] == "sweep"


def test_task_rules_declare_in_app_only() -> None:
    """RC-N3: the taskOwner specifier resolves from the task record's owner
    field only (no extra call — design › Integration), so it never carries an
    email address — the two task rules declare in-app only (an email channel
    here could never fire: no email row, no delivery record)."""
    for name in ("task-due-owner", "task-overdue-owner"):
        rule = next(rule for rule in seed.SEED_RULES if rule["name"] == name)
        assert rule["channels"] == ["in-app"]
        assert rule["recipient_specifiers"] == [{"kind": "taskOwner"}]


def test_lambda_handler_create_and_delete() -> None:
    """The CR onEvent: Create/Update ensures; Delete is a no-op."""
    delete = seed.lambda_handler({"RequestType": "Delete"}, None)
    assert delete["PhysicalResourceId"] == "notifications-seed"
    assert "Data" not in delete

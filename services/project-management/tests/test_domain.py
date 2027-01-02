"""Unit tests for the pure domain logic (task 3.1)."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from galaxy_common.tmf import TmfApiError, TmfErrorKind

from project_management import domain

# --------------------------------------------------------------------------
# RAID/task state machines (T10)
# --------------------------------------------------------------------------


class TestRaStateMachine:
    @pytest.mark.parametrize(
        ("current", "target"),
        [
            ("open", "inProgress"),
            (
                "open",
                "closed",
            ),  # the forward skip — the spec's "risk raised and closed"
            ("inProgress", "closed"),
        ],
    )
    def test_allowed_transitions(self, current: str, target: str) -> None:
        domain.validate_ra_transition(current=current, target=target)  # no raise

    @pytest.mark.parametrize(
        ("current", "target"),
        [
            ("closed", "open"),
            ("closed", "inProgress"),
            ("closed", "closed"),  # same-status is a no-op — allowed
            ("inProgress", "open"),
        ],
    )
    def test_rejected_transitions(self, current: str, target: str) -> None:
        if current == target:
            domain.validate_ra_transition(current=current, target=target)
            return
        with pytest.raises(TmfApiError) as excinfo:
            domain.validate_ra_transition(current=current, target=target)
        assert excinfo.value.kind is TmfErrorKind.STATE_CONFLICT
        assert excinfo.value.reason == "StateConflict"
        assert excinfo.value.code == "409"

    def test_terminal_reopen_is_rejected(self) -> None:
        """T10: a terminal status rejects ANY further transition."""
        with pytest.raises(TmfApiError):
            domain.validate_ra_transition(current="closed", target="open")

    def test_unknown_current_rejects(self) -> None:
        with pytest.raises(TmfApiError):
            domain.validate_ra_transition(current="bogus", target="open")


class TestTaskStateMachine:
    @pytest.mark.parametrize(
        ("current", "target"),
        [("open", "inProgress"), ("open", "completed"), ("inProgress", "completed")],
    )
    def test_allowed_transitions(self, current: str, target: str) -> None:
        domain.validate_task_transition(current=current, target=target)

    def test_terminal_reopen_is_rejected(self) -> None:
        with pytest.raises(TmfApiError):
            domain.validate_task_transition(current="completed", target="open")

    def test_backward_is_rejected(self) -> None:
        with pytest.raises(TmfApiError):
            domain.validate_task_transition(current="completed", target="inProgress")


def test_transition_entry_is_built_server_side() -> None:
    """T10: the entry carries {from, to, at, by} from the caller — never from
    the payload."""
    at = datetime(2026, 12, 8, 12, 0, 0, tzinfo=UTC)
    entry = domain.transition_entry(
        from_status="open", to_status="closed", at=at, by="user-pm"
    )
    assert entry == {
        "from": "open",
        "to": "closed",
        "at": at.isoformat(),
        "by": "user-pm",
    }
    creation = domain.transition_entry(
        from_status=None, to_status="open", at=at, by="user-pm"
    )
    assert "from" not in creation  # the contract's RaTransition.from is optional


# --------------------------------------------------------------------------
# Closed payload rules (T3)
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "key", ["id", "customerExternalId", "externalId", "source", "raType", "transitions"]
)
def test_non_patchable_key_is_rejected_naming_it(key: str) -> None:
    with pytest.raises(TmfApiError) as excinfo:
        domain.validate_patch_keys({key: "x"}, domain.CUSTOMER_PROJECT_PATCHABLE)
    assert excinfo.value.kind is TmfErrorKind.VALIDATION
    assert key in (excinfo.value.message or "")


def test_patchable_keys_pass() -> None:
    domain.validate_patch_keys(
        {"name": "n", "description": "d", "state": "closed"},
        domain.CUSTOMER_PROJECT_PATCHABLE,
    )
    domain.validate_patch_keys(
        {
            "title": "t",
            "description": "d",
            "owner": "o",
            "dueDate": "x",
            "status": "closed",
        },
        domain.RA_ITEM_PATCHABLE,
    )


def test_unknown_key_is_rejected_too() -> None:
    with pytest.raises(TmfApiError):
        domain.validate_patch_keys({"bogus": 1}, domain.PROJECT_TASK_PATCHABLE)


# --------------------------------------------------------------------------
# fields= allow-lists
# --------------------------------------------------------------------------


def test_fields_allow_lists_cover_the_contract_schemas() -> None:
    assert "customerExternalId" in domain.CUSTOMER_PROJECT_FIELDS
    assert "rolledUpStatus" in domain.PROJECT_SITE_FIELDS
    assert "jeopardyReason" in domain.MILESTONE_FIELDS
    assert "transitions" in domain.RA_ITEM_FIELDS
    assert "raType" not in domain.PROJECT_TASK_FIELDS
    assert "raType" in domain.RA_ITEM_FIELDS


# --------------------------------------------------------------------------
# Roll-up rules (pure)
# --------------------------------------------------------------------------


class TestRollupSiteStatus:
    def test_empty_site_is_pending(self) -> None:
        assert domain.rollup_site_status([]) == "pending"

    def test_all_cancelled_is_cancelled(self) -> None:
        assert domain.rollup_site_status(["cancelled", "cancelled"]) == "cancelled"

    def test_cancelled_items_excluded_from_active_rollup(self) -> None:
        """The spec's cancellation scenario: cancelled items no longer count
        as in progress."""
        assert domain.rollup_site_status(["cancelled", "completed"]) == "completed"
        assert domain.rollup_site_status(["cancelled", "inProgress"]) == "inProgress"

    def test_final_failure(self) -> None:
        assert domain.rollup_site_status(["failed", "completed"]) == "failed"
        assert domain.rollup_site_status(["rejected"]) == "failed"

    def test_all_completed(self) -> None:
        assert domain.rollup_site_status(["completed", "completed"]) == "completed"

    def test_all_pre_execution_is_pending(self) -> None:
        assert domain.rollup_site_status(["pending", "held"]) == "pending"

    def test_mixed_active_is_in_progress(self) -> None:
        assert domain.rollup_site_status(["acknowledged", "inProgress"]) == "inProgress"


class TestMilestoneAchievable:
    def test_all_completed(self) -> None:
        assert domain.milestone_achievable(["completed", "completed"]) is True

    def test_cancelled_items_do_not_contribute(self) -> None:
        """D7: a cancelled order's items do not contribute to achievement."""
        assert domain.milestone_achievable(["completed", "cancelled"]) is False

    def test_empty_is_not_achievable(self) -> None:
        assert domain.milestone_achievable([]) is False


class TestMilestoneJeopardy:
    def test_any_item_in_jeopardy_rolls_up_naming_only_the_item_id(self) -> None:
        items = [
            {"order_item_id": "oi-1", "jeopardy": False},
            {"order_item_id": "oi-9", "jeopardy": True},
        ]
        jeopardy, reason = domain.milestone_jeopardy(items)
        assert jeopardy is True
        assert reason == "order item oi-9 in jeopardy"
        # T6: the reason names ONLY the item id — no signal text.
        assert "plan" not in (reason or "")

    def test_all_recovered_clears(self) -> None:
        items = [{"order_item_id": "oi-9", "jeopardy": False}]
        assert domain.milestone_jeopardy(items) == (False, None)


# --------------------------------------------------------------------------
# Jeopardy forward-seam payload validation (T6)
# --------------------------------------------------------------------------


def test_valid_jeopardy_payload() -> None:
    signal = domain.validate_jeopardy_payload(
        {
            "orderId": "po-1",
            "orderItemId": "oi-9",
            "jeopardy": True,
            "reason": "timer fired",
            "at": "2026-12-08T00:00:00+00:00",
        }
    )
    assert signal.order_id == "po-1"
    assert signal.order_item_id == "oi-9"
    assert signal.jeopardy is True
    assert signal.reason == "timer fired"


def test_minimal_jeopardy_payload_without_reason_and_at() -> None:
    signal = domain.validate_jeopardy_payload(
        {"orderId": "po-1", "orderItemId": "oi-9", "jeopardy": False}
    )
    assert signal.reason is None
    assert signal.at is None


def test_jeopardy_reason_is_normalized_before_storage() -> None:
    """S-1: the raw external reason is never stored verbatim — control
    characters are stripped and the length capped."""
    signal = domain.validate_jeopardy_payload(
        {
            "orderId": "po-1",
            "orderItemId": "oi-9",
            "jeopardy": True,
            "reason": "x\x00\x1b[31m" + "y" * 600,
        }
    )
    assert signal.reason is not None
    assert "\x00" not in signal.reason
    assert "\x1b" not in signal.reason
    assert len(signal.reason) <= 500


@pytest.mark.parametrize(
    "payload",
    [
        None,
        "not-an-object",
        [],
        {"orderItemId": "oi-9", "jeopardy": True},  # missing orderId
        {"orderId": "", "orderItemId": "oi-9", "jeopardy": True},
        {"orderId": "po-1", "jeopardy": True},  # missing orderItemId
        {"orderId": "po-1", "orderItemId": "oi-9"},  # missing jeopardy
        {"orderId": "po-1", "orderItemId": "oi-9", "jeopardy": "yes"},  # not a bool
        {"orderId": "po-1", "orderItemId": "oi-9", "jeopardy": True, "reason": 5},
    ],
)
def test_malformed_jeopardy_payload_is_rejected(payload: object) -> None:
    with pytest.raises(TmfApiError) as excinfo:
        domain.validate_jeopardy_payload(payload)
    assert excinfo.value.kind is TmfErrorKind.VALIDATION


# --------------------------------------------------------------------------
# Consumer error classification
# --------------------------------------------------------------------------


def test_permanent_and_transient_classification() -> None:
    assert domain.is_permanent(TmfApiError(TmfErrorKind.VALIDATION))
    assert domain.is_permanent(TmfApiError(TmfErrorKind.NOT_FOUND))
    assert domain.is_permanent(TmfApiError(TmfErrorKind.STATE_CONFLICT))
    assert not domain.is_permanent(TmfApiError(TmfErrorKind.DOWNSTREAM_UNAVAILABLE))
    assert not domain.is_permanent(RuntimeError("boom"))


# --------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------


def test_without_none_drops_nulls() -> None:
    assert domain.without_none({"a": 1, "b": None}) == {"a": 1}


def test_iso_formats_datetimes() -> None:
    at = datetime(2026, 12, 8, tzinfo=UTC)
    assert domain.iso(at) == at.isoformat()
    assert domain.iso(None) is None
    assert domain.iso("x") == "x"


# --------------------------------------------------------------------------
# assign-projects-through-user-groups (task 4.1): the owner display fields in
# the fields= allow-lists and the GroupQueueEntry / AssignmentTargetEntry
# resource builders (contract › project-management.yaml 1.6.0)
# --------------------------------------------------------------------------


def test_owner_display_fields_are_in_the_contract_allow_lists() -> None:
    for field in ("ownerGroupId", "ownerGroupName", "ownerDisplayName"):
        assert field in domain.CUSTOMER_PROJECT_FIELDS
    assert "ownerDisplayName" in domain.PROJECT_TASK_FIELDS
    assert "ownerDisplayName" in domain.OVERDUE_TASK_FIELDS
    assert "targetGroupId" in domain.PROJECT_ASSIGNMENT_RULE_FIELDS
    # The rule target pair is nullable now: targetUserId is no longer required
    # (contract › ProjectAssignmentRule required list).
    assert "targetUserId" not in domain.PROJECT_ASSIGNMENT_RULE_REQUIRED
    # An unassigned project has no owner to label — the allow-list is unchanged.
    assert "ownerDisplayName" not in domain.UNASSIGNED_QUEUE_ENTRY_FIELDS
    assert domain.UNASSIGNED_QUEUE_ENTRY_FIELDS == frozenset(
        {
            "id",
            "href",
            "@type",
            "name",
            "description",
            "customerExternalId",
            "state",
            "executionReadiness",
            "createdDate",
            "lastUpdated",
        }
    )


def test_group_queue_entry_allow_list_matches_the_contract() -> None:
    assert domain.GROUP_QUEUE_ENTRY_FIELDS == frozenset(
        {
            "id",
            "href",
            "@type",
            "name",
            "description",
            "customerExternalId",
            "state",
            "executionReadiness",
            "ownerGroupId",
            "ownerGroupName",
            "ownerDisplayName",
            "createdDate",
            "lastUpdated",
        }
    )
    # The contract requires the group id and name beside the identity fields;
    # identity fields (id/href/@type) never repeat in the REQUIRED set.
    assert {"ownerGroupId", "ownerGroupName"} <= domain.GROUP_QUEUE_ENTRY_REQUIRED
    assert not ({"id", "href", "@type"} & domain.GROUP_QUEUE_ENTRY_REQUIRED)


def test_assignment_target_entry_allow_list_matches_the_contract() -> None:
    assert domain.ASSIGNMENT_TARGET_FIELDS == frozenset(
        {"id", "kind", "displayName", "userGroups"}
    )
    assert domain.ASSIGNMENT_TARGET_REQUIRED == frozenset({"id", "kind", "displayName"})


def test_group_queue_entry_resource_carries_the_group_as_owner_label() -> None:
    created = datetime(2026, 12, 15, 8, 0, tzinfo=UTC)
    updated = datetime(2026, 12, 15, 9, 0, tzinfo=UTC)
    row = {
        "id": "proj-1",
        "name": "Acme Phase 4",
        "description": None,
        "customer_external_id": "c-1",
        "state": "active",
        "execution_readiness": None,
        "owner_group_id": "g-1",
        "created_at": created,
        "updated_at": updated,
    }
    resource = domain.group_queue_entry_to_resource(
        row,
        "/tmf-api/projectManagement/v5",
        owner_group_name="Connectivity PMs",
    )
    assert resource == {
        "id": "proj-1",
        "href": "/tmf-api/projectManagement/v5/customerProject/proj-1",
        "@type": "GroupQueueEntry",
        "name": "Acme Phase 4",
        "customerExternalId": "c-1",
        "state": "active",
        "executionReadiness": "pending",
        "ownerGroupId": "g-1",
        "ownerGroupName": "Connectivity PMs",
        "ownerDisplayName": "Connectivity PMs",
        "createdDate": created.isoformat(),
        "lastUpdated": updated.isoformat(),
    }
    assert set(resource) <= domain.GROUP_QUEUE_ENTRY_FIELDS


def test_group_queue_entry_falls_back_to_the_group_id_as_label() -> None:
    """RR-1: a missing directory row never breaks the read — the identifier
    stands in as the label."""
    row = {
        "id": "proj-1",
        "name": "Acme",
        "customer_external_id": "c-1",
        "state": "active",
        "owner_group_id": "g-missing",
        "created_at": datetime(2026, 12, 15, 8, 0, tzinfo=UTC),
    }
    resource = domain.group_queue_entry_to_resource(
        row, "/tmf-api/projectManagement/v5"
    )
    assert resource["ownerGroupId"] == "g-missing"
    assert resource["ownerGroupName"] == "g-missing"
    assert resource["ownerDisplayName"] == "g-missing"
    assert resource["executionReadiness"] == "pending"
    assert "description" not in resource
    assert "lastUpdated" not in resource


def test_assignment_target_entry_resource_shapes() -> None:
    person = domain.assignment_target_entry_to_resource(
        target_id="sub-pm-2",
        kind="person",
        display_name="pm-2@example.internal",
        user_groups=[("g-1", "Connectivity PMs")],
    )
    assert person == {
        "id": "sub-pm-2",
        "kind": "person",
        "displayName": "pm-2@example.internal",
        "userGroups": [{"id": "g-1", "name": "Connectivity PMs"}],
    }
    assert set(person) <= domain.ASSIGNMENT_TARGET_FIELDS

    plain = domain.assignment_target_entry_to_resource(
        target_id="sub-pm-1",
        kind="person",
        display_name="pm-1@example.internal",
    )
    assert plain == {
        "id": "sub-pm-1",
        "kind": "person",
        "displayName": "pm-1@example.internal",
    }
    assert "userGroups" not in plain

    group = domain.assignment_target_entry_to_resource(
        target_id="g-1",
        kind="group",
        display_name="Connectivity PMs",
    )
    assert group == {
        "id": "g-1",
        "kind": "group",
        "displayName": "Connectivity PMs",
    }
    assert "userGroups" not in group

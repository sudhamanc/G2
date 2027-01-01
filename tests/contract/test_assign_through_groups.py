"""Contract suite: assign-projects-through-user-groups (task 9.1).

Explicit WSGI-harness contract tests over the real ``project_management.router``
handler (``tests/contract/project_management_wsgi.py``, extended by task 8.2)
for the additive surface of project-management 1.6.0:

- ``GET /groupQueue`` — 200 with the TMF630 paging headers and summary
  ``GroupQueueEntry`` entries, the ``groupId`` filter, ``fields=`` selection
  and the 400/401/403/503 shapes (spec: 'Projects assigned to a user group wait
  in that group's queue');
- ``GET /assignmentTarget`` — 200 for a project and for a task, the one-of
  scope rule, ``kind=group`` project-only and admin-only, the ``search`` bounds
  and literal escaping, paging/``fields=``, 400/403/404/503 (spec: 'Assignment
  targets are offered as searchable eligible lists');
- ``POST /customerProject/{id}/assign|transfer`` (and ``claim``) — the additive
  ``targetGroupId`` beside ``targetOwner`` (exactly one; both/neither → 400
  naming the rule), ``Idempotency-Key`` required and replay, a refused command's
  key reusable after the cause is fixed (Review focus 2), the group-target
  refusals (spec: 'Platform admins assign any project…', 'Group admins assign
  their groups' projects to group members', 'Assignment refusals name the
  failing condition', 'Projects are claimed, assigned and transferred through
  authorized modes');
- the TMF ``Error`` bodies (400/401/403/404/409/503) and the closed
  ``CustomerProjectPatch`` refusing ownership fields.

The harness policy fake evaluates the five additive group decisions
store-independently (admin blanket; ``GroupQueue`` claim/assign/read;
``AssignmentTarget`` read; ``GroupTarget`` admin-only), so the group-queue and
group-target allow/deny shapes match the deployed permits. The **real-Cedar**
verification of the deployed policy text is ``tests/security/
test_assign_through_groups.py`` (task 9.3). The Schemathesis conformance runs
live in ``test_project_management_contract.py`` and
``test_identity_access_contract.py``.

Run (from the repository root)::

    uv run --with schemathesis pytest tests/contract/test_assign_through_groups.py -q
"""

from __future__ import annotations

import os
import sys
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests" / "contract"))

# The harness import MUST come first (service path, env, caller injection).
from project_management_wsgi import (  # noqa: I001
    ADMIN_CALLER,
    CUSTOMER_A,
    CUSTOMER_B,
    DISABLED_SUB,
    DUE_TS,
    GROUP_ADMIN_CALLER,
    GROUP_ADMIN_SUB,
    GROUP_G1_ID,
    GROUP_G1_NAME,
    GROUP_G2_ID,
    GROUP_G2_NAME,
    GROUP_MEMBER_CALLER,
    GROUP_MEMBER_SUB,
    IDEMPOTENCY_TABLE,
    PM_CALLER,
    PM_SECOND_SUB,
    PROJ_A_ID,
    PROJ_B_ID,
    SEED_TS,
    TASK_1_ID,
    call,
    caller_injection,
    dsql,
    idempotency_table_env,
    policy_calls,
    published_envelopes,
    reset_harness,
    seed_directory_user,
    seed_group,
    seed_group_project,
    seed_project,
    seed_rows,
    set_caller,
    set_policy,
    table_rows,
)
from galaxy_common.auth import Caller

PM_SECOND_CALLER = Caller(
    kind="user", subject=PM_SECOND_SUB, roles=("customerProjectManager",)
)

BASE = "/tmf-api/projectManagement/v5"
CUSTOMER_PROJECTS = f"{BASE}/customerProject"
GROUP_QUEUE = f"{BASE}/groupQueue"
ASSIGNMENT_TARGET = f"{BASE}/assignmentTarget"
MISSING_UUID = "00000000-0000-4000-8000-000000000001"

_TMF_ERROR_KEYS = {"code", "reason", "message", "status", "@baseType", "@schemaLocation"}


def _clear_idempotency_table() -> None:
    import boto3

    client = boto3.client("dynamodb", region_name="us-east-2")
    table = os.environ.get("IDEMPOTENCY_TABLE_NAME", IDEMPOTENCY_TABLE)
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
def _moto_idempotency_table() -> Iterator[None]:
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
def _isolate() -> Iterator[None]:
    reset_harness()
    _clear_idempotency_table()
    with caller_injection():
        yield


def _idem(key: str) -> dict[str, str]:
    return {"Idempotency-Key": key}


def _seeded_uuid(prefix: str, index: int) -> uuid.UUID:
    return uuid.UUID(f"{prefix}-0000-4000-8000-{index:012d}")


def _assert_error(
    result: Any, status: int, reason: str, *, message: str | None = None
) -> None:
    assert result.status == status, (
        f"expected {status}, got {result.status}: {result.body}"
    )
    assert isinstance(result.body, dict)
    assert set(result.body) <= _TMF_ERROR_KEYS, result.body
    assert result.body.get("code")
    assert result.body["reason"] == reason
    assert result.headers.get("x-correlation-id")
    if message is not None:
        assert result.body["message"] == message


def _assignment_events() -> list[dict[str, Any]]:
    return [
        envelope
        for envelope in published_envelopes()
        if envelope.get("type", "").endswith(".CustomerProjectAssignmentChangeEvent")
    ]


def _history(project_id: uuid.UUID | str) -> list[dict[str, Any]]:
    return [
        row
        for row in table_rows("project_assignment_history")
        if str(row.get("customer_project_id")) == str(project_id)
    ]


def _seed_g1_scenario(
    *, admins: tuple[str, ...] = (GROUP_ADMIN_SUB,), members: tuple[str, ...] = (GROUP_MEMBER_SUB,), covers: tuple[str, ...] = (CUSTOMER_A,)
) -> uuid.UUID:
    """Group "Connectivity PMs" with its admins/members and covered customer."""
    return seed_group(
        GROUP_G1_NAME,
        group_id=GROUP_G1_ID,
        admins=list(admins),
        members=list(members),
        covered_customers=list(covers),
    )


# ---------------------------------------------------------------------------
# GET /groupQueue
# ---------------------------------------------------------------------------


def test_group_queue_200_paging_headers_entry_shape_and_fields() -> None:
    """Spec 'Group queue lists the waiting project to a member': a member of
    the owning group reads the queue — 200, one summary `GroupQueueEntry` per
    waiting project (id, name, customer reference, owning group name, state,
    creation timestamp), TMF630 paging headers, `fields=` selection drops
    unselected optional fields, no sites/tasks detail."""
    group_id = _seed_g1_scenario()
    project_id = seed_group_project(
        group_id,
        project_id=_seeded_uuid("b1c2d3e4", 1),
        customer=CUSTOMER_A,
        name="Acme Phase 4 — SD-WAN",
    )
    set_caller(GROUP_MEMBER_CALLER)
    result = call("GET", f"{GROUP_QUEUE}?groupId={group_id}")
    assert result.status == 200, result.body
    assert result.headers["x-total-count"] == "1"
    assert result.headers["x-result-count"] == "1"
    [entry] = result.body
    assert entry["id"] == str(project_id)
    assert entry["@type"] == "GroupQueueEntry"
    assert entry["name"] == "Acme Phase 4 — SD-WAN"
    assert entry["customerExternalId"] == CUSTOMER_A
    assert entry["ownerGroupId"] == str(group_id)
    assert entry["ownerGroupName"] == GROUP_G1_NAME
    assert entry["ownerDisplayName"] == GROUP_G1_NAME
    assert entry["state"] == "active"
    assert entry["createdDate"]
    assert "sites" not in entry and "tasks" not in entry

    # The unnamed collection read for the same member returns the same page.
    collection = call("GET", GROUP_QUEUE)
    assert collection.status == 200, collection.body
    assert [item["id"] for item in collection.body] == [str(project_id)]

    # Paging: limit=1 keeps the total count header.
    second = seed_group_project(
        group_id, project_id=_seeded_uuid("b1c2d3e4", 2), customer=CUSTOMER_A, name="Second"
    )
    page = call("GET", f"{GROUP_QUEUE}?limit=1")
    assert page.status == 200, page.body
    assert page.headers["x-total-count"] == "2"
    assert page.headers["x-result-count"] == "1"
    assert len(page.body) == 1

    # fields= selection keeps the required attributes and drops the others.
    selected = call("GET", f"{GROUP_QUEUE}?fields=name")
    assert selected.status == 200, selected.body
    assert {item["id"] for item in selected.body} == {str(project_id), str(second)}
    for item in selected.body:
        assert "ownerDisplayName" not in item
        assert "description" not in item
        assert item["name"]
        assert item["ownerGroupId"] and item["ownerGroupName"]

    unknown = call("GET", f"{GROUP_QUEUE}?fields=bogus")
    _assert_error(unknown, 400, "InvalidInput")


def test_group_queue_group_id_filter_and_outsider_403_no_oracle() -> None:
    """Spec 'Group admin reads the queue of the group they administer' and 'A
    caller outside the group cannot read its queue': a group admin reads their
    own group's queue by name and by collection; a caller outside every group
    gets 403 with a TMF Error and no entries; a named unknown group for an
    outsider is the same 403 (no existence oracle)."""
    group_id = _seed_g1_scenario()
    own = seed_group_project(
        group_id, project_id=_seeded_uuid("b1c2d3e4", 11), customer=CUSTOMER_A
    )
    other = seed_group_project(
        GROUP_G2_ID, project_id=_seeded_uuid("b1c2d3e4", 12), customer=CUSTOMER_B
    )

    set_caller(GROUP_ADMIN_CALLER)
    named = call("GET", f"{GROUP_QUEUE}?groupId={group_id}")
    assert named.status == 200, named.body
    assert [entry["id"] for entry in named.body] == [str(own)]
    assert named.body[0]["ownerGroupName"] == GROUP_G1_NAME
    collection = call("GET", GROUP_QUEUE)
    assert collection.status == 200, collection.body
    assert [entry["id"] for entry in collection.body] == [str(own)]

    # The group admin is refused another group's queue.
    other_group = call("GET", f"{GROUP_QUEUE}?groupId={GROUP_G2_ID}")
    _assert_error(other_group, 403, "Forbidden")
    assert str(other) not in str(other_group.body)

    # A caller in no group is refused the collection (and every named group),
    # with no entries disclosed and no existence oracle: naming a known group
    # the caller has no authority over and naming an unknown group produce the
    # same 403 body.
    set_caller(PM_CALLER)
    refused = call("GET", GROUP_QUEUE)
    _assert_error(refused, 403, "Forbidden")
    assert str(own) not in str(refused.body) and str(other) not in str(refused.body)
    named_other = call("GET", f"{GROUP_QUEUE}?groupId={GROUP_G2_ID}")
    _assert_error(named_other, 403, "Forbidden")
    unknown = call("GET", f"{GROUP_QUEUE}?groupId={MISSING_UUID}")
    _assert_error(unknown, 403, "Forbidden")
    assert unknown.body == named_other.body

    # A platform admin naming an unknown group gets an empty page (not a 403).
    set_caller(ADMIN_CALLER)
    admin_unknown = call("GET", f"{GROUP_QUEUE}?groupId={MISSING_UUID}")
    assert admin_unknown.status == 200, admin_unknown.body
    assert admin_unknown.body == []
    assert admin_unknown.headers["x-total-count"] == "0"


def test_group_queue_401_400_and_policy_fail_closed_shapes() -> None:
    """Contract shapes: an unauthenticated request is 401 MissingToken with no
    queue data; a non-UUID groupId is 400 InvalidInput naming the field; a
    policy deny is 403 Forbidden and a policy outage 503
    PolicyServiceUnavailable (fail closed), both TMF-shaped with a correlation
    id and no entries."""
    group_id = _seed_g1_scenario()
    seed_group_project(
        group_id, project_id=_seeded_uuid("b1c2d3e4", 21), customer=CUSTOMER_A
    )

    unauth = call("GET", GROUP_QUEUE, headers={"Authorization": None})
    _assert_error(unauth, 401, "MissingToken")
    assert not isinstance(unauth.body, list)

    malformed = call("GET", f"{GROUP_QUEUE}?groupId=not-a-uuid")
    _assert_error(malformed, 400, "InvalidInput", message="groupId must be a UUID")
    assert policy_calls() == []

    set_policy(decision="EXPLICIT_DENY")
    denied = call("GET", GROUP_QUEUE)
    _assert_error(denied, 403, "Forbidden")
    assert not isinstance(denied.body, list)

    set_policy(raises=RuntimeError("VP timeout"))
    unavailable = call("GET", GROUP_QUEUE)
    _assert_error(unavailable, 503, "PolicyServiceUnavailable")
    assert not isinstance(unavailable.body, list)


# ---------------------------------------------------------------------------
# GET /assignmentTarget
# ---------------------------------------------------------------------------


def test_assignment_target_200_person_list_for_project_and_task() -> None:
    """Spec 'Eligible person list for a project offers only eligible people
    with names and groups' and 'Task transfer list offers active users with
    names and groups': 200 with paging headers; only eligible people appear
    (active project managers covering the customer; for a task active users
    minus the current owner); each entry carries id/kind/displayName and the
    person's groups; no roles or customer assignments are disclosed."""
    people = call("GET", f"{ASSIGNMENT_TARGET}?customerProjectId={PROJ_A_ID}")
    assert people.status == 200, people.body
    assert people.headers["x-total-count"] == people.headers["x-result-count"]
    entries = {entry["id"]: entry for entry in people.body}
    assert PM_CALLER.subject in entries and PM_SECOND_SUB in entries
    assert DISABLED_SUB not in entries
    assert entries[PM_CALLER.subject]["kind"] == "person"
    assert entries[PM_CALLER.subject]["displayName"] == "pm@example.com"
    assert "roles" not in entries[PM_CALLER.subject]
    assert "customers" not in entries[PM_CALLER.subject]

    # A task's transfer list excludes the current owner and the deactivated user.
    task_id = _seeded_uuid("b1c2d3e4", 31)
    seed_rows(
        "project_task",
        [
            {
                "id": task_id,
                "customer_project_id": PROJ_A_ID,
                "site_id": None,
                "title": "Transferable task",
                "description": None,
                "owner": PM_CALLER.subject,
                "status": "open",
                "due_date": DUE_TS,
                "transitions": [],
                "created_by": ADMIN_CALLER.subject,
                "created_at": SEED_TS,
                "updated_at": SEED_TS,
            }
        ],
    )
    task_targets = call("GET", f"{ASSIGNMENT_TARGET}?projectTaskId={task_id}")
    assert task_targets.status == 200, task_targets.body
    task_ids = {entry["id"] for entry in task_targets.body}
    assert PM_SECOND_SUB in task_ids
    assert PM_CALLER.subject not in task_ids
    assert DISABLED_SUB not in task_ids

    # Paging and fields= selection.
    paged = call("GET", f"{ASSIGNMENT_TARGET}?customerProjectId={PROJ_A_ID}&limit=1")
    assert paged.status == 200
    assert paged.headers["x-result-count"] == "1"
    assert int(paged.headers["x-total-count"]) >= 2
    selected = call(
        "GET", f"{ASSIGNMENT_TARGET}?customerProjectId={PROJ_A_ID}&fields=displayName"
    )
    assert selected.status == 200, selected.body
    assert all("userGroups" not in entry for entry in selected.body)
    unknown_fields = call(
        "GET", f"{ASSIGNMENT_TARGET}?customerProjectId={PROJ_A_ID}&fields=bogus"
    )
    _assert_error(unknown_fields, 400, "InvalidInput")


def test_assignment_target_group_list_admin_only_and_group_admin_member_list() -> None:
    """Spec 'Platform admin's group list offers every user group by name' and
    'Group admin's eligible list offers only eligible members of the group':
    the admin reads both groups by name; the owning group's admin lists only
    the eligible members of that group (with their display names and group
    names) and naming kind=group is 403 (GroupTarget is admin-only)."""
    group_id = _seed_g1_scenario()
    group_project = seed_group_project(
        group_id, project_id=_seeded_uuid("b1c2d3e4", 41), customer=CUSTOMER_A
    )

    groups = call(f"GET", f"{ASSIGNMENT_TARGET}?customerProjectId={PROJ_A_ID}&kind=group")
    assert groups.status == 200, groups.body
    by_id = {entry["id"]: entry for entry in groups.body}
    assert by_id[str(group_id)]["kind"] == "group"
    assert by_id[str(group_id)]["displayName"] == GROUP_G1_NAME
    assert by_id[str(GROUP_G2_ID)]["displayName"] == GROUP_G2_NAME
    assert all("userGroups" not in entry for entry in groups.body)

    set_caller(GROUP_ADMIN_CALLER)
    admin_targets = call(
        "GET", f"{ASSIGNMENT_TARGET}?customerProjectId={group_project}"
    )
    assert admin_targets.status == 200, admin_targets.body
    entries = {entry["id"]: entry for entry in admin_targets.body}
    assert GROUP_MEMBER_SUB in entries
    assert PM_CALLER.subject not in entries
    assert entries[GROUP_MEMBER_SUB]["displayName"] == "group-member@example.com"
    assert entries[GROUP_MEMBER_SUB]["userGroups"] == [
        {"id": str(group_id), "name": GROUP_G1_NAME}
    ]

    admin_group_list = call(
        "GET", f"{ASSIGNMENT_TARGET}?customerProjectId={group_project}&kind=group"
    )
    _assert_error(admin_group_list, 403, "Forbidden")


def test_assignment_target_one_of_scope_kind_and_search_validation() -> None:
    """Spec 'Assignment targets are offered as searchable eligible lists':
    both/neither scope ids → 400 with the exact one-of message; kind=group with
    a task → 400; a blank or over-long search → 400 naming search; `%`, `_`
    and backslash match literally; the search matches the display label and
    group names (not the identifier when a label exists)."""
    _seed_g1_scenario()

    both = call(
        "GET",
        f"{ASSIGNMENT_TARGET}?customerProjectId={PROJ_A_ID}&projectTaskId={TASK_1_ID}",
    )
    _assert_error(
        both,
        400,
        "InvalidInput",
        message="Exactly one of customerProjectId or projectTaskId is required",
    )
    neither = call("GET", ASSIGNMENT_TARGET)
    _assert_error(
        neither,
        400,
        "InvalidInput",
        message="Exactly one of customerProjectId or projectTaskId is required",
    )
    assert policy_calls() == []

    kind_task = call(
        "GET", f"{ASSIGNMENT_TARGET}?projectTaskId={TASK_1_ID}&kind=group"
    )
    _assert_error(
        kind_task,
        400,
        "InvalidInput",
        message="kind=group is only offered for a customer project",
    )

    for term in ("", "%20%20", "x" * 101):
        bad = call(
            "GET", f"{ASSIGNMENT_TARGET}?customerProjectId={PROJ_A_ID}&search={term}"
        )
        _assert_error(
            bad,
            400,
            "InvalidInput",
            message="search must be between 1 and 100 characters",
        )

    # A literal '%'/'_' search never acts as a LIKE wildcard: no match.
    for term in ("%25", "_", "pm%25"):
        literal = call(
            "GET", f"{ASSIGNMENT_TARGET}?customerProjectId={PROJ_A_ID}&search={term}"
        )
        assert literal.status == 200, literal.body
        assert literal.body == []

    # The search matches the display label and the group name.
    by_email = call(
        "GET", f"{ASSIGNMENT_TARGET}?customerProjectId={PROJ_A_ID}&search=pm-second@"
    )
    assert by_email.status == 200, by_email.body
    assert [entry["id"] for entry in by_email.body] == [PM_SECOND_SUB]
    by_group = call(
        "GET",
        f"{ASSIGNMENT_TARGET}?customerProjectId={PROJ_A_ID}&search={GROUP_G1_NAME.replace(' ', '%20')}",
    )
    assert by_group.status == 200, by_group.body
    assert [entry["id"] for entry in by_group.body] == [GROUP_MEMBER_SUB]
    # A labeled user is never matched by its identifier.
    by_identifier = call(
        "GET", f"{ASSIGNMENT_TARGET}?customerProjectId={PROJ_A_ID}&search=group-member-contract-sub"
    )
    assert by_identifier.status == 200, by_identifier.body
    assert by_identifier.body == []


def test_assignment_target_404_unknown_scope_403_non_assigner_and_503_directory() -> (
    None
):
    """Spec 'A caller who may not assign or transfer is refused the list' and
    'An unreadable directory refuses the list': an unknown project or task is
    404 NotFound with no target data; a caller who may not assign or transfer
    (a PM who does not own or administer the group-owned project) is 403 with
    no target data; a directory failure is 503 ServiceUnavailable."""
    group_id = _seed_g1_scenario()
    group_project = seed_group_project(
        group_id, project_id=_seeded_uuid("b1c2d3e4", 51), customer=CUSTOMER_A
    )

    unknown_project = call(
        "GET", f"{ASSIGNMENT_TARGET}?customerProjectId={MISSING_UUID}"
    )
    _assert_error(unknown_project, 404, "NotFound")
    assert "customer project" in unknown_project.body["message"]
    unknown_task = call("GET", f"{ASSIGNMENT_TARGET}?projectTaskId={MISSING_UUID}")
    _assert_error(unknown_task, 404, "NotFound")
    assert "project task" in unknown_task.body["message"]
    assert policy_calls() == []

    set_caller(PM_CALLER)
    refused = call("GET", f"{ASSIGNMENT_TARGET}?customerProjectId={group_project}")
    _assert_error(refused, 403, "Forbidden")
    assert GROUP_MEMBER_SUB not in str(refused.body)

    set_caller(ADMIN_CALLER)
    dsql()._fail_on = "SELECT count(*) FROM identity_user u WHERE"
    unavailable = call("GET", f"{ASSIGNMENT_TARGET}?customerProjectId={PROJ_A_ID}")
    _assert_error(unavailable, 503, "ServiceUnavailable")
    assert "directory" in unavailable.body["message"].lower()
    assert not isinstance(unavailable.body, list)


# ---------------------------------------------------------------------------
# POST /customerProject/{id}/assign|transfer|claim
# ---------------------------------------------------------------------------


def test_admin_assigns_unassigned_project_to_group_with_event_and_history() -> None:
    """Spec 'Admin assigns a project to a user group' and 'A group assignment
    moves the project to the group's queue': assign with targetGroupId → 200
    reporting the group owner with no person owner; one
    CustomerProjectAssignmentChangeEvent naming the group and the actor; the
    project leaves the shared unassigned queue and appears in the group's
    queue."""
    _seed_g1_scenario()
    result = call(
        "POST",
        f"{CUSTOMER_PROJECTS}/{PROJ_A_ID}/assign",
        headers=_idem("key-contract-assign-group"),
        json_body={"targetGroupId": str(GROUP_G1_ID)},
    )
    assert result.status == 200, result.body
    assert result.body["ownerGroupId"] == str(GROUP_G1_ID)
    assert result.body["ownerGroupName"] == GROUP_G1_NAME
    assert result.body["ownerDisplayName"] == GROUP_G1_NAME
    assert result.body["ownerUserId"] is None

    history = _history(PROJ_A_ID)
    assert len(history) == 1
    assert history[0]["mode"] == "assign"
    assert history[0]["owner_group_id"] == str(GROUP_G1_ID)
    assert history[0]["owner_user_id"] is None
    assert history[0]["previous_owner_group_id"] is None
    assert history[0]["actor_user_id"] == ADMIN_CALLER.subject

    events = _assignment_events()
    assert len(events) == 1
    assignment = events[0]["data"]["event"]["assignment"]
    assert assignment["ownerGroupId"] == str(GROUP_G1_ID)
    assert assignment["ownerUserId"] is None
    assert assignment["previousOwnerGroupId"] is None
    assert assignment["mode"] == "assign"

    unassigned = call("GET", f"{BASE}/unassignedQueue")
    assert unassigned.status == 200
    assert str(PROJ_A_ID) not in {entry["id"] for entry in unassigned.body}
    queue = call("GET", f"{GROUP_QUEUE}?groupId={GROUP_G1_ID}")
    assert queue.status == 200, queue.body
    assert [entry["id"] for entry in queue.body] == [str(PROJ_A_ID)]
    assert queue.body[0]["ownerGroupName"] == GROUP_G1_NAME


def test_assign_between_groups_transfer_to_person_and_closed_project_409() -> None:
    """Spec 'Assigning a project to another group moves it between queues',
    'Admin reassigns a project between two groups' and 'Admin assigns a
    group-owned project to an eligible person': group→group keeps one owner;
    group→person clears the group and names the previous group in the event;
    a closed project is 409 ProjectClosed after the decision with the owner
    unchanged."""
    _seed_g1_scenario()
    assigned = call(
        "POST",
        f"{CUSTOMER_PROJECTS}/{PROJ_A_ID}/assign",
        headers=_idem("key-contract-g1"),
        json_body={"targetGroupId": str(GROUP_G1_ID)},
    )
    assert assigned.status == 200, assigned.body

    moved = call(
        "POST",
        f"{CUSTOMER_PROJECTS}/{PROJ_A_ID}/transfer",
        headers=_idem("key-contract-g2"),
        json_body={"targetGroupId": str(GROUP_G2_ID)},
    )
    assert moved.status == 200, moved.body
    assert moved.body["ownerGroupId"] == str(GROUP_G2_ID)
    assert moved.body["ownerGroupName"] == GROUP_G2_NAME
    assert moved.body["ownerUserId"] is None
    last_event = _assignment_events()[-1]["data"]["event"]["assignment"]
    assert last_event["ownerGroupId"] == str(GROUP_G2_ID)
    assert last_event["previousOwnerGroupId"] == str(GROUP_G1_ID)
    assert last_event["mode"] == "transfer"

    to_person = call(
        "POST",
        f"{CUSTOMER_PROJECTS}/{PROJ_A_ID}/transfer",
        headers=_idem("key-contract-person"),
        json_body={"targetOwner": PM_SECOND_SUB},
    )
    assert to_person.status == 200, to_person.body
    assert to_person.body["ownerUserId"] == PM_SECOND_SUB
    assert to_person.body.get("ownerGroupId") is None
    assert to_person.body["ownerDisplayName"] == "pm-second@example.com"
    person_event = _assignment_events()[-1]["data"]["event"]["assignment"]
    assert person_event["ownerUserId"] == PM_SECOND_SUB
    assert person_event["previousOwnerGroupId"] == str(GROUP_G2_ID)

    # Closed project: 409 ProjectClosed, owner unchanged, no new history.
    closed_id = seed_project(
        _seeded_uuid("b1c2d3e4", 61), customer=CUSTOMER_A, name="Closed", state="closed"
    )
    history_before = len(_history(closed_id))
    events_before = len(_assignment_events())
    refused = call(
        "POST",
        f"{CUSTOMER_PROJECTS}/{closed_id}/assign",
        headers=_idem("key-contract-closed"),
        json_body={"targetGroupId": str(GROUP_G1_ID)},
    )
    _assert_error(
        refused,
        409,
        "ProjectClosed",
        message=f"Project '{closed_id}' is closed and cannot be modified",
    )
    assert len(_history(closed_id)) == history_before
    assert len(_assignment_events()) == events_before
    assert call("GET", f"{CUSTOMER_PROJECTS}/{closed_id}").body.get("ownerGroupId") is None


def test_assign_and_transfer_target_validation_400_exact_messages() -> None:
    """Spec 'Assignment to an invalid target is rejected' / 'Admin cannot
    assign to a user who is not an active project manager': both/neither target
    → 400 naming the rule; a non-UUID targetGroupId → 400 naming the field; an
    unknown group → 400 InvalidTarget naming the group; an inactive,
    non-PM and non-covering person target → 400 InvalidTarget naming the
    failing condition; nothing changes and no event is published."""
    _seed_g1_scenario()

    both = call(
        "POST",
        f"{CUSTOMER_PROJECTS}/{PROJ_A_ID}/assign",
        headers=_idem("key-contract-both"),
        json_body={"targetOwner": PM_SECOND_SUB, "targetGroupId": str(GROUP_G1_ID)},
    )
    _assert_error(
        both,
        400,
        "InvalidInput",
        message="Exactly one of targetOwner or targetGroupId is required",
    )
    neither = call(
        "POST",
        f"{CUSTOMER_PROJECTS}/{PROJ_A_ID}/assign",
        headers=_idem("key-contract-neither"),
        json_body={},
    )
    _assert_error(
        neither,
        400,
        "InvalidInput",
        message="Exactly one of targetOwner or targetGroupId is required",
    )
    bad_group = call(
        "POST",
        f"{CUSTOMER_PROJECTS}/{PROJ_A_ID}/assign",
        headers=_idem("key-contract-badgroup"),
        json_body={"targetGroupId": "not-a-uuid"},
    )
    _assert_error(bad_group, 400, "InvalidInput", message="targetGroupId must be a UUID")

    unknown_group = call(
        "POST",
        f"{CUSTOMER_PROJECTS}/{PROJ_A_ID}/assign",
        headers=_idem("key-contract-unknown-group"),
        json_body={"targetGroupId": MISSING_UUID},
    )
    _assert_error(
        unknown_group,
        400,
        "InvalidTarget",
        message=f"User group '{MISSING_UUID}' does not exist",
    )

    inactive = call(
        "POST",
        f"{CUSTOMER_PROJECTS}/{PROJ_A_ID}/assign",
        headers=_idem("key-contract-inactive"),
        json_body={"targetOwner": DISABLED_SUB},
    )
    _assert_error(inactive, 400, "InvalidTarget", message=f"User '{DISABLED_SUB}' is not active")

    non_pm = call(
        "POST",
        f"{CUSTOMER_PROJECTS}/{PROJ_A_ID}/assign",
        headers=_idem("key-contract-nonpm"),
        json_body={"targetOwner": "plain-contract-sub"},
    )
    _assert_error(
        non_pm,
        400,
        "InvalidTarget",
        message="User 'plain-contract-sub' does not hold the project-manager role",
    )

    # A target covering only another customer: 400 naming the customer not
    # covered (pm-second covers both seeded customers, so seed a c-2-only PM).
    seed_directory_user(
        "pm-c2-only",
        email="pm-c2-only@example.com",
        roles=("customerProjectManager",),
        covers=(CUSTOMER_B,),
    )
    uncovered = call(
        "POST",
        f"{CUSTOMER_PROJECTS}/{PROJ_A_ID}/assign",
        headers=_idem("key-contract-uncovered"),
        json_body={"targetOwner": "pm-c2-only"},
    )
    _assert_error(
        uncovered,
        400,
        "InvalidTarget",
        message=f"User 'pm-c2-only' does not cover customer '{CUSTOMER_A}'",
    )
    assert _history(PROJ_A_ID) == []
    assert _assignment_events() == []
    assert call("GET", f"{CUSTOMER_PROJECTS}/{PROJ_A_ID}").body.get("ownerUserId") is None


def test_claim_group_owned_project_member_200_non_member_403_without_group_name() -> (
    None
):
    """Spec 'A project manager claims a project waiting in their group's
    queue' and 'Projects are claimed, assigned and transferred through
    authorized modes' (ISS-1 / ADV-1 / ADV-7): a member claims → 200 with the
    group owner cleared and the member as owner; a non-member who covers the
    customer is refused 403 with the generic failing-condition message that
    does not contain the group's name or id — owner unchanged, no history, no
    outbox row, no event."""
    group_id = _seed_g1_scenario()
    project_id = seed_group_project(
        group_id, project_id=_seeded_uuid("b1c2d3e4", 71), customer=CUSTOMER_A
    )

    # Non-member covering PM: pm-contract-sub covers c-1 directly but is not a
    # member of g-1.
    set_caller(PM_CALLER)
    refused = call(
        "POST",
        f"{CUSTOMER_PROJECTS}/{project_id}/claim",
        headers=_idem("key-contract-nonmember-claim"),
    )
    _assert_error(refused, 403, "Forbidden")
    assert refused.body["message"] == (
        f"Caller is not a member of the user group that owns project '{project_id}'"
    )
    assert GROUP_G1_NAME not in str(refused.body)
    assert str(group_id) not in str(refused.body)
    assert call("GET", f"{CUSTOMER_PROJECTS}/{project_id}").body["ownerGroupId"] == str(group_id)
    assert _history(project_id) == []
    assert table_rows("project_outbox") == []
    assert _assignment_events() == []

    # A member (no direct customer assignment; covered via the group) claims.
    set_caller(GROUP_MEMBER_CALLER)
    claimed = call(
        "POST",
        f"{CUSTOMER_PROJECTS}/{project_id}/claim",
        headers=_idem("key-contract-member-claim"),
    )
    assert claimed.status == 200, claimed.body
    assert claimed.body["ownerUserId"] == GROUP_MEMBER_SUB
    assert claimed.body.get("ownerGroupId") is None
    assert claimed.body["ownerDisplayName"] == "group-member@example.com"
    assert len(_history(project_id)) == 1
    assert _history(project_id)[0]["mode"] == "claim"
    assert _history(project_id)[0]["previous_owner_group_id"] == str(group_id)
    assert len(_assignment_events()) == 1
    assert _assignment_events()[0]["data"]["event"]["assignment"]["ownerUserId"] == GROUP_MEMBER_SUB


def test_group_admin_assigns_member_and_refusals_name_the_failing_condition() -> None:
    """Spec 'Group admin assigns a queued project to a member', 'Group admin
    cannot assign to a user who is not a member of the group' and 'Group admin
    cannot assign a project waiting in another group's queue': a group admin
    assigns an eligible member → 200 with the group owner cleared and the
    member as owner; a non-member target is 403 naming the target and the
    group; a project in another group's queue is 403 naming the condition;
    ownership unchanged and no event on every refusal."""
    group_id = _seed_g1_scenario()
    other_group = seed_group(
        GROUP_G2_NAME,
        group_id=GROUP_G2_ID,
        admins=["group-admin-two-contract-sub"],
        members=["group-member-two-contract-sub"],
        covered_customers=[CUSTOMER_B],
    )
    project_id = seed_group_project(
        group_id, project_id=_seeded_uuid("b1c2d3e4", 81), customer=CUSTOMER_A
    )
    other_project = seed_group_project(
        other_group, project_id=_seeded_uuid("b1c2d3e4", 82), customer=CUSTOMER_B
    )

    # 403: target not a member of the group (pm-second covers c-1 directly).
    set_caller(GROUP_ADMIN_CALLER)
    non_member = call(
        "POST",
        f"{CUSTOMER_PROJECTS}/{project_id}/assign",
        headers=_idem("key-contract-gadmin-nonmember"),
        json_body={"targetOwner": PM_SECOND_SUB},
    )
    _assert_error(non_member, 403, "Forbidden")
    assert non_member.body["message"] == (
        f"User '{PM_SECOND_SUB}' is not a member of user group '{GROUP_G1_NAME}'"
    )
    assert call("GET", f"{CUSTOMER_PROJECTS}/{project_id}").body["ownerGroupId"] == str(group_id)

    # 403: project waiting in a group the caller does not administer.
    outside = call(
        "POST",
        f"{CUSTOMER_PROJECTS}/{other_project}/assign",
        headers=_idem("key-contract-gadmin-outside"),
        json_body={"targetOwner": GROUP_MEMBER_SUB},
    )
    _assert_error(outside, 403, "Forbidden")
    assert outside.body["message"] == (
        f"Project '{other_project}' is not in the queue of a user group "
        f"'{GROUP_ADMIN_SUB}' administers"
    )
    assert call("GET", f"{CUSTOMER_PROJECTS}/{other_project}").body["ownerGroupId"] == str(other_group)
    assert _history(project_id) == [] and _history(other_project) == []
    assert _assignment_events() == []

    # 200: the group admin assigns the queued project to an eligible member.
    assigned = call(
        "POST",
        f"{CUSTOMER_PROJECTS}/{project_id}/assign",
        headers=_idem("key-contract-gadmin-member"),
        json_body={"targetOwner": GROUP_MEMBER_SUB},
    )
    assert assigned.status == 200, assigned.body
    assert assigned.body["ownerUserId"] == GROUP_MEMBER_SUB
    assert assigned.body.get("ownerGroupId") is None
    assert assigned.body["ownerDisplayName"] == "group-member@example.com"
    history = _history(project_id)
    assert len(history) == 1
    assert history[0]["mode"] == "assign"
    assert history[0]["actor_user_id"] == GROUP_ADMIN_SUB
    assert history[0]["previous_owner_group_id"] == str(group_id)
    events = _assignment_events()
    assert len(events) == 1
    assert events[0]["data"]["event"]["assignment"]["ownerUserId"] == GROUP_MEMBER_SUB
    assert events[0]["data"]["event"]["assignment"]["previousOwnerGroupId"] == str(group_id)


def test_non_admin_group_target_403_and_group_admin_person_owned_403() -> None:
    """Spec 'Platform admins assign any project…' (a non-admin naming a group
    is refused) and 'Group admin cannot assign a project owned by a person':
    the non-admin naming targetGroupId is 403 Forbidden with the generic
    message and no change; a group admin assigning a person-owned project is
    403 naming the condition and the owner stays unchanged."""
    _seed_g1_scenario()
    set_caller(PM_SECOND_CALLER)
    denied_group_target = call(
        "POST",
        f"{CUSTOMER_PROJECTS}/{PROJ_A_ID}/assign",
        headers=_idem("key-contract-pm-group-target"),
        json_body={"targetGroupId": str(GROUP_G1_ID)},
    )
    _assert_error(denied_group_target, 403, "Forbidden")
    assert denied_group_target.body["message"] == "Access denied by policy"
    assert GROUP_G1_NAME not in str(denied_group_target.body)
    assert call("GET", f"{CUSTOMER_PROJECTS}/{PROJ_A_ID}").body.get("ownerGroupId") is None
    assert _assignment_events() == []

    # Group admin, person-owned project: the real-Cedar decision denies the
    # ProjectRecord permit; the contract harness scripts the deny so the
    # handler's group-scoped message is exercised.
    owner_project = seed_project(
        _seeded_uuid("b1c2d3e4", 91),
        customer=CUSTOMER_A,
        name="Person owned",
        owner_user_id=PM_CALLER.subject,
    )
    set_caller(GROUP_ADMIN_CALLER)
    set_policy(decision="EXPLICIT_DENY")
    denied_person = call(
        "POST",
        f"{CUSTOMER_PROJECTS}/{owner_project}/assign",
        headers=_idem("key-contract-gadmin-personowned"),
        json_body={"targetOwner": GROUP_MEMBER_SUB},
    )
    _assert_error(denied_person, 403, "Forbidden")
    assert denied_person.body["message"] == (
        f"Project '{owner_project}' is owned by a person, not by a user group "
        f"'{GROUP_ADMIN_SUB}' administers"
    )
    # Restore the healthy allow to read the row back: the owner is unchanged.
    set_policy(decision="ALLOW")
    owner_after = call("GET", f"{CUSTOMER_PROJECTS}/{owner_project}")
    assert owner_after.status == 200, owner_after.body
    assert owner_after.body["ownerUserId"] == PM_CALLER.subject
    assert _assignment_events() == []


def test_command_idempotency_key_required_replay_and_refused_key_reusable() -> None:
    """AGENTS.md §8.2 and Review focus 2: a command without an Idempotency-Key
    is 400 MissingIdempotencyKey and changes nothing; a replay with the same
    key returns the stored status and body with exactly one history row and
    one event; a refused command (403, target not a member) does not consume
    its key — after the target is added to the group the retry with the same
    key succeeds with one history row and one event."""
    group_id = _seed_g1_scenario(members=())
    project_id = seed_group_project(
        group_id, project_id=_seeded_uuid("b1c2d3e4", 101), customer=CUSTOMER_A
    )

    missing = call(
        "POST",
        f"{CUSTOMER_PROJECTS}/{project_id}/assign",
        json_body={"targetGroupId": str(group_id)},
    )
    _assert_error(missing, 400, "MissingIdempotencyKey")
    assert call("GET", f"{CUSTOMER_PROJECTS}/{project_id}").body["ownerGroupId"] == str(group_id)

    # Admin group assignment with a key: replay returns the stored result.
    first = call(
        "POST",
        f"{CUSTOMER_PROJECTS}/{project_id}/transfer",
        headers=_idem("key-contract-replay"),
        json_body={"targetGroupId": str(GROUP_G2_ID)},
    )
    assert first.status == 200, first.body
    history_after_first = len(_history(project_id))
    events_after_first = len(_assignment_events())
    replay = call(
        "POST",
        f"{CUSTOMER_PROJECTS}/{project_id}/transfer",
        headers=_idem("key-contract-replay"),
        json_body={"targetGroupId": str(GROUP_G2_ID)},
    )
    assert replay.status == 200
    assert replay.body == first.body
    assert len(_history(project_id)) == history_after_first
    assert len(_assignment_events()) == events_after_first

    # Group admin refused (target not a member, 403) — the key is reusable.
    reset_harness()
    group_id = _seed_g1_scenario(members=())
    project_id = seed_group_project(
        group_id, project_id=_seeded_uuid("b1c2d3e4", 102), customer=CUSTOMER_A
    )
    set_caller(GROUP_ADMIN_CALLER)
    refused = call(
        "POST",
        f"{CUSTOMER_PROJECTS}/{project_id}/assign",
        headers=_idem("key-contract-reusable"),
        json_body={"targetOwner": GROUP_MEMBER_SUB},
    )
    _assert_error(refused, 403, "Forbidden")
    assert _history(project_id) == []
    assert _assignment_events() == []

    # Fix the cause: add the member to the group (and it covers c-1 via the
    # group), then re-submit with the SAME key.
    seed_group(
        GROUP_G1_NAME,
        group_id=group_id,
        members=[GROUP_MEMBER_SUB],
        covered_customers=[CUSTOMER_A],
    )
    retried = call(
        "POST",
        f"{CUSTOMER_PROJECTS}/{project_id}/assign",
        headers=_idem("key-contract-reusable"),
        json_body={"targetOwner": GROUP_MEMBER_SUB},
    )
    assert retried.status == 200, retried.body
    assert retried.body["ownerUserId"] == GROUP_MEMBER_SUB
    assert len(_history(project_id)) == 1
    assert _history(project_id)[0]["mode"] == "assign"
    assert len(_assignment_events()) == 1


def test_claim_of_person_owned_project_is_409_already_claimed_and_unauthenticated_401() -> (
    None
):
    """Spec 'Concurrent claims resolve to one winner' (staggered loser) and
    the platform-wide 401 rule: a covering PM claiming a person-owned project
    is 409 AlreadyClaimed with the owner unchanged; each command without a
    token is 401 MissingToken with no data."""
    owned_id = seed_project(
        _seeded_uuid("b1c2d3e4", 111),
        customer=CUSTOMER_A,
        name="Owned by pm-second",
        owner_user_id=PM_SECOND_SUB,
    )
    set_caller(PM_CALLER)
    refused = call(
        "POST",
        f"{CUSTOMER_PROJECTS}/{owned_id}/claim",
        headers=_idem("key-contract-already-claimed"),
    )
    _assert_error(refused, 409, "AlreadyClaimed")
    assert refused.body["message"] == f"Project '{owned_id}' is already owned"
    assert call("GET", f"{CUSTOMER_PROJECTS}/{owned_id}").body["ownerUserId"] == PM_SECOND_SUB
    assert _history(owned_id) == []
    assert _assignment_events() == []

    for method, path, body in (
        ("POST", f"{CUSTOMER_PROJECTS}/{PROJ_A_ID}/claim", None),
        ("POST", f"{CUSTOMER_PROJECTS}/{PROJ_A_ID}/assign", {"targetOwner": PM_SECOND_SUB}),
        ("POST", f"{CUSTOMER_PROJECTS}/{PROJ_A_ID}/transfer", {"targetOwner": PM_SECOND_SUB}),
    ):
        unauth = call(method, path, headers={"Authorization": None}, json_body=body)
        _assert_error(unauth, 401, "MissingToken")
        assert not isinstance(unauth.body, list)

"""Rules tests (tasks 3.3 + 4.3): every rejected payload shape (400 with a
non-empty TMF ``code``/``reason``, nothing stored), the patchable set, the
idempotent-create scenario, the 409 natural-key conflict, the TM-4 audit
entry (field names only, never values) and the fail-closed authorization."""

from __future__ import annotations

import json
import logging
import uuid
from typing import Any

import pytest
from fakedb import FakeDSQL
from galaxy_common.testing import make_api_event
from testkit import ADMIN, OPS

from notifications import rules
from notifications.config import BASE_PATH

CREATE_PATH = f"{BASE_PATH}/notificationRule"

_VALID_CREATE = {
    "name": "jeopardy-project-pm",
    "category": "jeopardy",
    "triggerKind": "event",
    "eventTypes": ["PlanJeopardyRaisedEvent"],
    "channels": ["in-app"],
    "recipientSpecifiers": [{"kind": "projectPm"}],
    "severity": "warning",
    "inAppTitleTemplate": "Jeopardy on order {{order.id}}",
    "inAppBodyTemplate": "A plan item of order {{order.id}} is in jeopardy.",
    "emailSubjectTemplate": "Jeopardy on order {{order.id}}",
    "emailBodyTemplate": "Order {{order.id}}: a plan item is in jeopardy.",
    "enabled": True,
}


def _create_event(body: Any, *, key: str = "key-1") -> dict[str, Any]:
    return make_api_event(
        method="POST",
        path=CREATE_PATH,
        headers={"Idempotency-Key": key, "Content-Type": "application/json"},
        body=body,
    )


def _response_body(response: dict[str, Any]) -> dict[str, Any]:
    return json.loads(response["body"])


# --------------------------------------------------------------------------
# The happy path + idempotency
# --------------------------------------------------------------------------


def test_rule_creation_is_idempotent_under_idempotency_key(
    fake_db: FakeDSQL, as_caller: Any, vp: Any, idempotency: str
) -> None:
    """The spec scenario: the same creation re-submitted with the same key
    returns the original rule ``id`` and no second rule exists."""
    as_caller(ADMIN)
    first = rules.create_notification_rule_handler(_create_event(_VALID_CREATE), None)
    assert first["statusCode"] == 201
    first_body = _response_body(first)
    assert first_body["name"] == "jeopardy-project-pm"
    assert first["headers"]["location"] == first_body["href"]

    second = rules.create_notification_rule_handler(_create_event(_VALID_CREATE), None)
    assert second["statusCode"] == 201  # the replayed original result
    assert _response_body(second)["id"] == first_body["id"]
    assert len(fake_db.tables["notification_rule"]) == 1  # no second rule


def test_rule_creation_stores_the_rule(
    fake_db: FakeDSQL, as_caller: Any, vp: Any, idempotency: str
) -> None:
    as_caller(ADMIN)
    response = rules.create_notification_rule_handler(
        _create_event(_VALID_CREATE), None
    )
    assert response["statusCode"] == 201
    stored = fake_db.tables["notification_rule"][0]
    assert stored["name"] == "jeopardy-project-pm"
    assert stored["event_types"] == ["PlanJeopardyRaisedEvent"]
    assert stored["channels"] == ["in-app"]


def test_missing_idempotency_key_is_a_400(
    fake_db: FakeDSQL, as_caller: Any, vp: Any, idempotency: str
) -> None:
    as_caller(ADMIN)
    event = make_api_event(method="POST", path=CREATE_PATH, body=_VALID_CREATE)
    response = rules.create_notification_rule_handler(event, None)
    assert response["statusCode"] == 400
    body = _response_body(response)
    assert body["reason"] == "MissingIdempotencyKey"
    assert fake_db.tables.get("notification_rule", []) == []


# --------------------------------------------------------------------------
# The rejected payload shapes (400, nothing stored)
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("mutate", "expected_reason"),
    [
        # Unknown channel value (the contract's example).
        (lambda body: body.update(channels=["in-app", "sms"]), "400"),
        # An event rule without eventTypes.
        (lambda body: body.pop("eventTypes"), "MissingAttribute"),
        # A sweep rule carrying eventTypes.
        (
            lambda body: body.update(
                triggerKind="sweep", category="task-due", sweepWindowDays=3
            ),
            "400",
        ),
        # Empty recipientSpecifiers.
        (lambda body: body.update(recipientSpecifiers=[]), "400"),
        # Malformed template token (unbalanced {{).
        (
            lambda body: body.update(inAppBodyTemplate="broken {{order.id"),
            "400",
        ),
        # A task-due sweep rule without sweepWindowDays.
        (
            lambda body: (
                body.update(
                    triggerKind="sweep", category="task-due", name="task-due-x"
                ),
                body.pop("eventTypes"),
            ),
            "MissingAttribute",
        ),
        # Unknown attribute (closed payload — V-6).
        (lambda body: body.update(unknownAttribute=1), "UnknownAttribute"),
        # A specifier value on a valueless kind.
        (
            lambda body: body.update(
                recipientSpecifiers=[{"kind": "taskOwner", "value": "pm-1"}]
            ),
            "400",
        ),
        # A role specifier without its value.
        (
            lambda body: body.update(recipientSpecifiers=[{"kind": "role"}]),
            "400",
        ),
    ],
)
def test_invalid_rule_is_rejected_with_a_tmf_error(
    fake_db: FakeDSQL,
    as_caller: Any,
    vp: Any,
    idempotency: str,
    mutate: Any,
    expected_reason: str,
) -> None:
    """The spec scenario: a TMF-shaped 400 with non-empty ``code`` and
    ``reason``; no rule is stored."""
    as_caller(ADMIN)
    body = dict(_VALID_CREATE)
    mutate(body)
    response = rules.create_notification_rule_handler(_create_event(body), None)
    assert response["statusCode"] == 400
    error = _response_body(response)
    assert error["code"]  # non-empty
    assert error["reason"]  # non-empty
    if expected_reason != "400":
        assert error["reason"] == expected_reason
    assert fake_db.tables.get("notification_rule", []) == []  # nothing stored


def test_duplicate_name_is_a_409_already_exists(
    fake_db: FakeDSQL, as_caller: Any, vp: Any, idempotency: str
) -> None:
    as_caller(ADMIN)
    rules.create_notification_rule_handler(_create_event(_VALID_CREATE, key="k1"), None)
    second = rules.create_notification_rule_handler(
        _create_event(dict(_VALID_CREATE), key="k2"), None
    )
    assert second["statusCode"] == 409
    error = _response_body(second)
    assert error["reason"] == "AlreadyExists"
    assert "jeopardy-project-pm" in (error.get("message") or "")
    assert len(fake_db.tables["notification_rule"]) == 1


# --------------------------------------------------------------------------
# The patch side
# --------------------------------------------------------------------------


def _patch_event(rule_id: str, body: Any, *, key: str = "key-p") -> dict[str, Any]:
    return make_api_event(
        method="PATCH",
        path=f"{CREATE_PATH}/{rule_id}",
        headers={
            "Idempotency-Key": key,
            "Content-Type": "application/merge-patch+json",
        },
        body=body,
    )


def test_patch_adds_the_email_channel_no_deploy(
    fake_db: FakeDSQL, as_caller: Any, vp: Any, idempotency: str
) -> None:
    """The spec scenario: an authorized caller updates the rule to add the
    email channel — the next matching event produces both channels (the
    consumer leg is proven in test_consumer; here the stored rule changes)."""
    as_caller(ADMIN)
    created = _response_body(
        rules.create_notification_rule_handler(_create_event(_VALID_CREATE), None)
    )
    response = rules.patch_notification_rule_handler(
        _patch_event(created["id"], {"channels": ["in-app", "email"]}), None
    )
    assert response["statusCode"] == 200
    body = _response_body(response)
    assert body["channels"] == ["in-app", "email"]
    assert fake_db.tables["notification_rule"][0]["channels"] == ["in-app", "email"]


def test_patch_enable_disable(
    fake_db: FakeDSQL, as_caller: Any, vp: Any, idempotency: str
) -> None:
    """Enable/disable is a PATCH of ``enabled`` (no action endpoint)."""
    as_caller(ADMIN)
    created = _response_body(
        rules.create_notification_rule_handler(_create_event(_VALID_CREATE), None)
    )
    response = rules.patch_notification_rule_handler(
        _patch_event(created["id"], {"enabled": False}), None
    )
    assert response["statusCode"] == 200
    assert _response_body(response)["enabled"] is False


@pytest.mark.parametrize("non_patchable", ["name", "category", "triggerKind"])
def test_non_patchable_keys_are_rejected_naming_the_key(
    fake_db: FakeDSQL, as_caller: Any, vp: Any, idempotency: str, non_patchable: str
) -> None:
    """T-2: replace-don't-morph — a patch carrying a non-patchable key is a
    400 naming the key; the stored rule is unchanged."""
    as_caller(ADMIN)
    created = _response_body(
        rules.create_notification_rule_handler(_create_event(_VALID_CREATE), None)
    )
    response = rules.patch_notification_rule_handler(
        _patch_event(created["id"], {non_patchable: "whatever"}), None
    )
    assert response["statusCode"] == 400
    error = _response_body(response)
    assert non_patchable in (error.get("message") or "")
    # The stored rule is unchanged.
    assert fake_db.tables["notification_rule"][0]["name"] == "jeopardy-project-pm"


def test_patch_unknown_rule_is_a_404(
    fake_db: FakeDSQL, as_caller: Any, vp: Any, idempotency: str
) -> None:
    as_caller(ADMIN)
    response = rules.patch_notification_rule_handler(
        _patch_event(str(uuid.uuid4()), {"enabled": False}), None
    )
    assert response["statusCode"] == 404


def test_patch_producing_an_invalid_rule_is_a_400_and_stores_nothing(
    fake_db: FakeDSQL, as_caller: Any, vp: Any, idempotency: str
) -> None:
    """A patch that empties an event rule's eventTypes is a 400; the stored
    rule is unchanged."""
    as_caller(ADMIN)
    created = _response_body(
        rules.create_notification_rule_handler(_create_event(_VALID_CREATE), None)
    )
    response = rules.patch_notification_rule_handler(
        _patch_event(created["id"], {"eventTypes": []}), None
    )
    assert response["statusCode"] == 400
    assert fake_db.tables["notification_rule"][0]["event_types"] == [
        "PlanJeopardyRaisedEvent"
    ]


# --------------------------------------------------------------------------
# TM-4 rule-write audit
# --------------------------------------------------------------------------


def test_rule_write_audit_emits_field_names_only_never_values(
    fake_db: FakeDSQL,
    as_caller: Any,
    vp: Any,
    idempotency: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """TM-4: the audit entry carries the operator, rule id, action, changed
    field NAMES, correlation id and key presence — never template or filter
    values."""
    as_caller(ADMIN)
    with caplog.at_level(logging.INFO):
        created = _response_body(
            rules.create_notification_rule_handler(_create_event(_VALID_CREATE), None)
        )
        rules.patch_notification_rule_handler(
            _patch_event(created["id"], {"channels": ["in-app", "email"]}), None
        )
    audit_entries = [
        record
        for record in caplog.records
        if getattr(record, "event", None) == "rule_write"
    ]
    assert audit_entries, "no rule_write audit entry emitted"
    serialized = json.dumps(
        [
            {
                key: value
                for key, value in record.__dict__.items()
                if not key.startswith("_")
            }
            for record in audit_entries
        ],
        default=str,
    )
    # Field names present…
    assert "changed_fields" in serialized
    assert "operator_user_id" in serialized
    # …but no template/filter VALUES leak (the roster/content stays out).
    assert "Jeopardy on order" not in serialized
    assert "pm-1@example" not in serialized


# --------------------------------------------------------------------------
# Authorization (fail closed)
# --------------------------------------------------------------------------


def test_non_admin_rule_write_is_a_403_with_no_rule_stored(
    fake_db: FakeDSQL, as_caller: Any, idempotency: str
) -> None:
    """The spec scenario: a caller without the manageNotificationRules
    policy gets a TMF-shaped 403 and no rule is stored."""
    from testkit import FakePolicyClient

    as_caller(OPS)
    client = FakePolicyClient(decision="DENY")
    from notifications import deps

    deps.set_vp_client(client)
    response = rules.create_notification_rule_handler(
        _create_event(_VALID_CREATE), None
    )
    assert response["statusCode"] == 403
    error = _response_body(response)
    assert error["reason"] == "Forbidden"
    assert fake_db.tables.get("notification_rule", []) == []


def test_policy_outage_is_a_503_fail_closed_never_open(
    fake_db: FakeDSQL, as_caller: Any, idempotency: str
) -> None:
    """VP unavailable → 503 ``PolicyServiceUnavailable`` (never 403, never
    open)."""
    from testkit import FakePolicyClient

    as_caller(ADMIN)
    from notifications import deps

    deps.set_vp_client(FakePolicyClient(raises=RuntimeError("vp down")))
    response = rules.create_notification_rule_handler(
        _create_event(_VALID_CREATE), None
    )
    assert response["statusCode"] == 503
    error = _response_body(response)
    assert error["reason"] == "PolicyServiceUnavailable"
    assert fake_db.tables.get("notification_rule", []) == []


# --------------------------------------------------------------------------
# The validation layer (unit level)
# --------------------------------------------------------------------------


def test_validate_rule_rejects_event_rule_without_event_types() -> None:
    from galaxy_common.tmf import TmfApiError

    with pytest.raises(TmfApiError):
        rules.validate_rule(
            {
                "trigger_kind": "event",
                "event_types": [],
                "channels": ["in-app"],
                "recipient_specifiers": [{"kind": "projectPm"}],
                "category": "jeopardy",
            }
        )


def test_validate_rule_rejects_sweep_rule_with_event_types() -> None:
    from galaxy_common.tmf import TmfApiError

    with pytest.raises(TmfApiError):
        rules.validate_rule(
            {
                "trigger_kind": "sweep",
                "event_types": ["X"],
                "channels": ["in-app"],
                "recipient_specifiers": [{"kind": "taskOwner"}],
                "category": "overdue",
            }
        )


def test_validate_rule_accepts_a_well_formed_rule() -> None:
    rules.validate_rule(
        {
            "trigger_kind": "event",
            "event_types": ["PlanJeopardyRaisedEvent"],
            "channels": ["in-app"],
            "recipient_specifiers": [{"kind": "projectPm"}],
            "category": "jeopardy",
            "in_app_title_template": "t",
            "in_app_body_template": "b",
            "email_subject_template": "s",
            "email_body_template": "e",
        }
    )

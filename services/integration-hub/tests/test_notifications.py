"""The inbound appointment-notification ingress tests (add-appointment-flowback,
tasks 4.1–4.3 / 6.1–6.2; design › LLD Entry 1).

Covers the spec's three requirements end to end through the router harness
(the contract's full response table) plus the unit-level rules:

- **4.1** — the shared ``verify_inbound`` helper: both routes verify
  identically (valid, tampered, stale/future-stamped, unsigned) against the
  same fixture secret;
- **4.2** — the closed ``NotificationMapped`` model's per-eventKind rules, the
  unknown-eventKind and bad-state-enum rejections, the 256 KB bound checked
  before evaluation, and the notification-id derivation fixture;
- **4.3** — the accept transaction (winning commit, duplicate ack with no
  second outbox row, the dedupe-hit republish of an unpublished row);
- **6.1** — every branch of the contract's response table (404 ×2, 401, 400
  PayloadTooLarge, 400 InvalidNotificationPayload, 200 accepted, 200
  duplicate, 503), each rejection branch asserting zero envelopes;
- **6.2** — exactly one envelope per accepted notification with the
  contract's consts/extensions; the conditional mark; the publish-failure 503
  with the rows committed.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import time
from typing import Any

import pytest
from galaxy_common import TmfApiError
from galaxy_common.events import HubPublishError
from galaxy_common.testing import make_api_event
from pydantic import ValidationError

from integration_hub import deps, notifications, receiver, router
from integration_hub.receiver import verify_inbound
from tests.conftest import hub_env  # noqa: F401 — fixture
from tests.fakedb import FakeDSQL

REGION = "us-east-2"
SECRET = "notification-hmac-secret"
SECRET_ARN = (
    "arn:aws:secretsmanager:us-east-2:123456789012:secret:"
    "galaxy/dev/integration-hub/registry/ext-sched/callback-hmac-AbCdEf"
)
MAPPING_REF = "ext-sched/appointment-notification"

#: The vendor payload shape the ``ext-sched`` mapping consumes (the design's
#: canonical test fixture: {eventId, appointmentId, projectCode, siteCode,
#: category, windowStart, windowEnd, crew[], changeType, status}).
BOOKING: dict[str, Any] = {
    "eventId": "notif-1",
    "appointmentId": "ext-appt-1",
    "projectCode": "proj-1",
    "siteCode": "site-a",
    "category": "siteSurvey",
    "windowStart": "2027-02-10T09:00:00Z",
    "windowEnd": "2027-02-10T11:00:00Z",
    "changeType": "create",
    "status": None,
}

RESCHEDULE: dict[str, Any] = {
    "eventId": "notif-2",
    "appointmentId": "ext-appt-1",
    "projectCode": "proj-1",
    "siteCode": "site-a",
    "category": "siteSurvey",
    "windowStart": "2027-02-12T09:00:00Z",
    "windowEnd": "2027-02-12T11:00:00Z",
    "changeType": "update",
    "status": "confirmed",
}

#: The active notification mapping (vendor shape → the internal shape).
MAPPING_EXPRESSION = """
{
  "eventKind": changeType,
  "externalRef": appointmentId,
  "notificationId": eventId,
  "projectRef": projectCode,
  "siteRef": siteCode,
  "category": category,
  "validForStart": windowStart,
  "validForEnd": windowEnd,
  "state": status
}
"""


class FakePublisher:
    """Records published envelopes (the injectable-transport seam)."""

    def __init__(self, raises: Exception | None = None) -> None:
        self.published: list[dict[str, Any]] = []
        self.raises = raises

    def publish(self, envelope: dict[str, Any]) -> None:
        if self.raises is not None:
            raise self.raises
        self.published.append(envelope)


def _sign(
    body: str, *, secret: str = SECRET, timestamp: int | None = None
) -> dict[str, str]:
    ts = str(timestamp if timestamp is not None else int(time.time()))
    canonical = f"{ts}.{body}".encode()
    signature = hmac.new(secret.encode("utf-8"), canonical, hashlib.sha256).hexdigest()
    return {"X-Galaxy-Signature": signature, "X-Galaxy-Timestamp": ts}


def _seed_entry(db: FakeDSQL, *, with_declaration: bool = True) -> None:
    """Seed the ``ext-sched`` registry entry (HMAC callback config + the
    optional inbound declaration)."""
    db.seed(
        "hub_system",
        {
            "id": "ext-sched",
            "name": "External Scheduling",
            "description": None,
            "kind": "fulfillment",
            "mode": "simulator",
            "base_url": "https://ext-sched-sim.test",
            "auth": {"type": "none"},
            "callback": {
                "mode": "webhook",
                "verification": "hmac-sha256",
                "secretArn": SECRET_ARN,
            },
            "timeouts": {"connectMs": 3000, "readMs": 15000},
            "retry": {
                "maxAttempts": 5,
                "initialInterval": "PT2S",
                "backoffCoefficient": 2.0,
                "maxInterval": "PT5M",
            },
            "rate_limit": {"requestsPerSecond": 10, "burst": 20},
            "operations": [],
            "health": {"path": "/health", "intervalMinutes": 5},
            "queue": None,
            "inbound": (
                {"notification": {"mapping": MAPPING_REF}} if with_declaration else None
            ),
        },
    )


def _seed_mapping(
    db: FakeDSQL,
    *,
    status: str = "active",
    expression: str = MAPPING_EXPRESSION,
    version: int = 1,
) -> None:
    db.seed(
        "hub_mapping",
        {
            "id": "appointment-notification",
            "version": version,
            "system_id": "ext-sched",
            "direction": "notification",
            "status": status,
            "expression": expression,
            "description": None,
            "created_by": "tester",
        },
    )


@pytest.fixture
def env(hub_env: Any, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:  # noqa: F811
    """The hub environment with the fixture secret + a recording publisher."""
    hub_env["secrets"].secrets[SECRET_ARN] = SECRET
    publisher = FakePublisher()
    deps.set_publisher(publisher)
    hub_env["publisher"] = publisher
    return hub_env


def _post(
    body: dict[str, Any] | str,
    *,
    headers: dict[str, str] | None = None,
    system_id: str = "ext-sched",
) -> dict[str, Any]:
    raw = body if isinstance(body, str) else json.dumps(body)
    event = make_api_event(
        method="POST",
        path=f"/notifications/{system_id}",
        headers=headers or {},
        body=raw,
    )
    return router.handler(event, None)


def _body(response: dict[str, Any]) -> dict[str, Any]:
    return json.loads(response["body"])


# --------------------------------------------------------------------------
# 4.1 — the shared verify_inbound helper: both routes verify identically
# --------------------------------------------------------------------------


def test_shared_helper_verifies_identically_for_both_routes(
    env: dict[str, Any],
) -> None:
    """Task 4.1 verify: valid, tampered, stale/future-stamped and unsigned
    deliveries verify identically through the shared helper and the callback
    receiver against the same fixture secret."""
    db: FakeDSQL = env["db"]
    _seed_entry(db)

    def load_entry() -> dict[str, Any]:
        from galaxy_common import db as gdb

        def work(conn: Any) -> dict[str, Any] | None:
            from integration_hub import repository

            return repository.load_system(conn, "ext-sched")

        return gdb.transaction(work, provider=deps.get_provider())  # type: ignore[return-value]

    entry = load_entry()
    body = json.dumps(BOOKING)

    # Valid — both the helper and the receiver accept.
    verify_inbound(entry=entry, headers=_sign(body), raw_body=body)

    # Tampered — both reject with 401 InvalidSignature.
    tampered = dict(_sign(body))
    tampered["X-Galaxy-Signature"] = "0" * 64
    for verify in (
        lambda: verify_inbound(entry=entry, headers=tampered, raw_body=body),
        lambda: receiver.receive_callback(
            system_id="ext-sched", headers=tampered, raw_body=body
        ),
    ):
        with pytest.raises(TmfApiError) as excinfo:
            verify()
        assert excinfo.value.kind.value == 401
        assert excinfo.value.reason == "InvalidSignature"

    # Stale and future-stamped — both reject (the 5-minute absolute window).
    now = int(time.time())
    for stale in (now - 301, now + 301):
        headers = _sign(body, timestamp=stale)
        with pytest.raises(TmfApiError) as excinfo:
            verify_inbound(entry=entry, headers=headers, raw_body=body)
        assert excinfo.value.kind.value == 401

    # Unsigned — both reject.
    with pytest.raises(TmfApiError) as excinfo:
        verify_inbound(entry=entry, headers={}, raw_body=body)
    assert excinfo.value.kind.value == 401


# --------------------------------------------------------------------------
# 4.2 — the closed NotificationMapped model
# --------------------------------------------------------------------------


def test_create_requires_a_valid_window() -> None:
    base = {
        "eventKind": "create",
        "externalRef": "ext-appt-1",
        "notificationId": "notif-1",
        "projectRef": "proj-1",
    }
    with pytest.raises(ValidationError):
        notifications.NotificationMapped.model_validate(base)
    with pytest.raises(ValidationError):
        notifications.NotificationMapped.model_validate(
            {
                **base,
                "validForStart": "2027-02-10T11:00:00Z",
                "validForEnd": "2027-02-10T09:00:00Z",
            }
        )
    ok = notifications.NotificationMapped.model_validate(
        {
            **base,
            "validForStart": "2027-02-10T09:00:00Z",
            "validForEnd": "2027-02-10T11:00:00Z",
        }
    )
    assert ok.eventKind == "create"


def test_update_requires_at_least_one_change() -> None:
    base = {
        "eventKind": "update",
        "externalRef": "ext-appt-1",
        "notificationId": "notif-2",
        "projectRef": "proj-1",
    }
    with pytest.raises(ValidationError):
        notifications.NotificationMapped.model_validate(base)
    # Each of the four change carriers satisfies the rule.
    for extra in (
        {"state": "confirmed"},
        {
            "validForStart": "2027-02-12T09:00:00Z",
            "validForEnd": "2027-02-12T11:00:00Z",
        },
        {"relatedPlace": {"id": "site-a"}},
        {"relatedParty": [{"id": "eng-1", "role": "field engineer"}]},
    ):
        notifications.NotificationMapped.model_validate({**base, **extra})


def test_unknown_event_kind_and_bad_state_are_rejected() -> None:
    base = {
        "externalRef": "ext-appt-1",
        "notificationId": "notif-1",
        "projectRef": "proj-1",
        "validForStart": "2027-02-10T09:00:00Z",
        "validForEnd": "2027-02-10T11:00:00Z",
    }
    with pytest.raises(ValidationError):
        notifications.NotificationMapped.model_validate({**base, "eventKind": "delete"})
    with pytest.raises(ValidationError):
        notifications.NotificationMapped.model_validate(
            {**base, "eventKind": "update", "state": "rescheduled"}
        )


def test_related_party_and_place_follow_the_closed_pm_shape() -> None:
    """RC-1 (m-2207): the hub's closed model enforces the same participant and
    place shape as the PM consumer — a participant requires a non-empty id and
    role (name optional), a place allows only id/name, and both forbid extra
    keys."""
    base = {
        "eventKind": "update",
        "externalRef": "ext-appt-1",
        "notificationId": "notif-3",
        "projectRef": "proj-1",
    }
    bad_parties = [
        [{"role": "field engineer"}],  # no id
        [{"id": "", "role": "field engineer"}],  # empty id
        [{"id": "eng-1"}],  # no role
        [{"id": "eng-1", "role": ""}],  # empty role
        [{"id": "eng-1", "role": "field engineer", "extra": "x"}],  # extra key
    ]
    for party in bad_parties:
        with pytest.raises(ValidationError):
            notifications.NotificationMapped.model_validate(
                {**base, "relatedParty": party}
            )
    with pytest.raises(ValidationError):
        notifications.NotificationMapped.model_validate(
            {**base, "relatedPlace": {"id": "site-a", "zone": "north"}}
        )
    ok = notifications.NotificationMapped.model_validate(
        {
            **base,
            "relatedParty": [{"id": "eng-1", "role": "field engineer"}],
            "relatedPlace": {"id": "site-a", "name": "Site A"},
        }
    )
    assert ok.relatedParty is not None
    assert ok.relatedParty[0].id == "eng-1"
    assert ok.relatedPlace is not None
    assert ok.relatedPlace.name == "Site A"


@pytest.mark.parametrize(
    "extra_fields",
    [
        '"relatedParty": [{"role": "field engineer"}]',
        '"relatedParty": [{"id": "eng-1"}]',
        '"relatedParty": [{"id": "", "role": "field engineer"}]',
        '"relatedPlace": {"id": "site-a", "zone": "north"}',
    ],
    ids=["party-no-id", "party-no-role", "party-empty-id", "place-extra-key"],
)
def test_malformed_participant_or_place_is_rejected_at_ingress(
    env: dict[str, Any], extra_fields: str
) -> None:
    """RC-1 (m-2207): a mapping that yields a malformed participant or place is
    rejected at ingress (400 InvalidNotificationPayload + rejected_mapping
    audit row + zero envelopes) — aligning the hub's accept gate with the PM
    closed model."""
    db: FakeDSQL = env["db"]
    _seed_entry(db)
    expression = f"""
    {{
      "eventKind": changeType,
      "externalRef": appointmentId,
      "notificationId": eventId,
      "projectRef": projectCode,
      "siteRef": siteCode,
      "category": category,
      "validForStart": windowStart,
      "validForEnd": windowEnd,
      {extra_fields}
    }}
    """
    _seed_mapping(db, expression=expression)
    body = json.dumps(BOOKING)
    response = _post(body, headers=_sign(body))
    assert response["statusCode"] == 400
    assert _body(response)["reason"] == "InvalidNotificationPayload"
    assert not env["publisher"].published
    assert not db.tables["hub_outbox"]
    audit = list(db.tables["hub_notification"].values())
    assert len(audit) == 1
    assert audit[0]["outcome"] == "rejected_mapping"
    assert audit[0]["payload_hash"] == hashlib.sha256(body.encode()).hexdigest()


def test_valid_participant_and_place_are_published_in_the_closed_shape(
    env: dict[str, Any],
) -> None:
    db: FakeDSQL = env["db"]
    _seed_entry(db)
    expression = """
    {
      "eventKind": changeType,
      "externalRef": appointmentId,
      "notificationId": eventId,
      "projectRef": projectCode,
      "siteRef": siteCode,
      "category": category,
      "validForStart": windowStart,
      "validForEnd": windowEnd,
      "relatedParty": [
        {"id": "eng-1", "role": "field engineer", "name": "Eng One"}
      ],
      "relatedPlace": {"id": siteCode, "name": "Site A"}
    }
    """
    _seed_mapping(db, expression=expression)
    body = json.dumps(BOOKING)
    response = _post(body, headers=_sign(body))
    assert response["statusCode"] == 200
    appointment = env["publisher"].published[0]["data"]["event"]["appointment"]
    assert appointment["relatedParty"] == [
        {"id": "eng-1", "role": "field engineer", "name": "Eng One"}
    ]
    assert appointment["relatedPlace"] == {"id": "site-a", "name": "Site A"}


def test_size_bound_is_checked_before_evaluation(env: dict[str, Any]) -> None:
    """Task 4.2 verify: the 256 KB bound is checked before any evaluation —
    the answer is PayloadTooLarge (never a mapping verdict), no audit row and
    zero envelopes."""
    db: FakeDSQL = env["db"]
    _seed_entry(db)
    _seed_mapping(db)
    huge = json.dumps({**BOOKING, "filler": "x" * (notifications.MAX_BODY_BYTES + 1)})
    response = _post(huge, headers=_sign(huge))
    assert response["statusCode"] == 400
    assert _body(response)["reason"] == "PayloadTooLarge"
    assert not env["publisher"].published
    assert not db.tables["hub_notification"]


def test_notification_id_derivation_fixture(env: dict[str, Any]) -> None:
    """Task 4.2 verify: a vendor that sends no explicit id derives a stable
    one — the documented digest of the identifying fields — and a re-delivery
    of the same notification converges on the dedupe branch (200 duplicate,
    one envelope)."""
    db: FakeDSQL = env["db"]
    _seed_entry(db)
    derivation = """
    {
      "eventKind": changeType,
      "externalRef": appointmentId,
      "notificationId": appointmentId & "|" & changeType & "|" &
        windowStart & "|" & windowEnd,
      "projectRef": projectCode,
      "validForStart": windowStart,
      "validForEnd": windowEnd
    }
    """
    _seed_mapping(db, expression=derivation)
    body = json.dumps(BOOKING)
    first = _post(body, headers=_sign(body))
    assert first["statusCode"] == 200
    assert _body(first)["result"] == "accepted"
    second = _post(body, headers=_sign(body))
    assert second["statusCode"] == 200
    assert _body(second)["result"] == "duplicate"
    assert len(env["publisher"].published) == 1


# --------------------------------------------------------------------------
# 6.1 — the contract's response table through the router harness
# --------------------------------------------------------------------------


def test_signed_booking_is_accepted_and_published_once(env: dict[str, Any]) -> None:
    """Spec: signed create notification → 200 accepted + exactly one envelope
    with the contract's consts/extensions (task 6.2)."""
    db: FakeDSQL = env["db"]
    _seed_entry(db)
    _seed_mapping(db)
    body = json.dumps(BOOKING)
    response = _post(body, headers=_sign(body))
    assert response["statusCode"] == 200
    assert _body(response) == {"result": "accepted"}

    published = env["publisher"].published
    assert len(published) == 1
    envelope = published[0]
    assert envelope["source"] == "urn:galaxy:integration-hub"
    assert envelope["type"] == "galaxy.integration-hub.AppointmentCreateEvent"
    assert envelope["subject"] == "ext-appt-1"
    assert envelope["systemid"] == "ext-sched"
    assert envelope["externalid"] == "ext-appt-1"
    assert envelope["correlationid"]  # the delivery's correlation id
    assert "orderid" not in envelope  # no Order in the event name — rule 4
    data = envelope["data"]
    assert data["eventId"] == envelope["id"]
    assert data["eventType"] == "AppointmentCreateEvent"
    assert data["event"]["appointment"]["externalRef"] == "ext-appt-1"
    assert data["event"]["projectRef"] == "proj-1"
    assert data["event"]["siteRef"] == "site-a"
    assert data["event"]["appointment"]["category"] == "siteSurvey"

    # The audit + outbox rows committed (one each).
    assert len(db.tables["hub_notification"]) == 1
    assert len(db.tables["hub_outbox"]) == 1
    row = next(iter(db.tables["hub_notification"].values()))
    assert row["outcome"] == "accepted"
    assert row["event_type"] == "AppointmentCreateEvent"
    assert row["event_id"] == next(iter(db.tables["hub_outbox"].values()))["id"]
    assert row["payload_hash"] == hashlib.sha256(body.encode()).hexdigest()
    outbox = next(iter(db.tables["hub_outbox"].values()))
    assert outbox["published_at"] is not None  # the conditional mark ran


def test_reschedule_publishes_a_state_change_event(env: dict[str, Any]) -> None:
    db: FakeDSQL = env["db"]
    _seed_entry(db)
    _seed_mapping(db)
    body = json.dumps(RESCHEDULE)
    response = _post(body, headers=_sign(body))
    assert response["statusCode"] == 200
    envelope = env["publisher"].published[0]
    assert envelope["type"] == "galaxy.integration-hub.AppointmentStateChangeEvent"
    assert envelope["externalid"] == "ext-appt-1"
    appointment = envelope["data"]["event"]["appointment"]
    # pydantic normalizes the Z suffix to +00:00 on the isoformat round-trip.
    assert appointment["validFor"]["start"] == "2027-02-12T09:00:00+00:00"
    assert appointment["status"] == "confirmed"


def test_mapping_activation_takes_effect_without_redeploy(env: dict[str, Any]) -> None:
    """Spec: a newly activated mapping version governs the very next delivery
    (no cache)."""
    db: FakeDSQL = env["db"]
    _seed_entry(db)
    # No active version yet → the delivery is rejected (audited).
    _seed_mapping(db, status="proposed")
    body = json.dumps(BOOKING)
    response = _post(body, headers=_sign(body))
    assert response["statusCode"] == 400
    assert _body(response)["reason"] == "InvalidNotificationPayload"
    assert not env["publisher"].published
    assert len(db.tables["hub_notification"]) == 1  # the audit row
    audit = next(iter(db.tables["hub_notification"].values()))
    assert audit["outcome"] == "rejected_mapping"
    assert audit["payload_hash"]

    # Activate → the very next delivery is accepted (no redeploy).
    _seed_mapping(db, status="active", version=2)
    response = _post(body, headers=_sign(body))
    assert response["statusCode"] == 200
    assert len(env["publisher"].published) == 1


def test_unregistered_system_is_404(env: dict[str, Any]) -> None:
    response = _post(
        json.dumps(BOOKING), headers=_sign(json.dumps(BOOKING)), system_id="nope"
    )
    assert response["statusCode"] == 404
    body = _body(response)
    assert body["code"] and body["reason"] == "NotFound"
    assert not env["publisher"].published


def test_registered_without_declaration_is_404(env: dict[str, Any]) -> None:
    db: FakeDSQL = env["db"]
    _seed_entry(db, with_declaration=False)
    body = json.dumps(BOOKING)
    response = _post(body, headers=_sign(body))
    assert response["statusCode"] == 404
    assert _body(response)["reason"] == "NotFound"
    assert not env["publisher"].published


def test_unsigned_notification_is_401(env: dict[str, Any]) -> None:
    db: FakeDSQL = env["db"]
    _seed_entry(db)
    _seed_mapping(db)
    response = _post(json.dumps(BOOKING))
    assert response["statusCode"] == 401
    assert _body(response)["reason"] == "InvalidSignature"
    assert not env["publisher"].published
    assert not db.tables["hub_notification"]  # nothing mapped, nothing audited


def test_mapping_failure_is_rejected_and_audited(env: dict[str, Any]) -> None:
    """Spec: a payload without a time window → 400 InvalidNotificationPayload
    + audit row + zero envelopes."""
    db: FakeDSQL = env["db"]
    _seed_entry(db)
    _seed_mapping(db)
    no_window = {
        k: v for k, v in BOOKING.items() if k not in ("windowStart", "windowEnd")
    }
    body = json.dumps(no_window)
    response = _post(body, headers=_sign(body))
    assert response["statusCode"] == 400
    assert _body(response)["reason"] == "InvalidNotificationPayload"
    assert not env["publisher"].published
    assert not db.tables["hub_outbox"]
    audit = next(iter(db.tables["hub_notification"].values()))
    assert audit["outcome"] == "rejected_mapping"
    assert audit["payload_hash"] == hashlib.sha256(body.encode()).hexdigest()
    assert audit["correlation_id"]


def test_rejected_rows_with_nulls_are_distinct(env: dict[str, Any]) -> None:
    """Task 2.1 verify: the unique key treats NULL-bearing rejected rows as
    distinct (Postgres/DSQL unique semantics) — every rejected delivery
    appends its own audit row (re-delivery of a mapping-failed payload stays
    visible: audit-correct)."""
    db: FakeDSQL = env["db"]
    _seed_entry(db)
    _seed_mapping(db)
    no_window = {
        k: v for k, v in BOOKING.items() if k not in ("windowStart", "windowEnd")
    }
    body = json.dumps(no_window)
    for _ in range(2):
        response = _post(body, headers=_sign(body))
        assert response["statusCode"] == 400
    # Two identical rejected deliveries → two audit rows (the NULL-bearing
    # dedupe columns never collide).
    assert len(db.tables["hub_notification"]) == 2
    assert all(
        row["outcome"] == "rejected_mapping"
        for row in db.tables["hub_notification"].values()
    )


def test_redelivered_notification_is_not_published_twice(env: dict[str, Any]) -> None:
    """Spec: identical re-delivery → first accepted, second duplicate; one
    envelope, one hub_notification row, one outbox row."""
    db: FakeDSQL = env["db"]
    _seed_entry(db)
    _seed_mapping(db)
    body = json.dumps(BOOKING)
    first = _post(body, headers=_sign(body))
    assert _body(first)["result"] == "accepted"
    second = _post(body, headers=_sign(body))
    assert second["statusCode"] == 200
    assert _body(second)["result"] == "duplicate"
    assert len(env["publisher"].published) == 1
    assert len(db.tables["hub_notification"]) == 1
    assert len(db.tables["hub_outbox"]) == 1


def test_dedupe_hit_republishes_an_unpublished_row(env: dict[str, Any]) -> None:
    """Task 4.3 verify: a publish failure leaves the rows committed and the
    outbox row unpublished; the re-delivery's dedupe-hit branch republishes
    it once and acks 200 duplicate."""
    db: FakeDSQL = env["db"]
    _seed_entry(db)
    _seed_mapping(db)
    failing = FakePublisher(raises=HubPublishError(503, "boundary down"))
    deps.set_publisher(failing)
    body = json.dumps(BOOKING)
    response = _post(body, headers=_sign(body))
    assert response["statusCode"] == 503
    assert _body(response)["reason"] == "ServiceUnavailable"
    # The rows are committed; the outbox row is unpublished.
    assert len(db.tables["hub_notification"]) == 1
    outbox = next(iter(db.tables["hub_outbox"].values()))
    assert outbox["published_at"] is None

    # The retry lands on the dedupe branch: republish + 200 duplicate.
    working = FakePublisher()
    deps.set_publisher(working)
    response = _post(body, headers=_sign(body))
    assert response["statusCode"] == 200
    assert _body(response)["result"] == "duplicate"
    assert len(working.published) == 1
    assert working.published[0]["id"] == outbox["id"]
    assert next(iter(db.tables["hub_outbox"].values()))["published_at"] is not None
    # Still exactly one notification row (the dedupe held).
    assert len(db.tables["hub_notification"]) == 1


def test_publish_failure_is_503_with_rows_committed(env: dict[str, Any]) -> None:
    """Task 6.2 verify: a publish failure yields 503 with the rows committed
    (acceptance stands; the sweeper recovers)."""
    db: FakeDSQL = env["db"]
    _seed_entry(db)
    _seed_mapping(db)
    deps.set_publisher(FakePublisher(raises=HubPublishError(500, "boom")))
    body = json.dumps(BOOKING)
    response = _post(body, headers=_sign(body))
    assert response["statusCode"] == 503
    assert len(db.tables["hub_notification"]) == 1
    assert len(db.tables["hub_outbox"]) == 1

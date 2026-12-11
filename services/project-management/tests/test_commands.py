"""Unit tests for the async command entry (task 6.1; design D6/§4,
threat-model R1/R9/R12) — envelope parsing (incl. the malformed-principal and
unknown-command permanent acks), the trust-invariant pin, the Cedar decision
on every message, idempotent replay via the shared gateway, the
permanent/transient classification and the stale-command ack-no-retry path."""

from __future__ import annotations

import json
import uuid
from typing import Any

import pytest
from conftest import ASSIGNED_CUSTOMER, PM
from galaxy_common import db
from galaxy_common.testing import make_api_event
from galaxy_common.tmf import TmfApiError, TmfErrorKind

from project_management import (
    appointments,
    command_consumer,
    commands,
    deps,
    domain,
    repository,
)
from project_management.config import BASE_PATH


@pytest.fixture
def project(dsql: Any) -> str:
    """A project of the assigned customer (c-1)."""

    def work(conn: Any) -> str:
        row = repository.insert_manual_project(
            conn,
            project_id=str(uuid.uuid4()),
            customer_external_id=ASSIGNED_CUSTOMER,
            name="Acme rollout",
            description=None,
        )
        return str(row["id"])

    return db.transaction(work, provider=deps.get_provider())


def _envelope(
    command: str,
    payload: dict[str, Any],
    *,
    key: str = "k-async-1",
    principal: dict[str, Any] | None = None,
    correlation_id: str | None = "corr-async-1",
) -> dict[str, Any]:
    envelope: dict[str, Any] = {
        "command": command,
        "payload": payload,
        "idempotencyKey": key,
    }
    if correlation_id is not None:
        envelope["correlationId"] = correlation_id
    if principal is not None:
        envelope["principal"] = principal
    return envelope


def _pm_principal() -> dict[str, Any]:
    return {"sub": PM.subject, "roles": ["customerProjectManager"]}


def _create_payload(project_id: str) -> dict[str, Any]:
    return {
        "customerProjectId": project_id,
        "category": "siteSurvey",
        "validFor": {"start": "2027-02-10T09:00:00Z", "end": "2027-02-10T11:00:00Z"},
        "relatedParty": [{"id": "pm-1", "role": "project manager"}],
    }


def _sqs_event(body: Any, message_id: str = "m-1") -> dict[str, Any]:
    raw = body if isinstance(body, str) else json.dumps(body)
    return {
        "Records": [
            {
                "messageId": message_id,
                "body": raw,
                "attributes": {"approximateReceiveCount": "1"},
            }
        ]
    }


def _appointments(conn: Any) -> list[dict[str, Any]]:
    return conn.tables.get("project_appointment", [])


# --------------------------------------------------------------------------
# Envelope parsing (R1 — fail closed)
# --------------------------------------------------------------------------


def test_valid_envelope_parses() -> None:
    envelope = commands.parse_envelope(
        _envelope(
            "createAppointment", {"customerProjectId": "p-1"}, principal=_pm_principal()
        )
    )
    assert envelope.command == "createAppointment"
    assert envelope.principal.sub == PM.subject


@pytest.mark.parametrize(
    "body",
    [
        "{}",  # missing every field
        # absent principal
        json.dumps(
            {
                "command": "createAppointment",
                "payload": {},
                "idempotencyKey": "k",
            }
        ),
        # malformed principal (no sub)
        json.dumps(
            {
                "command": "createAppointment",
                "payload": {},
                "idempotencyKey": "k",
                "principal": {"roles": ["customerProjectManager"]},
            }
        ),
        # unknown command
        json.dumps(
            {
                "command": "dropDatabase",
                "payload": {},
                "idempotencyKey": "k",
                "principal": _pm_principal(),
            }
        ),
        # missing idempotencyKey
        json.dumps(
            {
                "command": "createAppointment",
                "payload": {},
                "principal": _pm_principal(),
            }
        ),
        # unknown envelope field (closed model)
        json.dumps(
            {
                "command": "createAppointment",
                "payload": {},
                "idempotencyKey": "k",
                "principal": _pm_principal(),
                "extra": True,
            }
        ),
    ],
)
def test_invalid_envelopes_are_permanent_rejects(body: str) -> None:
    """R1: an invalid envelope is a permanent 400-class reject — never
    executed."""
    with pytest.raises(TmfApiError):
        commands.parse_envelope(json.loads(body))


def test_malformed_json_body_is_a_permanent_reject() -> None:
    """The consumer's own JSON parse of a malformed body raises a permanent
    400-class error (the message is never executed)."""
    response = command_consumer.handler(_sqs_event("not json"), None)
    assert response == {"batchItemFailures": []}  # acked


def test_trust_invariant_is_pinned(dsql: Any, vp: Any, project: str) -> None:
    """R1: the trust invariant is stated in commands.py AND pinned with a
    test — an envelope with an absent principal is permanently rejected and
    never executed (no appointment is created)."""
    assert "trusted producer" in commands.TRUST_INVARIANT
    assert "fails closed" in commands.TRUST_INVARIANT

    response = command_consumer.handler(
        _sqs_event(
            _envelope(
                "createAppointment",
                _create_payload(project),
                principal=None,  # absent principal
            )
        ),
        None,
    )
    assert response == {"batchItemFailures": []}  # acked, not retried
    rows = db.transaction(_appointments, provider=deps.get_provider())
    assert rows == []


# --------------------------------------------------------------------------
# The same Cedar decision on every message (R9)
# --------------------------------------------------------------------------


def test_cedar_decision_runs_on_every_message(
    dsql: Any, vp: Any, publisher: Any, project: str
) -> None:
    """The consumer makes the same Cedar decision the REST path makes — the
    VP client is called for the message."""
    response = command_consumer.handler(
        _sqs_event(
            _envelope(
                "createAppointment",
                _create_payload(project),
                principal=_pm_principal(),
            )
        ),
        None,
    )
    assert response == {"batchItemFailures": []}
    assert vp.calls, "the Cedar decision must run on every message"
    rows = db.transaction(_appointments, provider=deps.get_provider())
    assert len(rows) == 1
    assert rows[0]["status"] == "initialized"
    # The create event published (post-commit, same as the REST path).
    assert len(publisher.published) == 1
    assert (
        publisher.published[0]["type"]
        == "galaxy.project-management.AppointmentCreateEvent"
    )


def test_unassigned_principal_is_permanently_rejected(
    dsql: Any, vp: Any, publisher: Any, project: str
) -> None:
    """R9: a denied command is a permanent outcome (logged + acked) — no
    appointment, no event."""
    response = command_consumer.handler(
        _sqs_event(
            _envelope(
                "createAppointment",
                _create_payload(project),
                principal={"sub": "user-attacker", "roles": ["customerProjectManager"]},
            )
        ),
        None,
    )
    assert response == {"batchItemFailures": []}
    rows = db.transaction(_appointments, provider=deps.get_provider())
    assert rows == []
    assert publisher.published == []


# --------------------------------------------------------------------------
# The same handlers as the router (one domain service, one result)
# --------------------------------------------------------------------------


def test_create_appointment_via_command_matches_the_rest_shape(
    dsql: Any, vp: Any, publisher: Any, project: str
) -> None:
    outcome, correlation_id = commands.execute_command(
        commands.parse_envelope(
            _envelope(
                "createAppointment",
                _create_payload(project),
                principal=_pm_principal(),
            )
        )
    )
    assert outcome == "processed"
    assert correlation_id == "corr-async-1"
    rows = db.transaction(_appointments, provider=deps.get_provider())
    assert len(rows) == 1
    assert rows[0]["status"] == "initialized"
    assert rows[0]["created_by"] == PM.subject  # rebuilt from the envelope principal


def test_duplicate_command_is_idempotent_via_the_gateway(
    dsql: Any, vp: Any, publisher: Any, project: str
) -> None:
    """R12: a redelivered or duplicated command returns the original result
    and creates nothing twice."""
    envelope = commands.parse_envelope(
        _envelope(
            "createAppointment",
            _create_payload(project),
            principal=_pm_principal(),
        )
    )
    first_outcome, _ = commands.execute_command(envelope)
    second_outcome, _ = commands.execute_command(envelope)
    assert first_outcome == "processed"
    assert second_outcome == "duplicate"
    rows = db.transaction(_appointments, provider=deps.get_provider())
    assert len(rows) == 1
    assert len(publisher.published) == 1


def test_cross_entry_duplicate_is_deduplicated(
    as_caller: Any,
    vp: Any,
    publisher: Any,
    project: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """RC-1 / m-0943: the REST router and the async command-consumer are
    different Lambdas — ``AWS_LAMBDA_FUNCTION_NAME`` differs between them.
    A duplicate submitted through the OTHER entry with the same
    Idempotency-Key and principal must return the original result: the
    record key is entry-independent (fixed ``key_prefix``), so nothing is
    created twice (D6/R12)."""
    body = _create_payload(project)
    key = "k-cross-entry"

    # Entry 1: the REST router Lambda.
    monkeypatch.setenv(
        "AWS_LAMBDA_FUNCTION_NAME", "galaxy-dev-projectmanagement-router"
    )
    as_caller(PM)
    rest = appointments.create_appointment_handler(
        make_api_event(
            method="POST",
            path=f"{BASE_PATH}/appointment",
            headers={"Idempotency-Key": key},
            body=body,
        ),
        None,
    )
    assert rest["statusCode"] == 201

    # Entry 2: the async command-consumer Lambda — a different function name.
    monkeypatch.setenv(
        "AWS_LAMBDA_FUNCTION_NAME", "galaxy-dev-projectmanagement-commandconsumer"
    )
    outcome, _ = commands.execute_command(
        commands.parse_envelope(
            _envelope("createAppointment", body, key=key, principal=_pm_principal())
        )
    )
    assert outcome == "duplicate"
    rows = db.transaction(_appointments, provider=deps.get_provider())
    assert len(rows) == 1
    assert len(publisher.published) == 1


def test_malformed_envelope_correlation_id_is_substituted(
    dsql: Any, vp: Any, publisher: Any, project: str
) -> None:
    """RC-2 / m-0944 (TM-02): the envelope's ``correlationId`` is a
    pass-through of the end caller's header — the producer trust boundary
    does not extend to its content. It is validated against
    ``CORRELATION_ID_RE`` and substituted on mismatch (exactly like the REST
    path's inbound header); a malformed id never rides into the logs or the
    outbox envelope's ``correlationid`` extension."""
    from galaxy_common.observability import CORRELATION_ID_RE

    malformed = "bad\nid\x00with-control"
    outcome, correlation_id = commands.execute_command(
        commands.parse_envelope(
            _envelope(
                "createAppointment",
                _create_payload(project),
                principal=_pm_principal(),
                correlation_id=malformed,
            )
        )
    )
    assert outcome == "processed"
    assert CORRELATION_ID_RE.match(correlation_id) is not None
    assert correlation_id != malformed
    # The outbox envelope carries the substituted id — the raw value appears
    # nowhere in it (no log injection, no poison envelope extension).
    assert publisher.published
    for envelope in publisher.published:
        assert malformed not in json.dumps(envelope)
        assert envelope["correlationid"] == correlation_id
        assert envelope["data"]["correlationId"] == correlation_id


def test_consumer_substitutes_malformed_envelope_correlation_id(
    dsql: Any, vp: Any, publisher: Any, project: str
) -> None:
    """RC-2 / m-0944: the consumer validates the envelope's correlation id
    before it enters the log context — a malformed id is substituted and the
    message still processes normally (acked, one appointment)."""
    response = command_consumer.handler(
        _sqs_event(
            _envelope(
                "createAppointment",
                _create_payload(project),
                principal=_pm_principal(),
                correlation_id="bad id\n",
            )
        ),
        None,
    )
    assert response == {"batchItemFailures": []}
    rows = db.transaction(_appointments, provider=deps.get_provider())
    assert len(rows) == 1


def test_patch_appointment_via_command(
    dsql: Any, vp: Any, publisher: Any, project: str
) -> None:
    envelope = commands.parse_envelope(
        _envelope(
            "createAppointment",
            _create_payload(project),
            key="k-create",
            principal=_pm_principal(),
        )
    )
    commands.execute_command(envelope)
    appointment_id = db.transaction(_appointments, provider=deps.get_provider())[0][
        "id"
    ]

    patch = commands.parse_envelope(
        _envelope(
            "patchAppointment",
            {"id": str(appointment_id), "status": "confirmed"},
            key="k-patch",
            principal=_pm_principal(),
        )
    )
    outcome, _ = commands.execute_command(patch)
    assert outcome == "processed"
    rows = db.transaction(_appointments, provider=deps.get_provider())
    assert rows[0]["status"] == "confirmed"
    assert any(
        e["type"] == "galaxy.project-management.AppointmentStateChangeEvent"
        for e in publisher.published
    )


def test_patch_appointment_with_crafted_id_is_permanent(
    dsql: Any, vp: Any, project: str
) -> None:
    """R6: a crafted (non-UUID) id in the patch payload is a permanent
    reject — never executed."""
    with pytest.raises(TmfApiError):
        commands.execute_command(
            commands.parse_envelope(
                _envelope(
                    "patchAppointment",
                    {"id": "../../etc/passwd", "status": "confirmed"},
                    principal=_pm_principal(),
                )
            )
        )


def test_generate_status_report_via_command(dsql: Any, vp: Any, project: str) -> None:
    outcome, _ = commands.execute_command(
        commands.parse_envelope(
            _envelope(
                "generateStatusReport",
                {"customerProjectId": project},
                principal=_pm_principal(),
            )
        )
    )
    assert outcome == "processed"
    reports = db.transaction(
        lambda conn: repository.list_status_reports(conn, customer_project_id=project)[
            1
        ],
        provider=deps.get_provider(),
    )
    assert len(reports) == 1


# --------------------------------------------------------------------------
# Error classification (permanent vs transient)
# --------------------------------------------------------------------------


def test_classification_predicate() -> None:
    """The permanent/transient classification predicate (design §4)."""
    assert domain.is_permanent(TmfApiError(TmfErrorKind.VALIDATION))
    assert domain.is_permanent(TmfApiError(TmfErrorKind.AUTHORIZATION))
    assert domain.is_permanent(TmfApiError(TmfErrorKind.NOT_FOUND))
    assert domain.is_permanent(TmfApiError(TmfErrorKind.STATE_CONFLICT))
    assert not domain.is_permanent(TmfApiError(TmfErrorKind.DOWNSTREAM_UNAVAILABLE))
    assert not domain.is_permanent(RuntimeError("dsql down"))


def test_stale_command_is_acked_permanently_no_retry(
    dsql: Any, vp: Any, publisher: Any, project: str
) -> None:
    """R12: a stale command (a reschedule after the appointment was confirmed
    by another path) is acked as a permanent 409 outcome — no retry storm."""
    create = commands.parse_envelope(
        _envelope(
            "createAppointment",
            _create_payload(project),
            key="k-create",
            principal=_pm_principal(),
        )
    )
    commands.execute_command(create)
    appointment_id = str(
        db.transaction(_appointments, provider=deps.get_provider())[0]["id"]
    )
    confirm = commands.parse_envelope(
        _envelope(
            "patchAppointment",
            {"id": appointment_id, "status": "confirmed"},
            key="k-confirm",
            principal=_pm_principal(),
        )
    )
    commands.execute_command(confirm)

    # The stale reschedule (the appointment is now confirmed — ADR-0018).
    response = command_consumer.handler(
        _sqs_event(
            _envelope(
                "patchAppointment",
                {
                    "id": appointment_id,
                    "validFor": {
                        "start": "2027-03-01T09:00:00Z",
                        "end": "2027-03-01T11:00:00Z",
                    },
                },
                key="k-stale",
                principal=_pm_principal(),
            )
        ),
        None,
    )
    assert response == {"batchItemFailures": []}  # acked — no redelivery
    rows = db.transaction(_appointments, provider=deps.get_provider())
    assert rows[0]["status"] == "confirmed"  # unchanged


def test_transient_failure_is_a_batch_item_failure(dsql: Any, project: str) -> None:
    """Transient (policy service unavailable) → redelivery → DLQ after 5."""
    from conftest import FakePolicyClient

    deps.set_vp_client(FakePolicyClient(raises=RuntimeError("vp down")))
    response = command_consumer.handler(
        _sqs_event(
            _envelope(
                "createAppointment",
                _create_payload(project),
                principal=_pm_principal(),
            ),
            message_id="m-transient",
        ),
        None,
    )
    assert response == {"batchItemFailures": [{"itemIdentifier": "m-transient"}]}
    rows = db.transaction(_appointments, provider=deps.get_provider())
    assert rows == []

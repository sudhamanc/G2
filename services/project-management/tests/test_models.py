"""Unit tests for the closed boundary models (task 1.3 — design › §1;
threat model R3/R7/R11).

Covers: the closed create/patch payloads (unknown keys rejected, ``status``
not settable on create, non-patchable ``customerProjectId``/``siteId``), the
string-length caps on every free-text field (boundary values included), the
TMF646 read-model shape (``@type`` alias, ``to_tmf_dict`` serialization), the
report/snapshot/export/jeopardy-summary shapes, and the async command envelope
(closed, fail-closed on unknown command / absent principal, **no**
``maxLength`` on ``idempotencyKey``/``correlationId`` — the m-0139 lesson).
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest
from pydantic import ValidationError

from project_management import models

_START = datetime(2026, 12, 10, 9, 0, tzinfo=UTC)
_END = datetime(2026, 12, 10, 11, 0, tzinfo=UTC)

_WINDOW: dict[str, Any] = {"start": _START.isoformat(), "end": _END.isoformat()}


def _create_payload(**overrides: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "customerProjectId": "p-1",
        "validFor": _WINDOW,
        "category": "siteSurvey",
        "description": "Site survey visit",
        "relatedParty": [{"id": "u-1", "role": "project manager", "name": "A. Person"}],
        "relatedPlace": {"id": "site-a", "name": "Site A"},
        "relatedEntity": [{"id": "o-1", "type": "order", "name": "Order 1"}],
    }
    body.update(overrides)
    return body


# --------------------------------------------------------------------------
# AppointmentCreate — closed, status not settable (R3)
# --------------------------------------------------------------------------


def test_create_payload_parses() -> None:
    body = models.AppointmentCreate.model_validate(_create_payload())
    assert body.customerProjectId == "p-1"
    assert body.validFor.end > body.validFor.start  # typed, window rule is 3.1


def test_create_requires_customer_project_id_and_valid_for() -> None:
    with pytest.raises(ValidationError):
        models.AppointmentCreate.model_validate({"validFor": _WINDOW})
    with pytest.raises(ValidationError):
        models.AppointmentCreate.model_validate({"customerProjectId": "p-1"})


def test_create_rejects_status_not_settable() -> None:
    # An appointment is always created initialized (design §1).
    with pytest.raises(ValidationError):
        models.AppointmentCreate.model_validate(_create_payload(status="confirmed"))


def test_create_rejects_unknown_keys() -> None:
    for key in ("id", "href", "created_by", "createdBy", "transitions", "status"):
        with pytest.raises(ValidationError):
            models.AppointmentCreate.model_validate(_create_payload(**{key: "x"}))


def test_create_rejects_empty_customer_project_id() -> None:
    with pytest.raises(ValidationError):
        models.AppointmentCreate.model_validate(_create_payload(customerProjectId=""))


# --------------------------------------------------------------------------
# AppointmentPatch — closed against the pinned patchable set (R3)
# --------------------------------------------------------------------------


def test_patch_accepts_the_patched_set() -> None:
    body = models.AppointmentPatch.model_validate(
        {
            "category": "siteSurvey",
            "description": "new text",
            "validFor": _WINDOW,
            "relatedParty": [{"id": "u-1", "role": "field engineer"}],
            "relatedPlace": {"id": "site-b"},
            "relatedEntity": [],
            "status": "confirmed",
        }
    )
    assert body.status == "confirmed"


def test_patch_rejects_non_patchable_scoping_keys() -> None:
    for key in ("customerProjectId", "siteId", "created_by", "createdBy", "id"):
        with pytest.raises(ValidationError):
            models.AppointmentPatch.model_validate({key: "x"})


def test_patch_rejects_unknown_status_value() -> None:
    with pytest.raises(ValidationError):
        models.AppointmentPatch.model_validate({"status": "scheduled"})


# --------------------------------------------------------------------------
# String-length caps (R7/R11 — the contract declares none)
# --------------------------------------------------------------------------


def test_description_cap_boundary() -> None:
    models.AppointmentCreate.model_validate(
        _create_payload(description="x" * models.DESCRIPTION_MAX_LEN)
    )
    with pytest.raises(ValidationError):
        models.AppointmentCreate.model_validate(
            _create_payload(description="x" * (models.DESCRIPTION_MAX_LEN + 1))
        )


def test_category_cap_boundary() -> None:
    models.AppointmentCreate.model_validate(
        _create_payload(category="c" * models.CATEGORY_MAX_LEN)
    )
    with pytest.raises(ValidationError):
        models.AppointmentCreate.model_validate(
            _create_payload(category="c" * (models.CATEGORY_MAX_LEN + 1))
        )


def test_participant_name_and_role_caps() -> None:
    models.AppointmentCreate.model_validate(
        _create_payload(
            relatedParty=[
                {
                    "id": "u-1",
                    "role": "r" * models.PARTICIPANT_ROLE_MAX_LEN,
                    "name": "n" * models.PARTICIPANT_NAME_MAX_LEN,
                }
            ]
        )
    )
    with pytest.raises(ValidationError):
        models.AppointmentCreate.model_validate(
            _create_payload(
                relatedParty=[
                    {
                        "id": "u-1",
                        "role": "r" * (models.PARTICIPANT_ROLE_MAX_LEN + 1),
                    }
                ]
            )
        )
    with pytest.raises(ValidationError):
        models.AppointmentCreate.model_validate(
            _create_payload(
                relatedParty=[
                    {
                        "id": "u-1",
                        "role": "engineer",
                        "name": "n" * (models.PARTICIPANT_NAME_MAX_LEN + 1),
                    }
                ]
            )
        )


def test_place_name_cap() -> None:
    models.AppointmentCreate.model_validate(
        _create_payload(relatedPlace={"name": "p" * models.PLACE_NAME_MAX_LEN})
    )
    with pytest.raises(ValidationError):
        models.AppointmentCreate.model_validate(
            _create_payload(
                relatedPlace={"name": "p" * (models.PLACE_NAME_MAX_LEN + 1)}
            )
        )


def test_patch_caps_apply_too() -> None:
    with pytest.raises(ValidationError):
        models.AppointmentPatch.model_validate(
            {"description": "x" * (models.DESCRIPTION_MAX_LEN + 1)}
        )


def test_related_entity_is_opaque_and_uncapped() -> None:
    # The contract stores relatedEntity as-is (opaque reference) — no cap.
    body = models.AppointmentCreate.model_validate(
        _create_payload(relatedEntity=[{"name": "x" * 5000}])
    )
    assert body.relatedEntity[0].name is not None


# --------------------------------------------------------------------------
# Appointment read model (TMF646 v4 shape)
# --------------------------------------------------------------------------


def _appointment_dict(**overrides: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "id": "a-1",
        "href": "/tmf-api/projectManagement/v5/appointment/a-1",
        "@type": "Appointment",
        "customerProjectId": "p-1",
        "siteId": "s-1",
        "status": "initialized",
        "validFor": _WINDOW,
        "relatedParty": [{"id": "u-1", "role": "project manager"}],
        "transitions": [
            {"to": "initialized", "at": _START.isoformat(), "by": "user-1"}
        ],
        "createdDate": _START.isoformat(),
    }
    body.update(overrides)
    return body


def test_appointment_read_model_parses_and_serializes() -> None:
    appt = models.Appointment.model_validate(_appointment_dict())
    assert appt.type == "Appointment"
    assert appt.siteId == "s-1"
    dumped = appt.to_tmf_dict()
    assert dumped["@type"] == "Appointment"
    assert dumped["customerProjectId"] == "p-1"
    assert dumped["transitions"][0]["to"] == "initialized"
    assert dumped["transitions"][0]["by"] == "user-1"


def test_appointment_rejects_unknown_status_and_extra_keys() -> None:
    with pytest.raises(ValidationError):
        models.Appointment.model_validate(_appointment_dict(status="scheduled"))
    with pytest.raises(ValidationError):
        models.Appointment.model_validate(_appointment_dict(created_by="x"))


def test_appointment_transition_from_is_optional() -> None:
    appt = models.Appointment.model_validate(
        _appointment_dict(
            transitions=[
                {
                    "from": "initialized",
                    "to": "confirmed",
                    "at": _END.isoformat(),
                    "by": "u",
                }
            ]
        )
    )
    assert appt.transitions[0].from_status == "initialized"


# --------------------------------------------------------------------------
# Jeopardy summary (D4)
# --------------------------------------------------------------------------


def test_jeopardy_summary_requires_project_and_by_site() -> None:
    with pytest.raises(ValidationError):
        models.JeopardySummary.model_validate({"bySite": []})
    summary = models.JeopardySummary.model_validate(
        {
            "customerProjectId": "p-1",
            "bySite": [
                {
                    "siteId": "s-1",
                    "siteCode": "site-a",
                    "siteName": "Site A",
                    "milestones": [
                        {
                            "id": "m-1",
                            "name": "Milestone 1",
                            "jeopardyReason": "order item oi-1 in jeopardy",
                            "dueDate": _END.isoformat(),
                        }
                    ],
                }
            ],
        }
    )
    assert summary.bySite[0].milestones[0].jeopardyReason


def test_jeopardy_milestone_requires_id_and_reason() -> None:
    with pytest.raises(ValidationError):
        models.JeopardyMilestone.model_validate({"name": "m"})
    with pytest.raises(ValidationError):
        models.JeopardyMilestone.model_validate({"id": "m-1"})


# --------------------------------------------------------------------------
# Status report / snapshot / export result
# --------------------------------------------------------------------------


def test_status_report_requires_generated_at_and_snapshot() -> None:
    with pytest.raises(ValidationError):
        models.StatusReport.model_validate(
            {
                "id": "r-1",
                "href": "/x",
                "@type": "StatusReport",
                "customerProjectId": "p-1",
            }
        )
    report = models.StatusReport.model_validate(
        {
            "id": "r-1",
            "href": "/x",
            "@type": "StatusReport",
            "customerProjectId": "p-1",
            "generatedAt": _END.isoformat(),
            "snapshot": {
                "project": {"id": "p-1", "name": "Acme", "state": "active"},
                "sites": [
                    {"id": "s-1", "siteCode": "site-a", "rolledUpStatus": "inProgress"}
                ],
                "milestones": [
                    {
                        "id": "m-1",
                        "state": "pending",
                        "jeopardy": True,
                        "jeopardyReason": "r",
                    }
                ],
                "jeopardySummary": {"customerProjectId": "p-1", "bySite": []},
                "openRaItems": [
                    {
                        "id": "ra-1",
                        "raType": "risk",
                        "title": "t",
                        "owner": "o",
                        "status": "open",
                    }
                ],
                "upcomingAppointments": [
                    {"id": "a-1", "status": "confirmed", "validFor": _WINDOW}
                ],
            },
        }
    )
    assert report.type == "StatusReport"
    assert report.snapshot.openRaItems[0].raType == "risk"


def test_status_report_snapshot_rejects_unknown_enum_values() -> None:
    with pytest.raises(ValidationError):
        models.StatusReportSnapshot.model_validate({"project": {"state": "archived"}})
    with pytest.raises(ValidationError):
        models.StatusReportSnapshot.model_validate(
            {"openRaItems": [{"raType": "blocker"}]}
        )


def test_status_report_create_is_closed() -> None:
    models.StatusReportCreate.model_validate({"customerProjectId": "p-1"})
    with pytest.raises(ValidationError):
        models.StatusReportCreate.model_validate(
            {"customerProjectId": "p-1", "format": "pdf"}
        )


def test_status_report_export_result_shape() -> None:
    result = models.StatusReportExportResult.model_validate(
        {
            "reportId": "r-1",
            "format": "application/pdf",
            "downloadUrl": "https://example.invalid/x?sig=1",
            "expiresAt": _END.isoformat(),
        }
    )
    assert result.format == "application/pdf"
    with pytest.raises(ValidationError):
        models.StatusReportExportResult.model_validate(
            {
                "reportId": "r-1",
                "format": "text/html",
                "downloadUrl": "https://example.invalid/x",
                "expiresAt": _END.isoformat(),
            }
        )


# --------------------------------------------------------------------------
# Async command envelope (D6 — closed, fail closed)
# --------------------------------------------------------------------------


def _envelope(**overrides: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "command": "createAppointment",
        "payload": _create_payload(),
        "idempotencyKey": "key-1",
        "correlationId": "corr-1",
        "principal": {"sub": "user-1", "roles": ["customerProjectManager"]},
    }
    body.update(overrides)
    return body


def test_envelope_parses() -> None:
    env = models.CommandEnvelope.model_validate(_envelope())
    assert env.command == "createAppointment"
    assert env.principal.sub == "user-1"
    assert env.correlationId == "corr-1"


def test_envelope_rejects_unknown_command() -> None:
    with pytest.raises(ValidationError):
        models.CommandEnvelope.model_validate(_envelope(command="deleteAppointment"))


def test_envelope_rejects_absent_or_malformed_principal() -> None:
    body = _envelope()
    del body["principal"]
    with pytest.raises(ValidationError):
        models.CommandEnvelope.model_validate(body)
    with pytest.raises(ValidationError):
        models.CommandEnvelope.model_validate(_envelope(principal={"sub": ""}))
    with pytest.raises(ValidationError):
        models.CommandEnvelope.model_validate(_envelope(principal={"roles": ["x"]}))


def test_envelope_rejects_unknown_keys() -> None:
    for key in ("idempotency_key", "actor", "responseQueue"):
        with pytest.raises(ValidationError):
            models.CommandEnvelope.model_validate(_envelope(**{key: "x"}))


def test_envelope_requires_non_empty_idempotency_key() -> None:
    with pytest.raises(ValidationError):
        models.CommandEnvelope.model_validate(_envelope(idempotencyKey=""))


def test_envelope_has_no_max_length_on_key_or_correlation_id() -> None:
    # m-0139 lesson: the gateway hashes the key; the handler substitutes a
    # malformed correlation id — no length bound is declared or enforced.
    env = models.CommandEnvelope.model_validate(
        _envelope(idempotencyKey="k" * 5000, correlationId="c" * 5000)
    )
    assert len(env.idempotencyKey) == 5000
    # correlationId is optional (the consumer may generate one)
    body = _envelope()
    del body["correlationId"]
    models.CommandEnvelope.model_validate(body)

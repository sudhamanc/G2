"""Unit tests for the report generate/export handlers (task 4.4) — the spec
scenarios "Report reflects current state", "Report includes jeopardy roll-up
and upcoming appointments", "Report generation is recorded and retrievable",
"Report export is a document download", "Report for an unassigned customer
is refused" — plus the key-injection (R6), presigned-URL log hygiene (R5)
and policy legs."""

from __future__ import annotations

import json
import logging
import uuid
from datetime import UTC, datetime
from typing import Any

import pytest
from conftest import ADMIN, ASSIGNED_CUSTOMER, PM, UNASSIGNED_CUSTOMER
from galaxy_common import db
from galaxy_common.testing import make_api_event

from project_management import deps, reports, repository
from project_management.config import BASE_PATH


class FakeS3:
    """The S3 seam fake: records puts and presigns (no AWS)."""

    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}
        self.presigns: list[tuple[str, int]] = []

    def put_object(
        self, *, Bucket: str, Key: str, Body: bytes, ContentType: str
    ) -> None:
        self.objects[Key] = Body

    def generate_presigned_url(
        self,
        method: str,
        Params: dict[str, Any] | None = None,
        ExpiresIn: int | None = None,
    ) -> str:
        assert method == "get_object"
        params = Params or {}
        self.presigns.append((str(params.get("Key")), int(ExpiresIn or 0)))
        return (
            f"https://{params.get('Bucket')}.s3.us-east-2.amazonaws.com/"
            f"{params.get('Key')}?X-Amz-Expires={ExpiresIn}"
        )


@pytest.fixture
def s3() -> FakeS3:
    client = FakeS3()
    deps.set_s3(client)
    return client


@pytest.fixture
def seeded_project(dsql: Any) -> dict[str, Any]:
    """A project of the assigned customer with a site, an order, a milestone
    (in jeopardy), an open RAID item and a future appointment."""
    project_id = str(uuid.uuid4())
    appointment_id = str(uuid.uuid4())

    def work(conn: Any) -> dict[str, Any]:
        repository.insert_manual_project(
            conn,
            project_id=project_id,
            customer_external_id=ASSIGNED_CUSTOMER,
            name="Acme enterprise rollout",
            description=None,
        )
        site, _ = repository.find_or_create_site(
            conn,
            project_id=project_id,
            site_code="site-a",
            site_name="Site A",
            place_ref={"code": "site-a"},
        )
        site_row_id = str(site["id"])
        order, _ = repository.find_or_create_order(
            conn,
            project_id=project_id,
            order_id=str(uuid.uuid4()),
            order_state="inProgress",
            requested_completion_date=datetime(2027, 3, 31, tzinfo=UTC),
        )
        repository.link_order_site(
            conn, order_project_id=str(order["id"]), site_id=site_row_id
        )
        repository.find_or_create_order_item(
            conn,
            order_project_id=str(order["id"]),
            order_item_id="oi-1",
            state="inProgress",
        )
        milestone, _ = repository.find_or_create_milestone(
            conn,
            project_id=project_id,
            order_project_id=str(order["id"]),
            name="po-1 completion",
            due_date=datetime(2027, 3, 31, tzinfo=UTC),
        )
        repository.update_milestone_jeopardy(
            conn,
            milestone_id=str(milestone["id"]),
            jeopardy=True,
            reason="order item oi-1 in jeopardy",
        )
        repository.insert_ra_item(
            conn,
            item_id=str(uuid.uuid4()),
            project_id=project_id,
            site_id=site_row_id,
            ra_type="risk",
            title="Site access delay",
            description=None,
            owner="pm-1",
            status="open",
            due_date=None,
            transitions="[]",
            created_by="pm-1",
        )
        repository.insert_appointment(
            conn,
            appointment_id=appointment_id,
            project_id=project_id,
            site_id=site_row_id,
            category="siteSurvey",
            description=None,
            valid_for_start=datetime(2027, 2, 12, 9, tzinfo=UTC),
            valid_for_end=datetime(2027, 2, 12, 11, tzinfo=UTC),
            related_party=[],
            related_place={},
            related_entity=[],
            transitions=[],
            created_by="user-pm",
        )
        return {
            "project_id": project_id,
            "site_id": site_row_id,
            "appointment_id": appointment_id,
        }

    return db.transaction(work, provider=deps.get_provider())


def _post(
    handler: Any, path: str, body: Any, key: str | None = "k-1"
) -> dict[str, Any]:
    headers = {"Idempotency-Key": key} if key is not None else {}
    return handler(
        make_api_event(method="POST", path=path, headers=headers, body=body), None
    )


def _generate(as_caller: Any, project_id: str, key: str = "k-gen") -> dict[str, Any]:
    return _post(
        reports.generate_status_report_handler,
        f"{BASE_PATH}/statusReport",
        {"customerProjectId": project_id},
        key=key,
    )


def _export(as_caller: Any, report_id: str) -> dict[str, Any]:
    return reports.export_status_report_handler(
        make_api_event(
            method="POST", path=f"{BASE_PATH}/statusReport/{report_id}/export"
        ),
        None,
    )


# --------------------------------------------------------------------------
# Generation
# --------------------------------------------------------------------------


def test_report_reflects_current_state(
    as_caller: Any, vp: Any, dsql: Any, seeded_project: Any
) -> None:
    """The spec scenario: the snapshot carries the project's live sections."""
    as_caller(PM)
    response = _generate(as_caller, seeded_project["project_id"])
    assert response["statusCode"] == 201
    body = json.loads(response["body"])
    assert body["@type"] == "StatusReport"
    assert body["customerProjectId"] == seeded_project["project_id"]
    snapshot = body["snapshot"]
    assert snapshot["project"]["name"] == "Acme enterprise rollout"
    assert snapshot["project"]["state"] == "active"
    assert len(snapshot["sites"]) == 1
    assert snapshot["sites"][0]["siteCode"] == "site-a"
    assert "location" in {k.lower() for k in response["headers"]}


def test_report_includes_jeopardy_rollup_and_upcoming_appointments(
    as_caller: Any, vp: Any, dsql: Any, seeded_project: Any
) -> None:
    as_caller(PM)
    response = _generate(as_caller, seeded_project["project_id"])
    snapshot = json.loads(response["body"])["snapshot"]
    # The jeopardy roll-up names the at-risk milestone with its reason.
    by_site = snapshot["jeopardySummary"]["bySite"]
    assert len(by_site) == 1
    assert by_site[0]["siteCode"] == "site-a"
    assert (
        by_site[0]["milestones"][0]["jeopardyReason"] == "order item oi-1 in jeopardy"
    )
    # The open RAID item and the upcoming appointment are listed.
    assert snapshot["openRaItems"][0]["title"] == "Site access delay"
    upcoming = snapshot["upcomingAppointments"]
    assert len(upcoming) == 1
    assert upcoming[0]["id"] == seeded_project["appointment_id"]


def test_report_generation_is_recorded_and_retrievable(
    as_caller: Any, vp: Any, dsql: Any, seeded_project: Any
) -> None:
    """Two generations → two instances; the first instance is unchanged."""
    as_caller(PM)
    project_id = seeded_project["project_id"]
    first = _generate(as_caller, project_id, key="k-gen-1")
    second = _generate(as_caller, project_id, key="k-gen-2")
    assert first["statusCode"] == 201
    assert second["statusCode"] == 201
    first_id = json.loads(first["body"])["id"]
    second_id = json.loads(second["body"])["id"]
    assert first_id != second_id

    def rows(conn: Any) -> list[dict[str, Any]]:
        return repository.list_status_reports(conn, customer_project_id=project_id)[1]

    instances = db.transaction(rows, provider=deps.get_provider())
    assert len(instances) == 2
    # The first instance's snapshot is intact (never mutated).
    first_row = next(r for r in instances if str(r["id"]) == first_id)
    assert first_row["snapshot"]["project"]["name"] == "Acme enterprise rollout"


def test_duplicate_generation_is_idempotent(
    as_caller: Any, vp: Any, dsql: Any, seeded_project: Any
) -> None:
    as_caller(PM)
    project_id = seeded_project["project_id"]
    first = _generate(as_caller, project_id, key="k-dup")
    second = _generate(as_caller, project_id, key="k-dup")
    assert second["body"] == first["body"]

    def count(conn: Any) -> int:
        return repository.list_status_reports(conn, customer_project_id=project_id)[0]

    assert db.transaction(count, provider=deps.get_provider()) == 1


def test_generation_without_idempotency_key_is_rejected(
    as_caller: Any, vp: Any, dsql: Any, seeded_project: Any
) -> None:
    as_caller(PM)
    response = _post(
        reports.generate_status_report_handler,
        f"{BASE_PATH}/statusReport",
        {"customerProjectId": seeded_project["project_id"]},
        key=None,
    )
    assert response["statusCode"] == 400
    assert json.loads(response["body"])["reason"] == "MissingIdempotencyKey"


def test_generation_for_unassigned_customer_is_refused(
    as_caller: Any, vp: Any, dsql: Any, seeded_project: Any
) -> None:
    """The spec scenario: an unassigned customer's project is refused with a
    403 and no report data."""
    other_project = db.transaction(
        lambda conn: repository.insert_manual_project(
            conn,
            project_id=str(uuid.uuid4()),
            customer_external_id=UNASSIGNED_CUSTOMER,
            name="Other",
            description=None,
        ),
        provider=deps.get_provider(),
    )
    as_caller(PM)
    response = _generate(as_caller, str(other_project["id"]))
    assert response["statusCode"] == 403


def test_generation_with_policy_unavailable_fails_closed(
    as_caller: Any, dsql: Any, seeded_project: Any
) -> None:
    from conftest import FakePolicyClient

    deps.set_vp_client(FakePolicyClient(raises=RuntimeError("vp down")))
    as_caller(PM)
    response = _generate(as_caller, seeded_project["project_id"])
    assert response["statusCode"] == 503


# --------------------------------------------------------------------------
# Export
# --------------------------------------------------------------------------


def test_report_export_is_a_document_download(
    as_caller: Any, vp: Any, dsql: Any, s3: FakeS3, seeded_project: Any
) -> None:
    """The spec scenario: a presigned URL (15-minute TTL) for the rendered
    PDF; the object is a real PDF under the server-generated key."""
    as_caller(PM)
    project_id = seeded_project["project_id"]
    generated = _generate(as_caller, project_id)
    report_id = json.loads(generated["body"])["id"]

    response = _export(as_caller, report_id)
    assert response["statusCode"] == 200
    body = json.loads(response["body"])
    assert body["reportId"] == report_id
    assert body["format"] == "application/pdf"
    assert "X-Amz-Expires=900" in body["downloadUrl"]  # the 15-minute TTL
    assert body["expiresAt"]

    # The server-generated key: project-reports/{projectId}/{reportId}.pdf.
    assert len(s3.objects) == 1
    key = next(iter(s3.objects))
    assert key == f"project-reports/{project_id}/{report_id}.pdf"
    assert s3.objects[key].startswith(b"%PDF")
    assert s3.presigns == [(key, 900)]

    # Re-export is effect-free: the same key, the same bytes.
    again = _export(as_caller, report_id)
    assert again["statusCode"] == 200
    assert len(s3.objects) == 1


def test_export_with_crafted_id_never_reaches_key_construction(
    as_caller: Any, vp: Any, dsql: Any, s3: FakeS3
) -> None:
    """R6: a crafted (non-UUID) id is refused before any key is built — no
    S3 put, no presign."""
    as_caller(ADMIN)
    response = _export(as_caller, "../../etc/passwd")
    assert response["statusCode"] == 404
    assert s3.objects == {}
    assert s3.presigns == []


def test_export_for_unassigned_customer_is_refused_no_url(
    as_caller: Any, vp: Any, dsql: Any, s3: FakeS3
) -> None:
    """The spec scenario: an unassigned customer's report is a 403 and no
    download URL is returned (no S3 put, no presign)."""
    other_project = db.transaction(
        lambda conn: repository.insert_manual_project(
            conn,
            project_id=str(uuid.uuid4()),
            customer_external_id=UNASSIGNED_CUSTOMER,
            name="Other",
            description=None,
        ),
        provider=deps.get_provider(),
    )
    other_report_id = str(uuid.uuid4())
    db.transaction(
        lambda conn: repository.insert_status_report(
            conn,
            report_id=other_report_id,
            project_id=str(other_project["id"]),
            generated_at=datetime(2026, 12, 9, 12, tzinfo=UTC),
            snapshot={"project": {"id": str(other_project["id"])}},
            created_by="user-pm",
        ),
        provider=deps.get_provider(),
    )
    as_caller(PM)
    response = _export(as_caller, other_report_id)
    assert response["statusCode"] == 403
    assert "downloadUrl" not in response["body"]
    assert s3.objects == {}


def test_presigned_url_never_appears_in_logs(
    as_caller: Any,
    vp: Any,
    dsql: Any,
    s3: FakeS3,
    seeded_project: Any,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """R5: the presigned URL appears in NO log record — the structured logs
    carry the report id, never the URL."""
    as_caller(PM)
    project_id = seeded_project["project_id"]
    generated = _generate(as_caller, project_id)
    report_id = json.loads(generated["body"])["id"]

    with caplog.at_level(logging.DEBUG):
        response = _export(as_caller, report_id)
    assert response["statusCode"] == 200
    download_url = json.loads(response["body"])["downloadUrl"]
    assert "X-Amz-Expires" in download_url  # the URL exists in the response
    assert download_url not in caplog.text
    assert "X-Amz-Expires" not in caplog.text
    assert "X-Amz-Signature" not in caplog.text


def test_export_unknown_report_is_404(
    as_caller: Any, vp: Any, dsql: Any, s3: FakeS3
) -> None:
    as_caller(ADMIN)
    response = _export(as_caller, str(uuid.uuid4()))
    assert response["statusCode"] == 404
    assert s3.objects == {}

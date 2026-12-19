"""Unit tests for the four document/note outbox events (task 5.1 — design ›
Events / D8). The fake-publisher assertions the task pins: exactly one event per
committed command, create-vs-version selection, **zero events on every rejection
path**, ``correlationid`` populated, ``orderid`` present iff order-tied, and
payloads carrying metadata only (no S3 URLs, no file bytes, no secrets).
"""

from __future__ import annotations

import json
import re
from typing import Any

from conftest import PM
from galaxy_common.testing import make_api_event

from project_management import documents, notes
from project_management.config import BASE_PATH

ORDER_SCOPED = "order:22222222-2222-4222-8222-222222222222"


def _order_id_for(seeded: dict) -> str:
    return seeded["order1"]


def intent_and_stage(as_caller: Any, seeded: dict, s3: Any, **kwargs: Any) -> str:
    as_caller(PM)
    resp = documents.create_document_upload_intent_handler(
        make_api_event(
            method="POST",
            path=f"{BASE_PATH}/document/uploadIntent",
            headers={"Idempotency-Key": "k-intent"},
            body={
                "name": "SOW-2027",
                "documentType": "sow",
                "customerProjectId": seeded["proj1"],
                "mimeType": "application/pdf",
                "sizeBytes": 1024,
                "fileName": "sow.pdf",
                **kwargs,
            },
        ),
        None,
    )
    upload_id = json.loads(resp["body"])["uploadId"]
    key = f"project-documents-staging/{seeded['proj1']}/{upload_id}"
    s3.objects[key] = (b"%PDF-1.4 content", "application/pdf")
    return upload_id


def confirm(
    as_caller: Any,
    seeded: dict,
    upload_id: str,
    *,
    key: str = "k-confirm",
    **extra: Any,
) -> dict:
    body: dict[str, Any] = {
        "uploadId": upload_id,
        "name": "SOW-2027",
        "documentType": "sow",
        "customerProjectId": seeded["proj1"],
        "mimeType": "application/pdf",
        "sizeBytes": 1024,
        "fileName": "sow.pdf",
        **extra,
    }
    return documents.create_document_handler(
        make_api_event(
            method="POST",
            path=f"{BASE_PATH}/document",
            headers={"Idempotency-Key": key},
            body=body,
        ),
        None,
    )


# --------------------------------------------------------------------------
# Exactly one event per committed command + create-vs-version selection
# --------------------------------------------------------------------------


def test_first_version_publishes_exactly_one_create_event(
    as_caller, vp, dsql, seeded, s3, ssm, publisher
) -> None:
    upload_id = intent_and_stage(as_caller, seeded, s3)
    resp = confirm(as_caller, seeded, upload_id)
    assert resp["statusCode"] == 201
    assert len(publisher.published) == 1
    env = publisher.published[0]
    assert env["type"] == "galaxy.project-management.DocumentCreateEvent"
    assert env["source"] == "urn:galaxy:project-management"
    assert env["subject"] == json.loads(resp["body"])["id"]
    # correlationid always populated.
    assert env["correlationid"]
    # The body carries the full document resource (metadata only).
    document = env["data"]["event"]["document"]
    assert document["id"] == env["subject"]
    assert document["version"] == 1


def test_second_version_publishes_version_event(
    as_caller, vp, dsql, seeded, s3, ssm, publisher
) -> None:
    upload_id = intent_and_stage(as_caller, seeded, s3)
    confirm(as_caller, seeded, upload_id, key="k-1")
    publisher.published.clear()
    upload_id2 = intent_and_stage(as_caller, seeded, s3)
    resp2 = confirm(as_caller, seeded, upload_id2, key="k-2")
    assert resp2["statusCode"] == 201
    assert len(publisher.published) == 1
    env = publisher.published[0]
    assert env["type"] == "galaxy.project-management.DocumentVersionCreateEvent"
    body = env["data"]["event"]["document"]
    assert body["version"] == 2
    assert body["id"] == env["subject"]


def test_note_create_publishes_exactly_one_event(
    as_caller, vp, dsql, seeded, publisher
) -> None:
    as_caller(PM)
    resp = notes.create_note_handler(
        make_api_event(
            method="POST",
            path=f"{BASE_PATH}/note",
            headers={"Idempotency-Key": "k-note"},
            body={"text": "a note", "customerProjectId": seeded["proj1"]},
        ),
        None,
    )
    assert resp["statusCode"] == 201
    assert len(publisher.published) == 1
    env = publisher.published[0]
    assert env["type"] == "galaxy.project-management.NoteCreateEvent"
    assert env["subject"] == json.loads(resp["body"])["id"]
    assert env["data"]["event"]["note"]["text"] == "a note"


def test_note_delete_publishes_exactly_one_event(
    as_caller, vp, dsql, seeded, publisher
) -> None:
    as_caller(PM)
    created = json.loads(
        notes.create_note_handler(
            make_api_event(
                method="POST",
                path=f"{BASE_PATH}/note",
                headers={"Idempotency-Key": "k-note"},
                body={"text": "a note", "customerProjectId": seeded["proj1"]},
            ),
            None,
        )["body"]
    )
    publisher.published.clear()
    resp = notes.delete_note_handler(
        make_api_event(method="DELETE", path=f"{BASE_PATH}/note/{created['id']}"), None
    )
    assert resp["statusCode"] == 204
    assert len(publisher.published) == 1
    env = publisher.published[0]
    assert env["type"] == "galaxy.project-management.NoteDeleteEvent"
    assert env["subject"] == created["id"]
    assert env["data"]["event"]["note"] == {"id": created["id"]}


# --------------------------------------------------------------------------
# orderid present iff order-tied
# --------------------------------------------------------------------------


def test_order_tied_document_carries_orderid(
    as_caller, vp, dsql, seeded, s3, ssm, publisher
) -> None:
    order_id = _order_id_for(seeded)
    as_caller(PM)
    resp = documents.create_document_upload_intent_handler(
        make_api_event(
            method="POST",
            path=f"{BASE_PATH}/document/uploadIntent",
            headers={"Idempotency-Key": "k-intent"},
            body={
                "name": "SOW-2027",
                "documentType": "sow",
                "customerProjectId": seeded["proj1"],
                "orderId": order_id,
                "mimeType": "application/pdf",
                "sizeBytes": 1024,
                "fileName": "sow.pdf",
            },
        ),
        None,
    )
    upload_id = json.loads(resp["body"])["uploadId"]
    key = f"project-documents-staging/{seeded['proj1']}/{upload_id}"
    s3.objects[key] = (b"%PDF", "application/pdf")
    confirm_resp = documents.create_document_handler(
        make_api_event(
            method="POST",
            path=f"{BASE_PATH}/document",
            headers={"Idempotency-Key": "k-confirm"},
            body={
                "uploadId": upload_id,
                "name": "SOW-2027",
                "documentType": "sow",
                "customerProjectId": seeded["proj1"],
                "orderId": order_id,
                "mimeType": "application/pdf",
                "sizeBytes": 1024,
                "fileName": "sow.pdf",
            },
        ),
        None,
    )
    assert confirm_resp["statusCode"] == 201
    env = publisher.published[0]
    assert env.get("orderid") == order_id


def test_project_scoped_document_has_no_orderid(
    as_caller, vp, dsql, seeded, s3, ssm, publisher
) -> None:
    upload_id = intent_and_stage(as_caller, seeded, s3)
    confirm(as_caller, seeded, upload_id)
    env = publisher.published[0]
    assert "orderid" not in env


def test_order_tied_note_carries_orderid(
    as_caller, vp, dsql, seeded, publisher
) -> None:
    order_id = _order_id_for(seeded)
    as_caller(PM)
    notes.create_note_handler(
        make_api_event(
            method="POST",
            path=f"{BASE_PATH}/note",
            headers={"Idempotency-Key": "k-note"},
            body={
                "text": "a note",
                "customerProjectId": seeded["proj1"],
                "orderId": order_id,
            },
        ),
        None,
    )
    env = publisher.published[0]
    assert env.get("orderid") == order_id


# --------------------------------------------------------------------------
# Zero events on every rejection path
# --------------------------------------------------------------------------


def test_intent_publishes_nothing(
    as_caller, vp, dsql, seeded, s3, ssm, publisher
) -> None:
    intent_and_stage(as_caller, seeded, s3)
    assert publisher.published == []


def test_rejected_confirm_publishes_nothing(
    as_caller, vp, dsql, seeded, s3, ssm, publisher
) -> None:
    as_caller(PM)
    # A confirm whose staging object is missing → 400 UploadNotFound, no event.
    resp = documents.create_document_handler(
        make_api_event(
            method="POST",
            path=f"{BASE_PATH}/document",
            headers={"Idempotency-Key": "k-x"},
            body={
                "uploadId": "9f8e7d6c-5b4a-3210-9876-543210fedcba",
                "name": "SOW-2027",
                "documentType": "sow",
                "customerProjectId": seeded["proj1"],
                "mimeType": "application/pdf",
                "sizeBytes": 1024,
                "fileName": "sow.pdf",
            },
        ),
        None,
    )
    assert resp["statusCode"] == 400
    assert publisher.published == []


def test_rejected_note_create_publishes_nothing(
    as_caller, vp, dsql, seeded, publisher
) -> None:
    as_caller(PM)
    resp = notes.create_note_handler(
        make_api_event(
            method="POST",
            path=f"{BASE_PATH}/note",
            headers={"Idempotency-Key": "k-x"},
            body={"text": "  ", "customerProjectId": seeded["proj1"]},
        ),
        None,
    )
    assert resp["statusCode"] == 400
    assert publisher.published == []


def test_non_author_note_delete_publishes_nothing(
    as_caller, vp, dsql, seeded, publisher
) -> None:
    from conftest import ORDER_OPERATIONS

    as_caller(PM)
    created = json.loads(
        notes.create_note_handler(
            make_api_event(
                method="POST",
                path=f"{BASE_PATH}/note",
                headers={"Idempotency-Key": "k-note"},
                body={"text": "a note", "customerProjectId": seeded["proj1"]},
            ),
            None,
        )["body"]
    )
    publisher.published.clear()
    as_caller(ORDER_OPERATIONS)
    resp = notes.delete_note_handler(
        make_api_event(method="DELETE", path=f"{BASE_PATH}/note/{created['id']}"), None
    )
    assert resp["statusCode"] == 403
    assert publisher.published == []


# --------------------------------------------------------------------------
# Payload hygiene — metadata only (no S3 URLs, no file bytes, no secrets)
# --------------------------------------------------------------------------


def test_event_payloads_carry_no_urls_keys_or_bytes(
    as_caller, vp, dsql, seeded, s3, ssm, publisher
) -> None:
    upload_id = intent_and_stage(as_caller, seeded, s3)
    confirm(as_caller, seeded, upload_id)
    as_caller(PM)
    notes.create_note_handler(
        make_api_event(
            method="POST",
            path=f"{BASE_PATH}/note",
            headers={"Idempotency-Key": "k-note"},
            body={"text": "a note", "customerProjectId": seeded["proj1"]},
        ),
        None,
    )
    leak = re.compile(r"https?://|X-Amz|s3_key|project-documents|%PDF", re.IGNORECASE)
    for env in publisher.published:
        payload = json.dumps(env["data"])
        assert not leak.search(payload), f"event payload leaks: {payload}"

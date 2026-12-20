"""Handler tests for the document upload legs (task 4.1 — design › Handlers):
``POST /document/uploadIntent`` and ``POST /document`` (confirm). The task's
verify pins: duplicate confirm returns the original 201 with one version,
``UploadNotFound``/``FileTooLarge``/``UnsupportedMimeType`` at both legs, and
the fake S3 receives **no presign call** when Cedar denies.
"""

from __future__ import annotations

import json
from typing import Any

import pytest
from conftest import PM
from galaxy_common.testing import make_api_event

from project_management import documents
from project_management.config import BASE_PATH


def intent_body(
    proj: str,
    *,
    name: str = "SOW-2027",
    doc_type: str = "sow",
    mime: str = "application/pdf",
    size: int = 1024,
    site: str | None = None,
    order: str | None = None,
    file_name: str = "sow.pdf",
) -> dict[str, Any]:
    body: dict[str, Any] = {
        "name": name,
        "documentType": doc_type,
        "customerProjectId": proj,
        "mimeType": mime,
        "sizeBytes": size,
        "fileName": file_name,
    }
    if site is not None:
        body["siteId"] = site
    if order is not None:
        body["orderId"] = order
    return body


def confirm_body(
    proj: str,
    upload_id: str,
    *,
    name: str = "SOW-2027",
    doc_type: str = "sow",
    mime: str = "application/pdf",
    size: int = 1024,
    site: str | None = None,
    order: str | None = None,
    file_name: str = "sow.pdf",
) -> dict[str, Any]:
    body: dict[str, Any] = {
        "uploadId": upload_id,
        "name": name,
        "documentType": doc_type,
        "customerProjectId": proj,
        "mimeType": mime,
        "sizeBytes": size,
        "fileName": file_name,
    }
    if site is not None:
        body["siteId"] = site
    if order is not None:
        body["orderId"] = order
    return body


def call_intent(body: dict[str, Any], *, key: str = "k-intent") -> dict[str, Any]:
    event = make_api_event(
        method="POST",
        path=f"{BASE_PATH}/document/uploadIntent",
        headers={"Idempotency-Key": key},
        body=body,
    )
    return documents.create_document_upload_intent_handler(event, None)


def call_confirm(body: dict[str, Any], *, key: str = "k-confirm") -> dict[str, Any]:
    event = make_api_event(
        method="POST",
        path=f"{BASE_PATH}/document",
        headers={"Idempotency-Key": key},
        body=body,
    )
    return documents.create_document_handler(event, None)


def stage(s3: Any, proj: str, upload_id: str, *, body: bytes, mime: str) -> str:
    key = f"project-documents-staging/{proj}/{upload_id}"
    s3.objects[key] = (body, mime)
    return key


def do_intent(as_caller: Any, seeded: dict, s3: Any, **kwargs: Any) -> dict[str, Any]:
    as_caller(PM)
    resp = call_intent(intent_body(seeded["proj1"], **kwargs))
    assert resp["statusCode"] == 200, resp
    return json.loads(resp["body"])


# --------------------------------------------------------------------------
# Intent leg — happy path + rejections
# --------------------------------------------------------------------------


def test_intent_returns_presigned_put_and_publishes_nothing(
    as_caller, vp, dsql, seeded, s3, ssm, publisher
) -> None:
    result = do_intent(as_caller, seeded, s3)
    assert result["uploadMethod"] == "PUT"
    assert result["uploadId"]
    assert "uploadUrl" in result
    # Exactly one presigned PUT to the server-generated staging key.
    put_keys = s3.presign_keys("put_object")
    assert len(put_keys) == 1
    assert (
        put_keys[0]
        == f"project-documents-staging/{seeded['proj1']}/{result['uploadId']}"
    )
    # An intent stores nothing — no event.
    assert publisher.published == []


def test_intent_oversized_file_is_400_file_too_large(
    as_caller, vp, dsql, seeded, s3, ssm
) -> None:
    as_caller(PM)
    resp = call_intent(intent_body(seeded["proj1"], size=30 * 1024 * 1024))
    assert resp["statusCode"] == 400
    body = json.loads(resp["body"])
    assert body["reason"] == "FileTooLarge"
    assert body["code"] == "400"
    # Nothing touched in S3 (no presign issued).
    assert s3.presigns == []


def test_intent_disallowed_mime_is_400_unsupported(
    as_caller, vp, dsql, seeded, s3, ssm
) -> None:
    as_caller(PM)
    resp = call_intent(intent_body(seeded["proj1"], mime="application/x-msdownload"))
    assert resp["statusCode"] == 400
    assert json.loads(resp["body"])["reason"] == "UnsupportedMimeType"
    assert s3.presigns == []


def test_intent_unknown_type_is_400(as_caller, vp, dsql, seeded, s3, ssm) -> None:
    as_caller(PM)
    resp = call_intent(intent_body(seeded["proj1"], doc_type="invoice"))
    assert resp["statusCode"] == 400
    assert json.loads(resp["body"])["reason"] == "UnknownDocumentType"
    assert s3.presigns == []


def test_intent_site_of_another_project_is_400(
    as_caller, vp, dsql, seeded, s3, ssm
) -> None:
    as_caller(PM)
    # site-x belongs to proj-2, not proj-1.
    resp = call_intent(intent_body(seeded["proj1"], site=seeded["site_x"]))
    assert resp["statusCode"] == 400
    assert json.loads(resp["body"])["reason"] == "ScopeTargetNotInProject"
    assert s3.presigns == []


def test_intent_secret_pattern_name_is_400(
    as_caller, vp, dsql, seeded, s3, ssm, publisher
) -> None:
    """Board m-2245 (decision (b)): a secret-pattern document name is refused
    at intent too — the same clean 400 ``SecretPatternContent``, before any
    DB/Cedar/S3 call (no presigned URL is issued)."""
    as_caller(PM)
    resp = call_intent(
        intent_body(seeded["proj1"], name="token: abcdef123456"), key="k-secret-i"
    )
    assert resp["statusCode"] == 400, resp
    body = json.loads(resp["body"])
    assert body["reason"] == "SecretPatternContent"
    assert body["code"] == "400"
    assert "name" in body["message"]
    # The offending value never rides the error body.
    assert "abcdef123456" not in resp["body"]
    assert publisher.published == []
    # No presigned URL was issued (the guard runs before any S3 call).
    assert s3.presigns == []


def test_intent_cedar_denial_issues_no_presign(
    as_caller, vp, dsql, seeded, s3, ssm
) -> None:
    # The PM is assigned to c-1 only; proj-2 belongs to c-2 (unassigned) →
    # manageProjectData denies → 403 and **no presign call** (fail closed).
    as_caller(PM)
    resp = call_intent(intent_body(seeded["proj2"]))
    assert resp["statusCode"] == 403
    assert s3.presigns == []


def test_intent_unauthenticated_is_401(
    monkeypatch: pytest.MonkeyPatch, vp, dsql, seeded, s3, ssm
) -> None:
    # The real ``authenticate`` raises a TMF 401 for a missing/invalid token —
    # simulate it (the handler factory maps it before any work).
    from galaxy_common.tmf import TmfApiError, TmfErrorKind

    def raise_unauthenticated(event: Any, config: Any) -> Any:
        raise TmfApiError(TmfErrorKind.AUTHENTICATION)

    monkeypatch.setattr("galaxy_common.handler.authenticate", raise_unauthenticated)
    resp = call_intent(intent_body(seeded["proj1"]))
    assert resp["statusCode"] == 401
    assert s3.presigns == []


def test_intent_duplicate_key_returns_the_same_offer(
    as_caller, vp, dsql, seeded, s3, ssm
) -> None:
    as_caller(PM)
    first = call_intent(intent_body(seeded["proj1"]), key="k-dup")
    second = call_intent(intent_body(seeded["proj1"]), key="k-dup")
    assert first["statusCode"] == second["statusCode"] == 200
    assert (
        json.loads(first["body"])["uploadId"] == json.loads(second["body"])["uploadId"]
    )
    # The replay did not issue a second presign.
    assert len(s3.presign_keys("put_object")) == 1


# --------------------------------------------------------------------------
# Confirm leg — happy path + versioning + rejections
# --------------------------------------------------------------------------


def test_confirm_attaches_version_1_and_publishes_create_event(
    as_caller, vp, dsql, seeded, s3, ssm, publisher
) -> None:
    as_caller(PM)
    offer = do_intent(as_caller, seeded, s3)
    upload_id = offer["uploadId"]
    stage(
        s3, seeded["proj1"], upload_id, body=b"%PDF-1.4 content", mime="application/pdf"
    )

    resp = call_confirm(confirm_body(seeded["proj1"], upload_id))
    assert resp["statusCode"] == 201, resp
    body = json.loads(resp["body"])
    assert body["version"] == 1
    assert body["documentType"] == "sow"
    assert body["name"] == "SOW-2027"
    assert body["customerProjectId"] == seeded["proj1"]
    assert body["relatedParty"] == [{"id": PM.subject, "role": "author"}]
    assert "Location" in resp["headers"] or "location" in resp["headers"]
    # Exactly one DocumentCreateEvent (version 1).
    types = [env["type"] for env in publisher.published]
    assert types == ["galaxy.project-management.DocumentCreateEvent"]
    # The staging object was copied to the final key and best-effort deleted.
    final_key = f"project-documents/{seeded['proj1']}/{body['id']}/v1"
    assert final_key in s3.objects
    assert any(body["id"] in k for k in s3.deletes) or s3.deletes


def test_confirm_second_version_publishes_version_event(
    as_caller, vp, dsql, seeded, s3, ssm, publisher
) -> None:
    as_caller(PM)
    offer = do_intent(as_caller, seeded, s3)
    upload_id = offer["uploadId"]
    stage(s3, seeded["proj1"], upload_id, body=b"%PDF-1.4 v1", mime="application/pdf")
    first = call_confirm(
        confirm_body(seeded["proj1"], upload_id, file_name="sow-v1.pdf")
    )
    assert first["statusCode"] == 201
    assert json.loads(first["body"])["version"] == 1

    # A second upload of the same name+type+scope → version 2 of the same doc.
    offer2 = do_intent(as_caller, seeded, s3)
    upload_id2 = offer2["uploadId"]
    stage(s3, seeded["proj1"], upload_id2, body=b"%PDF-1.4 v2", mime="application/pdf")
    second = call_confirm(
        confirm_body(seeded["proj1"], upload_id2, file_name="sow-v2.pdf"), key="k-2"
    )
    assert second["statusCode"] == 201
    body = json.loads(second["body"])
    assert body["version"] == 2
    assert body["id"] == json.loads(first["body"])["id"]  # the same document
    types = [env["type"] for env in publisher.published]
    assert types == [
        "galaxy.project-management.DocumentCreateEvent",
        "galaxy.project-management.DocumentVersionCreateEvent",
    ]


def test_confirm_duplicate_key_returns_original_with_one_version(
    as_caller, vp, dsql, seeded, s3, ssm, publisher
) -> None:
    as_caller(PM)
    offer = do_intent(as_caller, seeded, s3)
    upload_id = offer["uploadId"]
    stage(s3, seeded["proj1"], upload_id, body=b"%PDF-1.4", mime="application/pdf")

    first = call_confirm(confirm_body(seeded["proj1"], upload_id), key="k-same")
    assert first["statusCode"] == 201
    # The staging object is gone after the first confirm; the replay must NOT
    # re-run (it returns the stored original) — no second version.
    second = call_confirm(confirm_body(seeded["proj1"], upload_id), key="k-same")
    assert second["statusCode"] == 201
    assert json.loads(first["body"]) == json.loads(second["body"])
    # Exactly one DocumentCreateEvent.
    assert len(publisher.published) == 1


def test_confirm_missing_staging_is_400_upload_not_found(
    as_caller, vp, dsql, seeded, s3, ssm
) -> None:
    as_caller(PM)
    offer = do_intent(as_caller, seeded, s3)
    # Do NOT stage the object — the HEAD finds nothing.
    resp = call_confirm(confirm_body(seeded["proj1"], offer["uploadId"]))
    assert resp["statusCode"] == 400
    assert json.loads(resp["body"])["reason"] == "UploadNotFound"


def test_confirm_oversized_stored_object_is_400(
    as_caller, vp, dsql, seeded, s3, ssm
) -> None:
    as_caller(PM)
    # The policy max is 25 MB; stage an object larger than that (the declared
    # size lies — the stored size wins).
    offer = do_intent(as_caller, seeded, s3, size=1024)
    upload_id = offer["uploadId"]
    big = b"x" * (26 * 1024 * 1024)
    stage(s3, seeded["proj1"], upload_id, body=big, mime="application/pdf")
    resp = call_confirm(confirm_body(seeded["proj1"], upload_id, size=1024))
    assert resp["statusCode"] == 400
    assert json.loads(resp["body"])["reason"] == "FileTooLarge"


def test_confirm_disallowed_stored_mime_is_400(
    as_caller, vp, dsql, seeded, s3, ssm
) -> None:
    as_caller(PM)
    offer = do_intent(as_caller, seeded, s3)
    upload_id = offer["uploadId"]
    # Stage with a disallowed stored type (the declared type is allowed, but
    # the stored type wins and is not on the allow-list).
    stage(s3, seeded["proj1"], upload_id, body=b"MZ", mime="application/x-msdownload")
    resp = call_confirm(confirm_body(seeded["proj1"], upload_id))
    assert resp["statusCode"] == 400
    assert json.loads(resp["body"])["reason"] == "UnsupportedMimeType"


def test_confirm_declared_stored_mismatch_is_400(
    as_caller, vp, dsql, seeded, s3, ssm
) -> None:
    as_caller(PM)
    offer = do_intent(as_caller, seeded, s3)
    upload_id = offer["uploadId"]
    # Both types are allowed, but they disagree → InvalidInput (defense in
    # depth; the pinned Content-Type makes this near-impossible).
    stage(s3, seeded["proj1"], upload_id, body=b"x", mime="image/png")
    resp = call_confirm(
        confirm_body(seeded["proj1"], upload_id, mime="application/pdf")
    )
    assert resp["statusCode"] == 400
    assert json.loads(resp["body"])["reason"] == "InvalidInput"


def test_confirm_secret_pattern_name_is_400(
    as_caller, vp, dsql, seeded, s3, ssm, publisher
) -> None:
    """Board m-2245 (decision (b)): a secret-pattern document name at confirm
    is a clean 400 ``SecretPatternContent`` — the outbox guard fires inside
    the transaction (which rolls back: no header/version stored, no outbox
    row), the message names the offending field only and never echoes the
    value, and nothing is published."""
    as_caller(PM)
    offer = do_intent(as_caller, seeded, s3)
    upload_id = offer["uploadId"]
    stage(s3, seeded["proj1"], upload_id, body=b"%PDF-1.4", mime="application/pdf")
    resp = call_confirm(
        confirm_body(seeded["proj1"], upload_id, name="password: hunter21234"),
        key="k-secret-c",
    )
    assert resp["statusCode"] == 400, resp
    body = json.loads(resp["body"])
    assert body["reason"] == "SecretPatternContent"
    assert body["code"] == "400"
    assert "name" in body["message"]
    # The offending value never rides the error body.
    assert "hunter21234" not in resp["body"]
    # Nothing published, nothing stored (the transaction rolled back).
    assert publisher.published == []
    listed = documents.list_document_handler(
        make_api_event(
            method="GET",
            path=f"{BASE_PATH}/document",
            query_string=f"customerProjectId={seeded['proj1']}",
        ),
        None,
    )
    assert json.loads(listed["body"]) == []


def test_confirm_cedar_denial_makes_no_s3_call(
    as_caller, vp, dsql, seeded, s3, ssm
) -> None:
    as_caller(PM)
    resp = call_confirm(
        confirm_body(seeded["proj2"], "9f8e7d6c-5b4a-3210-9876-543210fedcba")
    )
    assert resp["statusCode"] == 403
    # Cedar precedes any S3 call — no HEAD, no presign, no copy.
    assert s3.head_calls == []
    assert s3.presigns == []
    assert s3.copies == []


def test_confirm_unauthenticated_is_401(
    monkeypatch: pytest.MonkeyPatch, vp, dsql, seeded, s3, ssm
) -> None:
    from galaxy_common.tmf import TmfApiError, TmfErrorKind

    def raise_unauthenticated(event: Any, config: Any) -> Any:
        raise TmfApiError(TmfErrorKind.AUTHENTICATION)

    monkeypatch.setattr("galaxy_common.handler.authenticate", raise_unauthenticated)
    resp = call_confirm(
        confirm_body(seeded["proj1"], "9f8e7d6c-5b4a-3210-9876-543210fedcba")
    )
    assert resp["statusCode"] == 401

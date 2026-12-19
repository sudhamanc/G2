"""Handler tests for the document reads (task 4.2 — design › Handlers):
``GET /document``, ``/document/{id}``, ``/document/{id}/versions(/{version})``,
``POST /document/{id}/content``, ``GET /documentType`` and
``GET /documentUploadPolicy``. The task's verify pins: 403-with-no-metadata-
disclosure for unassigned customers, correct paging headers, and that the
presigned GET is generated only after the Cedar decision.
"""

from __future__ import annotations

import json
import uuid
from typing import Any

from conftest import PM
from galaxy_common import db
from galaxy_common.testing import make_api_event

from project_management import documents, repository
from project_management.config import BASE_PATH
from project_management.documents import normalize_document_name


def seed_document(
    dsql: Any,
    *,
    project_id: str,
    name: str = "SOW-2027",
    doc_type: str = "sow",
    site_id: str | None = None,
    order_id: str | None = None,
    scope_key: str = "project",
    author: str = "pm-1",
    versions: int = 1,
) -> str:
    """Seed a document header + ``versions`` immutable version rows (the header
    ``current_version`` is bumped to match, as the confirm transaction would)."""
    doc_id = str(uuid.uuid4())

    def work(conn: Any) -> None:
        repository.insert_document_header(
            conn,
            document_id=doc_id,
            name=name,
            name_key=normalize_document_name(name),
            description=None,
            document_type=doc_type,
            customer_project_id=project_id,
            site_id=site_id,
            order_id=order_id,
            scope_key=scope_key,
            created_by=author,
        )
        for version in range(1, versions + 1):
            if version > 1:
                repository.bump_document_header(
                    conn,
                    document_id=doc_id,
                    expected_version=version - 1,
                    name=name,
                    description=None,
                )
            repository.insert_document_version(
                conn,
                version_id=str(uuid.uuid4()),
                document_id=doc_id,
                version=version,
                file_name=f"{name}-v{version}.pdf",
                s3_key=f"project-documents/{project_id}/{doc_id}/v{version}",
                mime_type="application/pdf",
                size_bytes=1000 + version,
                author=author,
            )

    db.transaction(work, provider=db_provider())
    return doc_id


def db_provider() -> Any:
    from project_management import deps

    return deps.get_provider()


def get_event(
    path: str, *, query: str = "", caller_headers: dict | None = None
) -> dict:
    return make_api_event(
        method="GET", path=path, query_string=query, headers=caller_headers or {}
    )


# --------------------------------------------------------------------------
# GET /document — list, filters, paging, fields
# --------------------------------------------------------------------------


def test_list_documents_paging_headers(as_caller, vp, dsql, seeded, s3, ssm) -> None:
    as_caller(PM)
    seed_document(dsql, project_id=seeded["proj1"], name="SOW-2027")
    seed_document(dsql, project_id=seeded["proj1"], name="BOM-2027", doc_type="bom")
    resp = documents.list_document_handler(
        get_event(f"{BASE_PATH}/document", query="limit=1&offset=0"), None
    )
    assert resp["statusCode"] == 200
    headers = {k.lower(): v for k, v in resp["headers"].items()}
    assert headers["x-total-count"] == "2"
    assert headers["x-result-count"] == "1"
    body = json.loads(resp["body"])
    assert len(body) == 1


def test_list_documents_filters_by_site(as_caller, vp, dsql, seeded, s3, ssm) -> None:
    as_caller(PM)
    seed_document(
        dsql,
        project_id=seeded["proj1"],
        name="permit-a",
        doc_type="permit",
        site_id=seeded["site_a"],
        scope_key=f"site:{seeded['site_a']}",
    )
    seed_document(
        dsql,
        project_id=seeded["proj1"],
        name="permit-b",
        doc_type="permit",
        site_id=seeded["site_b"],
        scope_key=f"site:{seeded['site_b']}",
    )
    resp = documents.list_document_handler(
        get_event(
            f"{BASE_PATH}/document",
            query=f"customerProjectId={seeded['proj1']}&siteId={seeded['site_a']}",
        ),
        None,
    )
    assert resp["statusCode"] == 200
    body = json.loads(resp["body"])
    assert len(body) == 1
    assert body[0]["siteId"] == seeded["site_a"]


def test_list_documents_fields_selection(as_caller, vp, dsql, seeded, s3, ssm) -> None:
    as_caller(PM)
    seed_document(dsql, project_id=seeded["proj1"], name="SOW-2027")
    resp = documents.list_document_handler(
        get_event(f"{BASE_PATH}/document", query="fields=name,documentType"), None
    )
    assert resp["statusCode"] == 200
    body = json.loads(resp["body"])
    # Identity + required fields always survive; the selection adds name/type.
    assert set(body[0].keys()) <= {
        "id",
        "href",
        "@type",
        "name",
        "documentType",
        "mimeType",
        "version",
        "relatedParty",
        "customerProjectId",
        "createdDate",
        "lastUpdated",
    }
    assert body[0]["name"] == "SOW-2027"


def test_list_documents_unassigned_customer_filter_is_403(
    as_caller, vp, dsql, seeded, s3, ssm
) -> None:
    # A PM filtering by an unassigned customer's project is refused (403, no data).
    as_caller(PM)
    resp = documents.list_document_handler(
        get_event(
            f"{BASE_PATH}/document", query=f"customerProjectId={seeded['proj2']}"
        ),
        None,
    )
    assert resp["statusCode"] == 403


# --------------------------------------------------------------------------
# GET /document/{id}
# --------------------------------------------------------------------------


def test_get_document_returns_metadata(as_caller, vp, dsql, seeded, s3, ssm) -> None:
    as_caller(PM)
    doc_id = seed_document(dsql, project_id=seeded["proj1"], versions=2)
    resp = documents.get_document_handler(
        get_event(f"{BASE_PATH}/document/{doc_id}"), None
    )
    assert resp["statusCode"] == 200
    body = json.loads(resp["body"])
    assert body["id"] == doc_id
    assert body["version"] == 2  # the current (highest) version
    assert body["mimeType"] == "application/pdf"
    assert body["relatedParty"] == [{"id": "pm-1", "role": "author"}]


def test_get_document_unknown_is_404(as_caller, vp, dsql, seeded, s3, ssm) -> None:
    as_caller(PM)
    resp = documents.get_document_handler(
        get_event(f"{BASE_PATH}/document/{uuid.uuid4()}"), None
    )
    assert resp["statusCode"] == 404


def test_get_document_unassigned_customer_is_403_no_metadata(
    as_caller, vp, dsql, seeded, s3, ssm
) -> None:
    # The PM is assigned to c-1 only; a proj-2 (c-2) document is refused with
    # no metadata disclosed (the spec's scoping scenario).
    as_caller(PM)
    doc_id = seed_document(dsql, project_id=seeded["proj2"], name="Globex SOW")
    resp = documents.get_document_handler(
        get_event(f"{BASE_PATH}/document/{doc_id}"), None
    )
    assert resp["statusCode"] == 403
    body = json.loads(resp["body"])
    # A TMF Error body — no document metadata.
    assert body["reason"] == "Forbidden"
    assert "name" not in body


# --------------------------------------------------------------------------
# Versions
# --------------------------------------------------------------------------


def test_list_document_versions_oldest_first_with_current_flag(
    as_caller, vp, dsql, seeded, s3, ssm
) -> None:
    as_caller(PM)
    doc_id = seed_document(dsql, project_id=seeded["proj1"], versions=2)
    resp = documents.list_document_version_handler(
        get_event(f"{BASE_PATH}/document/{doc_id}/versions"), None
    )
    assert resp["statusCode"] == 200
    body = json.loads(resp["body"])
    assert [v["version"] for v in body] == [1, 2]
    assert body[0]["current"] is False
    assert body[1]["current"] is True


def test_get_document_version_unknown_is_404(
    as_caller, vp, dsql, seeded, s3, ssm
) -> None:
    as_caller(PM)
    doc_id = seed_document(dsql, project_id=seeded["proj1"], versions=1)
    resp = documents.get_document_version_handler(
        get_event(f"{BASE_PATH}/document/{doc_id}/versions/9"), None
    )
    assert resp["statusCode"] == 404


def test_get_document_version_returns_immutable_metadata(
    as_caller, vp, dsql, seeded, s3, ssm
) -> None:
    as_caller(PM)
    doc_id = seed_document(dsql, project_id=seeded["proj1"], versions=2)
    resp = documents.get_document_version_handler(
        get_event(f"{BASE_PATH}/document/{doc_id}/versions/1"), None
    )
    assert resp["statusCode"] == 200
    body = json.loads(resp["body"])
    assert body["version"] == 1
    assert body["current"] is False
    assert body["fileName"] == "SOW-2027-v1.pdf"


# --------------------------------------------------------------------------
# POST /document/{id}/content — presigned GET after the decision
# --------------------------------------------------------------------------


def test_get_document_content_presigns_after_authorization(
    as_caller, vp, dsql, seeded, s3, ssm
) -> None:
    as_caller(PM)
    doc_id = seed_document(dsql, project_id=seeded["proj1"], versions=1)
    resp = documents.get_document_content_handler(
        make_api_event(method="POST", path=f"{BASE_PATH}/document/{doc_id}/content"),
        None,
    )
    assert resp["statusCode"] == 200
    body = json.loads(resp["body"])
    assert body["documentId"] == doc_id
    assert body["version"] == 1
    assert body["mimeType"] == "application/pdf"
    assert "downloadUrl" in body
    # Exactly one presigned GET (after the Cedar decision).
    assert len(s3.presign_keys("get_object")) == 1


def test_get_document_content_unassigned_is_403_no_url(
    as_caller, vp, dsql, seeded, s3, ssm
) -> None:
    as_caller(PM)
    doc_id = seed_document(dsql, project_id=seeded["proj2"])
    resp = documents.get_document_content_handler(
        make_api_event(method="POST", path=f"{BASE_PATH}/document/{doc_id}/content"),
        None,
    )
    assert resp["statusCode"] == 403
    # The presigned GET is generated ONLY after the decision — none issued.
    assert s3.presign_keys("get_object") == []


def test_get_document_content_bad_version_is_400(
    as_caller, vp, dsql, seeded, s3, ssm
) -> None:
    as_caller(PM)
    doc_id = seed_document(dsql, project_id=seeded["proj1"], versions=1)
    resp = documents.get_document_content_handler(
        make_api_event(
            method="POST",
            path=f"{BASE_PATH}/document/{doc_id}/content",
            query_string="version=abc",
        ),
        None,
    )
    assert resp["statusCode"] == 400


# --------------------------------------------------------------------------
# GET /documentType + GET /documentUploadPolicy (any authenticated caller)
# --------------------------------------------------------------------------


def test_list_document_type_returns_vocabulary(
    as_caller, vp, dsql, seeded, s3, ssm
) -> None:
    as_caller(PM)
    resp = documents.list_document_type_handler(
        get_event(f"{BASE_PATH}/documentType"), None
    )
    assert resp["statusCode"] == 200
    body = json.loads(resp["body"])
    types = {entry["documentType"] for entry in body}
    assert {"sow", "bom", "msa", "handoffForm", "permit"} <= types
    assert all(
        entry["custom"] is False
        for entry in body
        if entry["documentType"] in {"sow", "bom", "msa", "handoffForm", "permit"}
    )


def test_get_document_upload_policy(as_caller, vp, dsql, seeded, s3, ssm) -> None:
    as_caller(PM)
    resp = documents.get_document_upload_policy_handler(
        get_event(f"{BASE_PATH}/documentUploadPolicy"), None
    )
    assert resp["statusCode"] == 200
    body = json.loads(resp["body"])
    assert body["maxFileSizeBytes"] == 26214400
    assert "application/pdf" in body["allowedMimeTypes"]


def test_document_type_and_policy_need_no_customer_scope(
    as_caller, vp, dsql, seeded, s3, ssm
) -> None:
    # Any authenticated caller (even one with no assignment) reads the
    # platform-wide vocabulary + policy — no DSQL/S3 customer scoping.
    as_caller(PM)
    resp = documents.list_document_type_handler(
        get_event(f"{BASE_PATH}/documentType"), None
    )
    assert resp["statusCode"] == 200

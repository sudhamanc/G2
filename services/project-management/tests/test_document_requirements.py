"""Handler tests for the requirement-config + status routes (task 4.3 — design
› Handlers): ``GET/POST /documentRequirement``, ``DELETE
/documentRequirement/{id}`` and ``GET /documentRequirementStatus``. The task's
verify pins: the admin-only gate, the 409 duplicate path, and the status
response shape byte-for-byte against the contract schema (no ``id``/``href``).
"""

from __future__ import annotations

import json
import uuid
from typing import Any

from conftest import ADMIN, PM
from galaxy_common import db
from galaxy_common.testing import make_api_event

from project_management import documents, repository
from project_management.config import BASE_PATH
from project_management.documents import normalize_document_name


def seed_document(
    dsql: Any,
    *,
    project_id: str,
    name: str,
    doc_type: str,
    scope_key: str = "project",
    site_id: str | None = None,
) -> str:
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
            order_id=None,
            scope_key=scope_key,
            created_by="pm-1",
        )
        repository.insert_document_version(
            conn,
            version_id=str(uuid.uuid4()),
            document_id=doc_id,
            version=1,
            file_name=f"{name}.pdf",
            s3_key=f"project-documents/{project_id}/{doc_id}/v1",
            mime_type="application/pdf",
            size_bytes=100,
            author="pm-1",
        )

    db.transaction(work, provider=db_provider())
    return doc_id


def db_provider() -> Any:
    from project_management import deps

    return deps.get_provider()


def _seed_req(dsql: Any, *, spec_ref: str, doc_type: str, enabled: bool = True) -> str:
    req_id = str(uuid.uuid4())

    def work(conn: Any) -> None:
        repository.insert_document_requirement(
            conn,
            requirement_id=req_id,
            product_specification_ref=spec_ref,
            document_type=doc_type,
            enabled=enabled,
        )

    db.transaction(work, provider=db_provider())
    return req_id


def get(path: str, *, query: str = "") -> dict:
    return make_api_event(method="GET", path=path, query_string=query)


# --------------------------------------------------------------------------
# Requirement config — admin-only gate
# --------------------------------------------------------------------------


def test_list_requirements_scoped_pm_is_403(as_caller, vp, dsql, seeded) -> None:
    as_caller(PM)
    resp = documents.list_document_requirement_handler(
        get(f"{BASE_PATH}/documentRequirement"), None
    )
    assert resp["statusCode"] == 403


def test_list_requirements_admin_ok(as_caller, vp, dsql, seeded) -> None:
    as_caller(ADMIN)
    _seed_req(dsql, spec_ref="ps-1", doc_type="sow")
    resp = documents.list_document_requirement_handler(
        get(f"{BASE_PATH}/documentRequirement"), None
    )
    assert resp["statusCode"] == 200
    body = json.loads(resp["body"])
    assert len(body) == 1
    assert body[0]["productSpecificationRef"] == "ps-1"
    assert body[0]["documentType"] == "sow"
    assert body[0]["enabled"] is True


def test_create_requirement_scoped_pm_is_403(as_caller, vp, dsql, seeded) -> None:
    as_caller(PM)
    resp = documents.create_document_requirement_handler(
        make_api_event(
            method="POST",
            path=f"{BASE_PATH}/documentRequirement",
            headers={"Idempotency-Key": "k-req"},
            body={"productSpecificationRef": "ps-1", "documentType": "sow"},
        ),
        None,
    )
    assert resp["statusCode"] == 403


def test_create_requirement_unknown_type_is_400(
    as_caller, vp, dsql, seeded, ssm
) -> None:
    as_caller(ADMIN)
    resp = documents.create_document_requirement_handler(
        make_api_event(
            method="POST",
            path=f"{BASE_PATH}/documentRequirement",
            headers={"Idempotency-Key": "k-req"},
            body={"productSpecificationRef": "ps-1", "documentType": "invoice"},
        ),
        None,
    )
    assert resp["statusCode"] == 400
    assert json.loads(resp["body"])["reason"] == "UnknownDocumentType"


def test_create_requirement_duplicate_is_409(as_caller, vp, dsql, seeded, ssm) -> None:
    as_caller(ADMIN)
    _seed_req(dsql, spec_ref="ps-1", doc_type="sow")
    resp = documents.create_document_requirement_handler(
        make_api_event(
            method="POST",
            path=f"{BASE_PATH}/documentRequirement",
            headers={"Idempotency-Key": "k-dup"},
            body={"productSpecificationRef": "ps-1", "documentType": "sow"},
        ),
        None,
    )
    assert resp["statusCode"] == 409
    assert json.loads(resp["body"])["reason"] == "StateConflict"


def test_create_requirement_success(as_caller, vp, dsql, seeded, ssm) -> None:
    as_caller(ADMIN)
    resp = documents.create_document_requirement_handler(
        make_api_event(
            method="POST",
            path=f"{BASE_PATH}/documentRequirement",
            headers={"Idempotency-Key": "k-ok"},
            body={"productSpecificationRef": "ps-1", "documentType": "msa"},
        ),
        None,
    )
    assert resp["statusCode"] == 201
    body = json.loads(resp["body"])
    assert body["productSpecificationRef"] == "ps-1"
    assert body["documentType"] == "msa"
    assert "location" in {k.lower() for k in resp["headers"]}


def test_delete_requirement_unknown_is_404(as_caller, vp, dsql, seeded) -> None:
    as_caller(ADMIN)
    resp = documents.delete_document_requirement_handler(
        make_api_event(
            method="DELETE", path=f"{BASE_PATH}/documentRequirement/{uuid.uuid4()}"
        ),
        None,
    )
    assert resp["statusCode"] == 404


def test_delete_requirement_success(as_caller, vp, dsql, seeded) -> None:
    as_caller(ADMIN)
    req_id = _seed_req(dsql, spec_ref="ps-1", doc_type="sow")
    resp = documents.delete_document_requirement_handler(
        make_api_event(
            method="DELETE", path=f"{BASE_PATH}/documentRequirement/{req_id}"
        ),
        None,
    )
    assert resp["statusCode"] == 204


# --------------------------------------------------------------------------
# documentRequirementStatus — the computed gate
# --------------------------------------------------------------------------


def _order_with_spec(order_id: str, spec_id: str) -> dict[str, Any]:
    return {
        "id": order_id,
        "productOrderItem": [
            {"product": {"productSpecification": {"id": spec_id}}},
        ],
    }


def test_status_shape_has_no_id_or_href(
    as_caller, vp, dsql, seeded, order_client
) -> None:
    as_caller(PM)
    order_client.orders[seeded["order1"]] = _order_with_spec(seeded["order1"], "ps-1")
    _seed_req(dsql, spec_ref="ps-1", doc_type="sow")
    resp = documents.get_document_requirement_status_handler(
        get(
            f"{BASE_PATH}/documentRequirementStatus",
            query=f"customerProjectId={seeded['proj1']}",
        ),
        None,
    )
    assert resp["statusCode"] == 200
    body = json.loads(resp["body"])
    # The computed query result carries no id/href (the jeopardySummary precedent).
    assert "id" not in body
    assert "href" not in body
    assert body["customerProjectId"] == seeded["proj1"]
    assert "siteId" not in body  # omitted for project queries
    assert body["satisfied"] is False  # sow missing
    assert body["checkedAt"]
    assert len(body["items"]) == 1
    item = body["items"][0]
    assert set(item.keys()) == {
        "documentType",
        "satisfied",
        "satisfiedBy",
        "requiredByProductSpecifications",
    }
    assert item["documentType"] == "sow"
    assert item["satisfied"] is False
    assert item["satisfiedBy"] is None
    assert item["requiredByProductSpecifications"] == ["ps-1"]


def test_status_satisfied_when_document_attached(
    as_caller, vp, dsql, seeded, order_client, s3, ssm
) -> None:
    as_caller(PM)
    order_client.orders[seeded["order1"]] = _order_with_spec(seeded["order1"], "ps-1")
    _seed_req(dsql, spec_ref="ps-1", doc_type="sow")
    seed_document(dsql, project_id=seeded["proj1"], name="SOW-2027", doc_type="sow")
    resp = documents.get_document_requirement_status_handler(
        get(
            f"{BASE_PATH}/documentRequirementStatus",
            query=f"customerProjectId={seeded['proj1']}",
        ),
        None,
    )
    body = json.loads(resp["body"])
    assert body["satisfied"] is True
    item = body["items"][0]
    assert item["satisfied"] is True
    assert item["satisfiedBy"] is not None
    assert item["satisfiedBy"]["version"] == 1


def test_status_outage_is_503_never_computed(
    as_caller, vp, dsql, seeded, order_client
) -> None:
    # The product-ordering read-forward fails → 503 UpstreamUnavailable; the
    # status is NEVER computed (never an empty/false-satisfied gate).
    as_caller(PM)
    order_client.fail_with = RuntimeError("product-ordering down")
    resp = documents.get_document_requirement_status_handler(
        get(
            f"{BASE_PATH}/documentRequirementStatus",
            query=f"customerProjectId={seeded['proj1']}",
        ),
        None,
    )
    assert resp["statusCode"] == 503
    body = json.loads(resp["body"])
    assert body["reason"] == "UpstreamUnavailable"
    assert "satisfied" not in body


def test_status_excludes_cancelled_orders(
    as_caller, vp, dsql, seeded, order_client
) -> None:
    # order2 is cancelled — its spec (ps-2) must NOT contribute required types.
    as_caller(PM)
    order_client.orders[seeded["order1"]] = _order_with_spec(seeded["order1"], "ps-1")
    order_client.orders[seeded["order2"]] = _order_with_spec(seeded["order2"], "ps-2")
    _seed_req(dsql, spec_ref="ps-1", doc_type="sow")
    _seed_req(
        dsql, spec_ref="ps-2", doc_type="msa"
    )  # only required by the cancelled order
    resp = documents.get_document_requirement_status_handler(
        get(
            f"{BASE_PATH}/documentRequirementStatus",
            query=f"customerProjectId={seeded['proj1']}",
        ),
        None,
    )
    body = json.loads(resp["body"])
    types = {item["documentType"] for item in body["items"]}
    assert types == {"sow"}  # msa (ps-2, cancelled order) is excluded


def test_status_config_change_reflected_immediately(
    as_caller, vp, dsql, seeded, order_client
) -> None:
    as_caller(PM)
    order_client.orders[seeded["order1"]] = _order_with_spec(seeded["order1"], "ps-1")
    # No requirements configured → vacuously satisfied.
    resp = documents.get_document_requirement_status_handler(
        get(
            f"{BASE_PATH}/documentRequirementStatus",
            query=f"customerProjectId={seeded['proj1']}",
        ),
        None,
    )
    assert json.loads(resp["body"])["satisfied"] is True
    # Operations configure ps-1 → msa; the next query reflects it (read at query
    # time, never cached).
    _seed_req(dsql, spec_ref="ps-1", doc_type="msa")
    resp2 = documents.get_document_requirement_status_handler(
        get(
            f"{BASE_PATH}/documentRequirementStatus",
            query=f"customerProjectId={seeded['proj1']}",
        ),
        None,
    )
    body2 = json.loads(resp2["body"])
    assert body2["satisfied"] is False
    assert {item["documentType"] for item in body2["items"]} == {"msa"}


def test_status_site_scope_union(
    as_caller, vp, dsql, seeded, order_client, s3, ssm
) -> None:
    as_caller(PM)
    order_client.orders[seeded["order1"]] = _order_with_spec(seeded["order1"], "ps-1")
    _seed_req(dsql, spec_ref="ps-1", doc_type="permit")
    # A site-scope permit document satisfies site-a's status.
    seed_document(
        dsql,
        project_id=seeded["proj1"],
        name="permit-a",
        doc_type="permit",
        site_id=seeded["site_a"],
        scope_key=f"site:{seeded['site_a']}",
    )
    resp_a = documents.get_document_requirement_status_handler(
        get(
            f"{BASE_PATH}/documentRequirementStatus",
            query=f"customerProjectId={seeded['proj1']}&siteId={seeded['site_a']}",
        ),
        None,
    )
    body_a = json.loads(resp_a["body"])
    assert body_a["siteId"] == seeded["site_a"]
    assert body_a["items"][0]["satisfied"] is True
    # site-b has no permit → missing.
    resp_b = documents.get_document_requirement_status_handler(
        get(
            f"{BASE_PATH}/documentRequirementStatus",
            query=f"customerProjectId={seeded['proj1']}&siteId={seeded['site_b']}",
        ),
        None,
    )
    body_b = json.loads(resp_b["body"])
    assert body_b["items"][0]["satisfied"] is False


def test_status_site_of_another_project_is_400(
    as_caller, vp, dsql, seeded, order_client
) -> None:
    as_caller(PM)
    # site-x belongs to proj-2, not proj-1.
    resp = documents.get_document_requirement_status_handler(
        get(
            f"{BASE_PATH}/documentRequirementStatus",
            query=f"customerProjectId={seeded['proj1']}&siteId={seeded['site_x']}",
        ),
        None,
    )
    assert resp["statusCode"] == 400
    assert json.loads(resp["body"])["reason"] == "ScopeTargetNotInProject"


def test_status_unassigned_project_is_403(
    as_caller, vp, dsql, seeded, order_client
) -> None:
    as_caller(PM)
    resp = documents.get_document_requirement_status_handler(
        get(
            f"{BASE_PATH}/documentRequirementStatus",
            query=f"customerProjectId={seeded['proj2']}",
        ),
        None,
    )
    assert resp["statusCode"] == 403


def test_status_unknown_project_is_404(
    as_caller, vp, dsql, seeded, order_client
) -> None:
    as_caller(PM)
    resp = documents.get_document_requirement_status_handler(
        get(
            f"{BASE_PATH}/documentRequirementStatus",
            query=f"customerProjectId={uuid.uuid4()}",
        ),
        None,
    )
    assert resp["statusCode"] == 404

"""Unit tests for the document/note **pure** domain logic (tasks 3.2/3.5/3.6):
name normalization + scope shape, the required-document status computation +
read-forward, and the note delete gate. No I/O, no clock.
"""

from __future__ import annotations

import threading
from datetime import UTC, datetime
from typing import Any

import pytest
from galaxy_common.auth import Caller
from galaxy_common.tmf import TmfApiError, TmfErrorKind

from project_management import documents, notes
from project_management.models import DocumentRequirementStatus

# --------------------------------------------------------------------------
# Task 3.2 — name normalization (the pinned equivalences)
# --------------------------------------------------------------------------


def test_normalization_case_and_whitespace_equivalences() -> None:
    # "SOW-2027" ≡ "sow-2027" (casefold).
    assert documents.normalize_document_name("SOW-2027") == "sow-2027"
    assert documents.normalize_document_name("sow-2027") == "sow-2027"
    # Leading/trailing whitespace trimmed, internal runs collapsed.
    assert documents.normalize_document_name("  SOW-2027  ") == "sow-2027"
    assert documents.normalize_document_name("SOW   -2027") == "sow -2027"
    # Hyphen and space are distinct characters: "SOW-2027" ≠ "SOW 2027".
    assert documents.normalize_document_name(
        "SOW-2027"
    ) != documents.normalize_document_name("SOW 2027")


def test_normalization_nfkc() -> None:
    # NFKC folds compatibility characters (e.g. the ﬁ ligature, fullwidth forms).
    assert documents.normalize_document_name(
        "SOWﬁle"
    ) == documents.normalize_document_name("SOWfile")


def test_scope_shape_rejects_both_site_and_order() -> None:
    documents.validate_scope_shape(site_id=None, order_id=None)  # ok
    documents.validate_scope_shape(site_id="s", order_id=None)  # ok
    documents.validate_scope_shape(site_id=None, order_id="o")  # ok
    with pytest.raises(TmfApiError) as exc_info:
        documents.validate_scope_shape(site_id="s", order_id="o")
    assert exc_info.value.kind is TmfErrorKind.VALIDATION
    assert exc_info.value.reason == "InvalidInput"


# --------------------------------------------------------------------------
# Task 3.2 — the TM-2 Pydantic boundary caps (oversized + control characters)
# --------------------------------------------------------------------------


def _intent_payload(**overrides: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "name": "SOW-2027",
        "documentType": "sow",
        "customerProjectId": "proj-1",
        "mimeType": "application/pdf",
        "sizeBytes": 1024,
        "fileName": "sow.pdf",
    }
    body.update(overrides)
    return body


def test_tm2_oversized_file_name_is_rejected() -> None:
    from pydantic import ValidationError

    from project_management.models import DocumentUploadIntentCreate

    with pytest.raises(ValidationError):
        DocumentUploadIntentCreate.model_validate(
            _intent_payload(fileName="x" * 256)  # > 255
        )
    # At the cap it is accepted.
    DocumentUploadIntentCreate.model_validate(_intent_payload(fileName="x" * 255))


def test_tm2_oversized_name_and_description_are_rejected() -> None:
    from pydantic import ValidationError

    from project_management.models import DocumentUploadIntentCreate

    with pytest.raises(ValidationError):
        DocumentUploadIntentCreate.model_validate(_intent_payload(name="x" * 501))
    with pytest.raises(ValidationError):
        DocumentUploadIntentCreate.model_validate(
            _intent_payload(description="x" * 2001)
        )


def test_tm2_control_characters_in_file_name_are_rejected() -> None:
    from pydantic import ValidationError

    from project_management.models import DocumentCreate

    # C0 (NUL), DEL and C1 are all rejected in fileName.
    for bad in ("sow\x00.pdf", "sow\x1f.pdf", "sow\x7f.pdf", "sow\x85.pdf"):
        with pytest.raises(ValidationError):
            DocumentCreate.model_validate(
                {
                    "uploadId": "9f8e7d6c-5b4a-3210-9876-543210fedcba",
                    "name": "SOW-2027",
                    "documentType": "sow",
                    "customerProjectId": "proj-1",
                    "mimeType": "application/pdf",
                    "sizeBytes": 1024,
                    "fileName": bad,
                }
            )
    # A clean file name passes.
    DocumentCreate.model_validate(
        {
            "uploadId": "9f8e7d6c-5b4a-3210-9876-543210fedcba",
            "name": "SOW-2027",
            "documentType": "sow",
            "customerProjectId": "proj-1",
            "mimeType": "application/pdf",
            "sizeBytes": 1024,
            "fileName": "sow-2027.pdf",
        }
    )


def test_note_text_cap_is_enforced() -> None:
    from pydantic import ValidationError

    from project_management.models import NoteCreate

    with pytest.raises(ValidationError):
        NoteCreate.model_validate({"text": "x" * 4001, "customerProjectId": "proj-1"})
    NoteCreate.model_validate({"text": "x" * 4000, "customerProjectId": "proj-1"})


# --------------------------------------------------------------------------
# Task 3.5 — the status computation (pure)
# --------------------------------------------------------------------------


def _doc(
    doc_id: str, doc_type: str, *, last_updated: datetime, version: int = 1
) -> dict:
    return {
        "id": doc_id,
        "document_type": doc_type,
        "current_version": version,
        "last_updated": last_updated,
    }


def test_status_satisfied_and_missing() -> None:
    checked = datetime(2026, 12, 14, 12, 0, 0, tzinfo=UTC)
    status = documents.compute_requirement_status(
        project_id="proj-1",
        site_id=None,
        spec_refs={"ps-1"},
        requirement_rows=[
            {"product_specification_ref": "ps-1", "document_type": "sow"},
            {"product_specification_ref": "ps-1", "document_type": "signedHandoffForm"},
        ],
        project_scope_docs=[_doc("doc-1", "sow", last_updated=checked)],
        site_scope_docs=[],
        checked_at=checked,
    )
    assert isinstance(status, DocumentRequirementStatus)
    assert status.satisfied is False  # one type missing
    by_type = {item.documentType: item for item in status.items}
    assert by_type["sow"].satisfied is True
    assert by_type["sow"].satisfiedBy is not None
    assert by_type["sow"].satisfiedBy.documentId == "doc-1"
    assert by_type["signedHandoffForm"].satisfied is False
    assert by_type["signedHandoffForm"].satisfiedBy is None
    assert by_type["sow"].requiredByProductSpecifications == ["ps-1"]
    # Items are deterministic (sorted by type — "signedHandoffForm" < "sow").
    assert [item.documentType for item in status.items] == [
        "signedHandoffForm",
        "sow",
    ]


def test_status_site_scope_union() -> None:
    checked = datetime(2026, 12, 14, 12, 0, 0, tzinfo=UTC)
    # A site query: a project-scope document OR a site-scope document satisfies.
    status = documents.compute_requirement_status(
        project_id="proj-1",
        site_id="site-a",
        spec_refs={"ps-1"},
        requirement_rows=[
            {"product_specification_ref": "ps-1", "document_type": "permit"},
        ],
        project_scope_docs=[],  # nothing at project scope
        site_scope_docs=[_doc("doc-site", "permit", last_updated=checked)],
        checked_at=checked,
    )
    assert status.satisfied is True
    assert status.siteId == "site-a"
    item = status.items[0]
    assert item.satisfied is True
    assert item.satisfiedBy is not None
    assert item.satisfiedBy.documentId == "doc-site"


def test_status_satisfied_by_picks_highest_last_updated_then_id() -> None:
    base = datetime(2026, 12, 14, 12, 0, 0, tzinfo=UTC)
    older = _doc("doc-old", "sow", last_updated=base)
    newer = _doc("doc-new", "sow", last_updated=base.replace(day=15))
    status = documents.compute_requirement_status(
        project_id="proj-1",
        site_id=None,
        spec_refs={"ps-1"},
        requirement_rows=[
            {"product_specification_ref": "ps-1", "document_type": "sow"},
        ],
        project_scope_docs=[older, newer],
        site_scope_docs=[],
        checked_at=base,
    )
    assert status.items[0].satisfiedBy is not None
    assert status.items[0].satisfiedBy.documentId == "doc-new"


def test_status_vacuously_true_with_no_requirements() -> None:
    checked = datetime(2026, 12, 14, 12, 0, 0, tzinfo=UTC)
    status = documents.compute_requirement_status(
        project_id="proj-1",
        site_id=None,
        spec_refs={"ps-1"},
        requirement_rows=[],  # nothing configured
        project_scope_docs=[],
        site_scope_docs=[],
        checked_at=checked,
    )
    # Empty configuration is not a gap.
    assert status.satisfied is True
    assert status.items == []


def test_status_ignores_requirements_for_other_specs() -> None:
    checked = datetime(2026, 12, 14, 12, 0, 0, tzinfo=UTC)
    status = documents.compute_requirement_status(
        project_id="proj-1",
        site_id=None,
        spec_refs={"ps-1"},
        requirement_rows=[
            # ps-2 is NOT delivered by this project — it must not gate.
            {"product_specification_ref": "ps-2", "document_type": "msa"},
        ],
        project_scope_docs=[],
        site_scope_docs=[],
        checked_at=checked,
    )
    assert status.satisfied is True
    assert status.items == []


# --------------------------------------------------------------------------
# Task 3.5 — the read-forward (product-ordering double)
# --------------------------------------------------------------------------


class FakeOrderClient:
    def __init__(self, orders: dict[str, dict], fail_with: Exception | None = None):
        self.orders = orders
        self.fail_with = fail_with
        self.requested: list[str] = []

    def get_order(self, order_id: str) -> dict:
        self.requested.append(order_id)
        if self.fail_with is not None:
            raise self.fail_with
        return self.orders[order_id]


def _order_with_specs(*spec_ids: str) -> dict:
    return {
        "productOrderItem": [
            {"product": {"productSpecification": {"id": spec_id}}}
            for spec_id in spec_ids
        ]
    }


def test_read_forward_extracts_spec_refs() -> None:
    client = FakeOrderClient(
        {"o-1": _order_with_specs("ps-1"), "o-2": _order_with_specs("ps-2", "ps-1")}
    )
    refs = documents.fetch_delivered_spec_refs(
        order_client=client,
        order_rows=[{"order_id": "o-1"}, {"order_id": "o-2"}],
    )
    assert refs == {"ps-1", "ps-2"}


def test_read_forward_fetches_orders_concurrently() -> None:
    """The per-order reads are issued in parallel (a barrier would time out on
    a serial loop); the returned set is still the union of the order refs."""
    barrier = threading.Barrier(2, timeout=5)

    class BarrierClient:
        def get_order(self, order_id: str) -> dict:
            barrier.wait()
            return _order_with_specs(f"ps-{order_id}")

    refs = documents.fetch_delivered_spec_refs(
        order_client=BarrierClient(),
        order_rows=[{"order_id": "o-1"}, {"order_id": "o-2"}],
    )
    assert refs == {"ps-o-1", "ps-o-2"}


def test_read_forward_outage_is_503_upstream_unavailable() -> None:
    client = FakeOrderClient({}, fail_with=RuntimeError("boom"))
    with pytest.raises(TmfApiError) as exc_info:
        documents.fetch_delivered_spec_refs(
            order_client=client, order_rows=[{"order_id": "o-1"}]
        )
    assert exc_info.value.kind is TmfErrorKind.DOWNSTREAM_UNAVAILABLE
    assert exc_info.value.reason == "UpstreamUnavailable"


def test_read_forward_tolerates_malformed_items() -> None:
    client = FakeOrderClient(
        {
            "o-1": {
                "productOrderItem": [
                    {"product": {}},  # no spec
                    {},  # not a dict product
                    "junk",
                    _order_with_specs("ps-1")["productOrderItem"][0],
                ]
            }
        }
    )
    refs = documents.fetch_delivered_spec_refs(
        order_client=client, order_rows=[{"order_id": "o-1"}]
    )
    assert refs == {"ps-1"}


# --------------------------------------------------------------------------
# Task 3.6 — the note delete gate (author-or-unrestricted-admin)
# --------------------------------------------------------------------------


def test_can_delete_note_author_passes() -> None:
    author = Caller(kind="user", subject="pm-1", roles=("customerProjectManager",))
    assert notes.can_delete_note(note_author="pm-1", caller=author) is True


def test_can_delete_note_unrestricted_admin_passes() -> None:
    admin = Caller(kind="user", subject="user-admin", roles=("admin",))
    assert notes.can_delete_note(note_author="pm-1", caller=admin) is True


def test_can_delete_note_other_user_refused() -> None:
    other = Caller(kind="user", subject="pm-2", roles=("customerProjectManager",))
    assert notes.can_delete_note(note_author="pm-1", caller=other) is False


def test_can_delete_note_m2m_client_refused() -> None:
    client = Caller(kind="client", subject="client-x", roles=())
    assert notes.can_delete_note(note_author="pm-1", caller=client) is False


def test_can_delete_note_no_caller_refused() -> None:
    assert notes.can_delete_note(note_author="pm-1", caller=None) is False

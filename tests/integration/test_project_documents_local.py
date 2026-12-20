"""Local integration suite: the document/note surfaces of
add-project-documents-and-notes (tasks 8.3 + 8.5).

The real ``project_management.router`` handler pipeline runs in-process over
the contract WSGI harness (``tests/contract/project_management_wsgi.py``),
with the service's in-memory DSQL fake — which enforces the DDL's unique
identity index and version-row UNIQUE with genuine
``psycopg.errors.UniqueViolation`` / ``SerializationFailure`` and real
rollback semantics (the ``test_entity_audit_trail_local.py`` pattern — there
is no local DSQL container in this repository) — moto for the DynamoDB
idempotency data plane, and the harness fakes for S3/SSM/VP/hub.

The two special tests pinned in design › Test design hooks:

1. **Same-name version race:** two concurrent confirms of the same
   name+type+scope yield **exactly one** header and versions 1+2 — driven
   through the real confirm handler with the fake store's lost-race
   simulation (the UniqueViolation → rollback → OCC-retry path), plus the
   deterministic sequential two-confirm variant.
2. **Fail-closed policy:** the policy-service fake raises unavailable →
   intent/confirm/note-create all refuse (503 per the delivered mapping),
   the fake S3 receives **no presign call**, nothing is stored, no outbox
   row; the SSM policy outage refuses the upload legs with 503
   ``PolicyUnavailable``; and the status query's product-ordering double
   raising → 503 ``UpstreamUnavailable`` with ``satisfied`` never computed.

Plus the full upload→download round-trip (task 8.3) and the event
integration suite (task 8.5): exactly-one-event for all four types, zero
events on every rejection path, ``correlationid`` populated, ``orderid``
present iff order-tied, and the consumer dedupe on ``data.eventId``.

Run (from the repository root)::

    uv run pytest tests/integration/test_project_documents_local.py -q
"""

from __future__ import annotations

import os
import sys
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from moto import mock_aws

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests" / "contract"))

import project_management_wsgi as pm

PM_BASE = "/tmf-api/projectManagement/v5"
DOCUMENTS = f"{PM_BASE}/document"
UPLOAD_INTENT = f"{PM_BASE}/document/uploadIntent"
NOTES = f"{PM_BASE}/note"
REQUIREMENT_STATUS = f"{PM_BASE}/documentRequirementStatus"

#: The harnesses set fake AWS credentials via ``os.environ.setdefault`` at
#: import (the ``test_entity_audit_trail_local.py`` precedent): scope the
#: pollution to this module so a combined run with the cloud suites keeps
#: real credentials for their own calls.
_AWS_ENV_KEYS = ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN")
for _k in _AWS_ENV_KEYS:
    if os.environ.get(_k) == "testing":
        os.environ.pop(_k, None)

PDF_BYTES = b"%PDF-1.4 integration round-trip bytes"


@pytest.fixture(scope="module", autouse=True)
def _scoped_testing_credentials() -> Any:
    yield
    for _k in _AWS_ENV_KEYS:
        if os.environ.get(_k) == "testing":
            os.environ.pop(_k, None)


@pytest.fixture(scope="module", autouse=True)
def _moto_idempotency_table() -> Any:
    """One moto-backed DynamoDB with the project-management idempotency
    table (the harness's ``idempotency_table_env()`` points the shared
    ``IDEMPOTENCY_TABLE_NAME`` at it for the wrapped block)."""
    import boto3

    with mock_aws():
        boto3.client("dynamodb", region_name="us-east-2").create_table(
            TableName=pm.IDEMPOTENCY_TABLE,
            KeySchema=[{"AttributeName": "id", "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": "id", "AttributeType": "S"}],
            BillingMode="PAY_PER_REQUEST",
        )
        yield


def _clear_idempotency() -> None:
    import boto3

    client = boto3.client("dynamodb", region_name="us-east-2")
    table = pm.IDEMPOTENCY_TABLE
    desc = client.describe_table(TableName=table)["Table"]
    key_attrs = [k["AttributeName"] for k in desc["KeySchema"]]
    start_key: dict | None = None
    while True:
        resp = client.scan(
            TableName=table, **({"ExclusiveStartKey": start_key} if start_key else {})
        )
        for item in resp.get("Items", []):
            client.delete_item(TableName=table, Key={a: item[a] for a in key_attrs})
        start_key = resp.get("LastEvaluatedKey")
        if not start_key:
            break


@contextmanager
def _harness() -> Iterator[None]:
    """A fresh seeded harness + an empty idempotency store, with the
    project-management caller injection active for the block."""
    with pm.idempotency_table_env(), pm.caller_injection():
        pm.reset_harness()
        _clear_idempotency()
        yield


def _intent(
    proj: Any = None,
    *,
    name: str = "SOW-2027",
    doc_type: str = "sow",
    mime: str = "application/pdf",
    size: int = len(PDF_BYTES),
    site: Any = None,
    order: Any = None,
    key: str = "key-intent",
) -> Any:
    body: dict[str, Any] = {
        "name": name,
        "documentType": doc_type,
        "customerProjectId": str(proj if proj is not None else pm.PROJ_A_ID),
        "mimeType": mime,
        "sizeBytes": size,
        "fileName": "sow.pdf",
    }
    if site is not None:
        body["siteId"] = str(site)
    if order is not None:
        body["orderId"] = str(order)
    return pm.call(
        "POST", UPLOAD_INTENT, headers={"Idempotency-Key": key}, json_body=body
    )


def _confirm(
    upload_id: str,
    proj: Any = None,
    *,
    name: str = "SOW-2027",
    doc_type: str = "sow",
    mime: str = "application/pdf",
    size: int = len(PDF_BYTES),
    site: Any = None,
    order: Any = None,
    key: str = "key-confirm",
) -> Any:
    body: dict[str, Any] = {
        "uploadId": upload_id,
        "name": name,
        "documentType": doc_type,
        "customerProjectId": str(proj if proj is not None else pm.PROJ_A_ID),
        "mimeType": mime,
        "sizeBytes": size,
        "fileName": "sow.pdf",
    }
    if site is not None:
        body["siteId"] = str(site)
    if order is not None:
        body["orderId"] = str(order)
    return pm.call("POST", DOCUMENTS, headers={"Idempotency-Key": key}, json_body=body)


def _stage(
    upload_id: str,
    proj: Any = None,
    *,
    body: bytes = PDF_BYTES,
    mime: str = "application/pdf",
) -> str:
    project = pm.PROJ_A_ID if proj is None else proj
    key = f"project-documents-staging/{project}/{upload_id}"
    pm.s3().stage_object(key=key, body=body, mime=mime)
    return key


def _upload(
    *,
    key: str = "key-upload",
    name: str = "SOW-2027",
    doc_type: str = "sow",
    site: Any = None,
    order: Any = None,
    proj: Any = None,
    body: bytes = PDF_BYTES,
    mime: str = "application/pdf",
) -> tuple[Any, Any]:
    """intent → stage (the browser PUT stand-in) → confirm."""
    intent = _intent(
        proj, name=name, doc_type=doc_type, site=site, order=order, key=f"{key}-i"
    )
    assert intent.status == 200, intent.body
    _stage(intent.body["uploadId"], proj, body=body, mime=mime)
    confirm = _confirm(
        intent.body["uploadId"],
        proj,
        name=name,
        doc_type=doc_type,
        site=site,
        order=order,
        key=f"{key}-c",
    )
    return intent, confirm


def _events(event_type: str) -> list[dict[str, Any]]:
    return [
        envelope
        for envelope in pm.published_envelopes()
        if envelope["type"] == f"galaxy.project-management.{event_type}"
    ]


def _outbox_rows() -> list[dict[str, Any]]:
    return list(pm.dsql().tables.get("project_outbox", []))


# ---------------------------------------------------------------------------
# Special test 1 — the same-name version race (design › Test design hooks)
# ---------------------------------------------------------------------------


def test_same_name_version_race_yields_one_header_and_versions_1_2() -> None:
    """Two concurrent confirms of the same name+type+scope yield **exactly
    one** header and versions 1+2: this confirm's header INSERT loses to the
    concurrent committer (a genuine ``UniqueViolation`` on the identity
    index), the winner's rows apply on rollback, and the OCC retry
    re-selects the winner's header — becoming version 2 on the SAME header.
    Driven through the real confirm handler (the lost-race simulation the
    fake store provides — the local-container leg is the dev smoke)."""
    with _harness():
        winner_id = str(uuid.uuid4())
        now = datetime.now(UTC)
        # The concurrent committer's committed v1 header + version row, held
        # pending until this transaction's INSERT aborts and rolls back.
        pm.dsql().arm_race_once(
            "INSERT INTO project_document (",
            winner_table="project_document",
            winner_rows=[
                {
                    "id": winner_id,
                    "name": "SOW-2027",
                    "name_key": "sow-2027",
                    "description": None,
                    "document_type": "sow",
                    "customer_project_id": str(pm.PROJ_A_ID),
                    "site_id": None,
                    "order_id": None,
                    "scope_key": "project",
                    "current_version": 1,
                    "created_by": "pm-winner",
                    "created_at": now,
                    "last_updated": now,
                }
            ],
        )
        # The loser's committed v1 version row applies with the same rollback.
        pm.dsql().seed(
            "project_document_version",
            [
                {
                    "id": str(uuid.uuid4()),
                    "document_id": winner_id,
                    "version": 1,
                    "file_name": "sow-winner.pdf",
                    "s3_key": f"project-documents/{pm.PROJ_A_ID}/{winner_id}/v1",
                    "mime_type": "application/pdf",
                    "size_bytes": 90,
                    "author": "pm-winner",
                    "created_at": now,
                }
            ],
        )
        intent = _intent()
        assert intent.status == 200
        _stage(intent.body["uploadId"])
        confirm = _confirm(intent.body["uploadId"])
        assert confirm.status == 201, confirm.body
        # The loser joined the winner's header — not its own.
        assert confirm.body["id"] == winner_id
        assert confirm.body["version"] == 2
        headers = pm.dsql().tables.get("project_document", [])
        assert len(headers) == 1, "exactly one header"
        assert str(headers[0]["id"]) == winner_id
        assert int(headers[0]["current_version"]) == 2
        versions = pm.dsql().tables.get("project_document_version", [])
        assert sorted(int(row["version"]) for row in versions) == [1, 2]
        # Exactly one outbox row per committed confirm: the version event
        # (the winner's create event belongs to the concurrent committer's
        # transaction, which this harness's race simulation stands in for).
        assert len(_events("DocumentVersionCreateEvent")) == 1
        assert len(_outbox_rows()) == 1


def test_sequential_confirms_of_the_same_identity_version_one_header() -> None:
    """The deterministic variant: two confirms of the same
    name+type+scope under DIFFERENT idempotency keys yield one header and
    versions 1+2 (the version-history path the race converges to)."""
    with _harness():
        _intent_1, confirm_1 = _upload(key="key-seq-1")
        assert confirm_1.status == 201
        assert confirm_1.body["version"] == 1
        _intent_2, confirm_2 = _upload(key="key-seq-2")
        assert confirm_2.status == 201
        assert confirm_2.body["id"] == confirm_1.body["id"], "the same header"
        assert confirm_2.body["version"] == 2
        headers = pm.dsql().tables.get("project_document", [])
        assert len(headers) == 1
        versions = pm.dsql().tables.get("project_document_version", [])
        assert sorted(int(row["version"]) for row in versions) == [1, 2]
        assert len(_events("DocumentCreateEvent")) == 1
        assert len(_events("DocumentVersionCreateEvent")) == 1


# ---------------------------------------------------------------------------
# Special test 2 — the fail-closed policy (design › Test design hooks)
# ---------------------------------------------------------------------------


def test_cedar_outage_refuses_every_command_fail_closed() -> None:
    """The policy service (Cedar) fake raises unavailable → intent, confirm
    and note-create ALL refuse with the delivered 503 mapping; the fake S3
    receives **no presign call**, nothing is stored and no outbox row is
    written (fail closed — D7)."""
    with _harness():
        pm.set_policy(raises=RuntimeError("VP timeout"))
        intent = _intent()
        assert intent.status == 503, intent.body
        assert intent.body.get("reason") == "PolicyServiceUnavailable"
        confirm = _confirm(str(uuid.uuid4()))
        assert confirm.status == 503
        assert confirm.body.get("reason") == "PolicyServiceUnavailable"
        note = pm.call(
            "POST",
            NOTES,
            headers={"Idempotency-Key": "key-vp-out-note"},
            json_body={"text": "hello", "customerProjectId": str(pm.PROJ_A_ID)},
        )
        assert note.status == 503
        assert note.body.get("reason") == "PolicyServiceUnavailable"
        # No presign call, nothing stored, no outbox row.
        assert pm.s3().presigns == [], "no presigned URL before the decision"
        assert pm.dsql().tables.get("project_document", []) == []
        assert pm.dsql().tables.get("project_note", []) == []
        assert _outbox_rows() == []
        assert pm.published_envelopes() == []


def test_ssm_policy_outage_cold_refuses_uploads_no_presign() -> None:
    """The SSM policy parameter unreadable on a cold environment → the
    upload operations refuse with 503 ``PolicyUnavailable`` (an unvalidated
    upload is never accepted); no presign call reaches S3."""
    with _harness():
        pm.ssm().fail_with = RuntimeError("SSM outage")
        pm.reset_upload_policy_reader()
        policy = pm.call("GET", f"{PM_BASE}/documentUploadPolicy")
        assert policy.status == 503
        assert policy.body.get("reason") == "PolicyUnavailable"
        intent = _intent()
        assert intent.status == 503
        assert intent.body.get("reason") == "PolicyUnavailable"
        assert pm.s3().presigns == [], "no presign on a policy outage"
        assert _outbox_rows() == []


def test_status_query_outage_is_503_upstream_unavailable_never_computed() -> None:
    """The status query's product-ordering read-forward double raising →
    503 ``UpstreamUnavailable`` with ``satisfied`` NEVER computed (the #15
    gate-failure contract, m-1526 — a gate that cannot be computed is never
    reported as satisfied)."""
    with _harness():
        pm.order_client().fail_with = RuntimeError("product-ordering timeout")
        status = pm.call(
            "GET", f"{REQUIREMENT_STATUS}?customerProjectId={pm.PROJ_A_ID}"
        )
        assert status.status == 503, status.body
        assert status.body.get("reason") == "UpstreamUnavailable"
        assert "satisfied" not in status.body, "satisfied is never computed"
        assert "items" not in status.body


def test_new_version_does_not_un_satisfy_a_requirement() -> None:
    """Spec: 'New version does not un-satisfy a requirement' — the status
    reads the current-version HEADER (which persists across versions): a
    project satisfied with version 1 still reports the type satisfied after
    version 2 lands."""
    with _harness():
        # The read-forward: the project's linked order (the harness seeds
        # ORDER_A with order_id "po-1") delivers spec ps-1.
        pm.order_client().orders["po-1"] = {
            "@type": "ProductOrder",
            "state": "acknowledged",
            "productOrderItem": [
                {
                    "id": "oi-1",
                    "product": {
                        "productSpecification": {"id": "ps-1"},
                    },
                }
            ],
        }
        # ps-1 requires sow.
        pm.dsql().seed(
            "project_document_requirement",
            [
                {
                    "id": str(uuid.uuid4()),
                    "product_specification_ref": "ps-1",
                    "document_type": "sow",
                    "enabled": True,
                    "created_at": datetime.now(UTC),
                }
            ],
        )

        _intent_1, confirm_1 = _upload(key="key-status-v1")
        assert confirm_1.status == 201
        status_1 = pm.call(
            "GET", f"{REQUIREMENT_STATUS}?customerProjectId={pm.PROJ_A_ID}"
        )
        assert status_1.status == 200
        item_1 = status_1.body["items"][0]
        assert item_1["documentType"] == "sow"
        assert item_1["satisfied"] is True
        assert item_1["satisfiedBy"]["version"] == 1

        # Version 2 of the same document lands.
        _intent_2, confirm_2 = _upload(key="key-status-v2")
        assert confirm_2.body["version"] == 2

        status_2 = pm.call(
            "GET", f"{REQUIREMENT_STATUS}?customerProjectId={pm.PROJ_A_ID}"
        )
        assert status_2.status == 200
        item_2 = status_2.body["items"][0]
        assert item_2["satisfied"] is True, "the new version did not un-satisfy"
        assert item_2["satisfiedBy"]["version"] == 2


# ---------------------------------------------------------------------------
# The full upload→download round-trip (task 8.3)
# ---------------------------------------------------------------------------


def test_upload_download_round_trip() -> None:
    """The full protocol through the real handlers: intent (presigned PUT) →
    staged bytes → confirm (HEAD re-check, copy, one transaction, outbox) →
    list → get → versions → content (presigned GET after the authorization
    decision). The final key is server-generated (no caller input), the
    staging object is deleted post-commit, and the download URL carries the
    RFC 5987 disposition + stored MIME with the 15-minute TTL."""
    with _harness():
        intent, confirm = _upload(key="key-round-trip")
        assert intent.status == 200
        assert confirm.status == 201, confirm.body
        document_id = confirm.body["id"]

        # The staging object was copied to the immutable final key and the
        # staging object deleted post-commit (best effort).
        final_key = f"project-documents/{pm.PROJ_A_ID}/{document_id}/v1"
        assert pm.s3().copies == [
            (
                f"project-documents-staging/{pm.PROJ_A_ID}/{intent.body['uploadId']}",
                final_key,
            )
        ]
        assert final_key in pm.s3().objects, "the final object holds the bytes"
        assert pm.s3().objects[final_key] == PDF_BYTES
        assert pm.s3().deletes == [
            f"project-documents-staging/{pm.PROJ_A_ID}/{intent.body['uploadId']}"
        ]
        # The keys carry no caller-supplied path component (server-generated
        # from validated UUIDs only).
        for key in [*pm.s3().copies[0], *pm.s3().deletes]:
            assert ".." not in key and "%" not in key and " " not in key

        # The reads.
        listed = pm.call("GET", f"{DOCUMENTS}?customerProjectId={pm.PROJ_A_ID}")
        assert listed.status == 200
        assert listed.body[0]["id"] == document_id
        fetched = pm.call("GET", f"{DOCUMENTS}/{document_id}")
        assert fetched.status == 200
        assert fetched.body["version"] == 1
        versions = pm.call("GET", f"{DOCUMENTS}/{document_id}/versions")
        assert versions.status == 200
        assert versions.body[0]["current"] is True

        # The content leg — presigned GET with the RFC 5987 disposition.
        content = pm.call("POST", f"{DOCUMENTS}/{document_id}/content")
        assert content.status == 200
        assert content.body["downloadUrl"].startswith("https://")
        presign = pm.s3().presigns[-1]
        assert presign["method"] == "get_object"
        assert presign["expires_in"] == 900
        assert presign["params"]["Key"] == final_key
        assert presign["params"]["ResponseContentDisposition"].startswith(
            "attachment; filename*=UTF-8''"
        )
        assert presign["params"]["ResponseContentType"] == "application/pdf"

        # Exactly one outbox row + one published event for the committed
        # confirm.
        assert len(_outbox_rows()) == 1
        assert len(_events("DocumentCreateEvent")) == 1


# ---------------------------------------------------------------------------
# Task 8.5 — the event integration suite (fake outbox/publisher)
# ---------------------------------------------------------------------------


def test_all_four_event_types_publish_exactly_once_with_full_envelopes() -> None:
    """Exactly-one-event for all four types: ``DocumentCreateEvent`` (v1),
    ``DocumentVersionCreateEvent`` (v2), ``NoteCreateEvent`` and
    ``NoteDeleteEvent`` — each with the component source, the resource id as
    subject, a populated ``correlationid`` and a unique ``data.eventId``."""
    with _harness():
        _intent_1, confirm_1 = _upload(key="key-ev-1")
        assert confirm_1.status == 201
        document_id = confirm_1.body["id"]
        _intent_2, confirm_2 = _upload(key="key-ev-2")
        assert confirm_2.body["version"] == 2

        note = pm.call(
            "POST",
            NOTES,
            headers={"Idempotency-Key": "key-ev-note"},
            json_body={
                "text": "integration note",
                "customerProjectId": str(pm.PROJ_A_ID),
            },
        )
        assert note.status == 201
        note_id = note.body["id"]
        deleted = pm.call("DELETE", f"{NOTES}/{note_id}")
        assert deleted.status == 204

        creates = _events("DocumentCreateEvent")
        versions = _events("DocumentVersionCreateEvent")
        note_creates = _events("NoteCreateEvent")
        note_deletes = _events("NoteDeleteEvent")
        assert len(creates) == 1
        assert len(versions) == 1
        assert len(note_creates) == 1
        assert len(note_deletes) == 1

        for envelope in (*creates, *versions, *note_creates, *note_deletes):
            assert envelope["source"] == "urn:galaxy:project-management"
            assert envelope["correlationid"], "correlationid is always populated"
            assert envelope["data"]["eventId"], "the dedupe key is populated"
        assert creates[0]["subject"] == document_id
        assert versions[0]["subject"] == document_id
        assert versions[0]["data"]["event"]["document"]["version"] == 2
        assert note_creates[0]["subject"] == note_id
        assert note_deletes[0]["subject"] == note_id
        # The event ids are unique (the consumer dedupes on data.eventId).
        event_ids = [
            envelope["data"]["eventId"]
            for envelope in (*creates, *versions, *note_creates, *note_deletes)
        ]
        assert len(set(event_ids)) == 4


def test_rejected_operations_publish_nothing() -> None:
    """Zero events on every rejection path — 'rejected upload publishes
    nothing': an oversized confirm, a secret-pattern note and a refused
    non-author delete each add NO event to the publish stream."""
    with _harness():
        # A committed confirm first (the baseline event count).
        _intent_1, confirm_1 = _upload(key="key-reject-base")
        assert confirm_1.status == 201
        note = pm.call(
            "POST",
            NOTES,
            headers={"Idempotency-Key": "key-reject-note"},
            json_body={"text": "mine", "customerProjectId": str(pm.PROJ_A_ID)},
        )
        assert note.status == 201
        events_before = len(pm.published_envelopes())

        # (1) A rejected confirm: the staged object is oversized.
        intent = _intent(key="key-reject-intent")
        assert intent.status == 200
        _stage(intent.body["uploadId"], body=b"x" * (26214400 + 1))
        oversized = _confirm(intent.body["uploadId"], key="key-reject-confirm")
        assert oversized.status == 400
        assert oversized.body.get("reason") == "FileTooLarge"

        # (2) A rejected note: secret-pattern content.
        secret_note = pm.call(
            "POST",
            NOTES,
            headers={"Idempotency-Key": "key-reject-secret"},
            json_body={
                "text": "password: hunter21234",
                "customerProjectId": str(pm.PROJ_A_ID),
            },
        )
        assert secret_note.status == 400
        assert secret_note.body.get("reason") == "SecretPatternContent"

        # (3) A refused delete: a non-author (the ops caller, assigned to
        # c-1 but not the note's author).
        from project_management_wsgi import ORDER_OPERATIONS_CALLER

        pm.set_caller(ORDER_OPERATIONS_CALLER)
        refused = pm.call("DELETE", f"{NOTES}/{note.body['id']}")
        assert refused.status == 403

        assert len(pm.published_envelopes()) == events_before, (
            "rejected operations publish nothing"
        )
        # And nothing was stored by the rejected legs.
        assert pm.dsql().tables.get("project_note", []) != []  # the base note remains
        assert len(_outbox_rows()) == 2  # the two committed commands only


def test_orderid_present_iff_order_tied() -> None:
    """``orderid`` rides exactly when the document/note is order-tied: an
    order-scoped document carries the order id; project- and site-scoped
    documents carry none."""
    with _harness():
        # An order-tied scope needs a UUID order id (the belong-to check
        # canonicalizes it); seed one for PROJ_A.
        tied_order = str(uuid.uuid4())
        pm.dsql().seed(
            "project_order",
            [
                {
                    "id": str(uuid.uuid4()),
                    "customer_project_id": str(pm.PROJ_A_ID),
                    "order_id": tied_order,
                    "order_state": "acknowledged",
                    "requested_completion_date": None,
                    "created_at": datetime.now(UTC),
                    "updated_at": datetime.now(UTC),
                }
            ],
        )
        _intent_t, confirm_t = _upload(key="key-order-tied", order=tied_order)
        assert confirm_t.status == 201
        _intent_p, confirm_p = _upload(key="key-project-scoped")
        assert confirm_p.status == 201
        _intent_s, confirm_s = _upload(key="key-site-scoped", site=pm.SITE_A1_ID)
        assert confirm_s.status == 201

        tied = _events("DocumentCreateEvent")
        by_subject = {envelope["subject"]: envelope for envelope in tied}
        assert by_subject[confirm_t.body["id"]].get("orderid") == tied_order
        assert "orderid" not in by_subject[confirm_p.body["id"]], (
            "a project-scoped document carries no orderid"
        )
        assert "orderid" not in by_subject[confirm_s.body["id"]], (
            "a site-scoped document carries no orderid"
        )


def test_consumer_dedupe_on_event_id_rejects_a_redelivered_copy() -> None:
    """The consumer dedupes on ``data.eventId``: the claim pattern
    (``project-management#<eventId>`` conditional PutItem) accepts the first
    delivery and rejects the redelivered copy — no double effect."""
    with _harness():
        _intent_1, confirm_1 = _upload(key="key-dedupe")
        assert confirm_1.status == 201
        event_id = _events("DocumentCreateEvent")[0]["data"]["eventId"]

        dedupe = pm.dedupe_client()
        table = dedupe.Table("galaxy-event-dedupe")
        claim_key = f"project-management#{event_id}"
        # First delivery: the claim succeeds.
        table.put_item(
            Item={"consumer_event_id": claim_key},
            ConditionExpression="attribute_not_exists(consumer_event_id)",
        )
        # The redelivered copy: the claim fails — the consumer acks it as a
        # duplicate (the delivered claim mechanics, consumer.py
        # ``_claim_or_skip``).
        from botocore.exceptions import ClientError

        with pytest.raises(ClientError) as excinfo:
            table.put_item(
                Item={"consumer_event_id": claim_key},
                ConditionExpression="attribute_not_exists(consumer_event_id)",
            )
        assert (
            excinfo.value.response["Error"]["Code"] == "ConditionalCheckFailedException"
        )

"""Unit tests for the shared error-model mapping (task 4.5 — design › Error
model): each new reason's ``code``/``status``/``message`` shape, and the
no-error-leak guarantee — a leak scan over every rejection path's error body
finds no URL, S3 key, presigned URL, Cedar internal or stack trace; the
correlation id is always in the response header.
"""

from __future__ import annotations

import json
import re
from typing import Any

import pytest
from conftest import PM
from galaxy_common.testing import make_api_event
from galaxy_common.tmf import tmf_error_response

from project_management import documents, domain
from project_management.config import BASE_PATH

# --------------------------------------------------------------------------
# Reason shapes (code = the HTTP status string)
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("factory", "args", "status", "reason"),
    [
        (domain.file_too_large, (26214400,), 400, "FileTooLarge"),
        (
            domain.unsupported_mime_type,
            ("application/x-msdownload",),
            400,
            "UnsupportedMimeType",
        ),
        (domain.unknown_document_type, ("invoice",), 400, "UnknownDocumentType"),
        (
            domain.scope_target_not_in_project,
            ("siteId",),
            400,
            "ScopeTargetNotInProject",
        ),
        (domain.upload_not_found, (), 400, "UploadNotFound"),
        (domain.secret_pattern_content, ("text",), 400, "SecretPatternContent"),
        (domain.upstream_unavailable, (), 503, "UpstreamUnavailable"),
        (domain.policy_unavailable, (), 503, "PolicyUnavailable"),
    ],
)
def test_reason_shape(factory: Any, args: tuple, status: int, reason: str) -> None:
    exc = factory(*args)
    assert exc.kind.value == status
    assert exc.code == str(status)  # code = the HTTP status string
    assert exc.reason == reason
    assert exc.message  # human-readable, names the offending field/limit


def test_file_too_large_message_names_the_limit() -> None:
    assert "26214400" in (domain.file_too_large(26214400).message or "")


def test_unsupported_mime_message_names_the_type() -> None:
    assert "application/x-msdownload" in (
        domain.unsupported_mime_type("application/x-msdownload").message or ""
    )


def test_unknown_type_message_names_the_type() -> None:
    assert "invoice" in (domain.unknown_document_type("invoice").message or "")


def test_secret_pattern_message_names_the_field_only() -> None:
    """The no-error-leak guarantee extends to ``SecretPatternContent`` (design
    › Error model / No error leaks): the message names the offending **field
    only** — the factory only ever receives the field name, never the value,
    and never discloses the guard's pattern match."""
    exc = domain.secret_pattern_content("text")
    assert "text" in (exc.message or "")
    assert "hunter21234" not in (exc.message or "")
    # The field-less fallback (the guard fired on a system-generated envelope
    # field) is still a clean, leak-free message.
    fallback = domain.secret_pattern_content()
    assert fallback.message
    assert "hunter21234" not in (fallback.message or "")


def test_error_response_body_shape() -> None:
    status, body = tmf_error_response(domain.file_too_large(100))
    assert status == 400
    assert body["code"] == "400"
    assert body["reason"] == "FileTooLarge"
    assert body["status"] == "400"


# --------------------------------------------------------------------------
# The no-error-leak guarantee (leak scan over rejection bodies)
# --------------------------------------------------------------------------

#: Patterns that must NEVER appear in an error body (no S3 keys, presigned URLs,
#: Cedar internals, stack traces, bucket names).
_LEAK_PATTERNS = [
    re.compile(r"https?://", re.IGNORECASE),  # any URL
    re.compile(r"X-Amz", re.IGNORECASE),  # presigned query params
    re.compile(r"project-documents", re.IGNORECASE),  # S3 key prefixes
    re.compile(r"project-documents-staging", re.IGNORECASE),
    re.compile(r"Traceback", re.IGNORECASE),  # stack traces
    re.compile(r'File "'),  # stack-trace frames
    re.compile(r"galaxy-test-documents", re.IGNORECASE),  # the bucket name
    re.compile(r"secretArn|password|api[_-]?key", re.IGNORECASE),  # secrets
]


def _scan(body: str) -> list[str]:
    return [p.pattern for p in _LEAK_PATTERNS if p.search(body)]


def test_rejection_bodies_leak_nothing(
    as_caller, vp, dsql, seeded, s3, ssm, publisher
) -> None:
    """Trigger every rejection reason and scan each error body — none may carry
    a URL, S3 key, presigned URL, Cedar internal or stack trace."""
    as_caller(PM)
    bodies: list[str] = []

    def capture(resp: dict[str, Any]) -> None:
        bodies.append(resp["body"])

    # FileTooLarge (intent)
    capture(
        documents.create_document_upload_intent_handler(
            make_api_event(
                method="POST",
                path=f"{BASE_PATH}/document/uploadIntent",
                headers={"Idempotency-Key": "k-1"},
                body={
                    "name": "SOW",
                    "documentType": "sow",
                    "customerProjectId": seeded["proj1"],
                    "mimeType": "application/pdf",
                    "sizeBytes": 99 * 1024 * 1024,
                    "fileName": "sow.pdf",
                },
            ),
            None,
        )
    )
    # UnsupportedMimeType (intent)
    capture(
        documents.create_document_upload_intent_handler(
            make_api_event(
                method="POST",
                path=f"{BASE_PATH}/document/uploadIntent",
                headers={"Idempotency-Key": "k-2"},
                body={
                    "name": "SOW",
                    "documentType": "sow",
                    "customerProjectId": seeded["proj1"],
                    "mimeType": "application/x-msdownload",
                    "sizeBytes": 100,
                    "fileName": "sow.exe",
                },
            ),
            None,
        )
    )
    # UnknownDocumentType (intent)
    capture(
        documents.create_document_upload_intent_handler(
            make_api_event(
                method="POST",
                path=f"{BASE_PATH}/document/uploadIntent",
                headers={"Idempotency-Key": "k-3"},
                body={
                    "name": "SOW",
                    "documentType": "invoice",
                    "customerProjectId": seeded["proj1"],
                    "mimeType": "application/pdf",
                    "sizeBytes": 100,
                    "fileName": "sow.pdf",
                },
            ),
            None,
        )
    )
    # ScopeTargetNotInProject (intent)
    capture(
        documents.create_document_upload_intent_handler(
            make_api_event(
                method="POST",
                path=f"{BASE_PATH}/document/uploadIntent",
                headers={"Idempotency-Key": "k-4"},
                body={
                    "name": "SOW",
                    "documentType": "sow",
                    "customerProjectId": seeded["proj1"],
                    "siteId": seeded["site_x"],
                    "mimeType": "application/pdf",
                    "sizeBytes": 100,
                    "fileName": "sow.pdf",
                },
            ),
            None,
        )
    )
    # UploadNotFound (confirm)
    capture(
        documents.create_document_handler(
            make_api_event(
                method="POST",
                path=f"{BASE_PATH}/document",
                headers={"Idempotency-Key": "k-5"},
                body={
                    "uploadId": "9f8e7d6c-5b4a-3210-9876-543210fedcba",
                    "name": "SOW",
                    "documentType": "sow",
                    "customerProjectId": seeded["proj1"],
                    "mimeType": "application/pdf",
                    "sizeBytes": 100,
                    "fileName": "sow.pdf",
                },
            ),
            None,
        )
    )
    # PolicyUnavailable (intent, cold SSM failure — reset the reader so there
    # is no last-known-good to serve; the earlier calls primed it).
    from botocore.exceptions import ClientError

    from project_management import upload_policy

    upload_policy.reset_policy_reader()
    ssm.fail_with = ClientError(
        {"Error": {"Code": "ThrottlingException"}}, "GetParameter"
    )
    capture(
        documents.create_document_upload_intent_handler(
            make_api_event(
                method="POST",
                path=f"{BASE_PATH}/document/uploadIntent",
                headers={"Idempotency-Key": "k-6"},
                body={
                    "name": "SOW",
                    "documentType": "sow",
                    "customerProjectId": seeded["proj1"],
                    "mimeType": "application/pdf",
                    "sizeBytes": 100,
                    "fileName": "sow.pdf",
                },
            ),
            None,
        )
    )
    ssm.fail_with = None

    # SecretPatternContent (note create — secret-pattern text; board m-2245
    # decision (b)): the offending value must never ride the error body.
    from project_management import notes

    capture(
        notes.create_note_handler(
            make_api_event(
                method="POST",
                path=f"{BASE_PATH}/note",
                headers={"Idempotency-Key": "k-7"},
                body={
                    "text": "password: hunter21234",
                    "customerProjectId": seeded["proj1"],
                },
            ),
            None,
        )
    )

    assert len(bodies) == 7
    for body in bodies:
        parsed = json.loads(body)
        # Every body is a well-formed TMF Error.
        assert parsed["code"]
        assert parsed["reason"]
        leaks = _scan(body)
        assert leaks == [], f"error body leaks: {leaks} in {body}"
    # The offending value never appears in any error body.
    assert all("hunter21234" not in body for body in bodies)


def test_correlation_id_always_in_response_header(
    as_caller, vp, dsql, seeded, s3, ssm
) -> None:
    as_caller(PM)
    resp = documents.create_document_upload_intent_handler(
        make_api_event(
            method="POST",
            path=f"{BASE_PATH}/document/uploadIntent",
            headers={"Idempotency-Key": "k-c"},
            body={
                "name": "SOW",
                "documentType": "invoice",  # a rejection
                "customerProjectId": seeded["proj1"],
                "mimeType": "application/pdf",
                "sizeBytes": 100,
                "fileName": "sow.pdf",
            },
        ),
        None,
    )
    headers = {k.lower(): v for k, v in resp["headers"].items()}
    assert headers.get("x-correlation-id")

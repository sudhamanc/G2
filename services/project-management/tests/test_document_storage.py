"""Unit tests for the S3 content client (task 3.4 — design › Handlers / S3
details / ADR-0023), moto-backed: presigned PUT/GET, HEAD, copy, best-effort
delete, and the key-format guarantee (server-generated from validated UUIDs —
no caller-supplied path component ever reaches S3).
"""

from __future__ import annotations

from typing import Any
from urllib.parse import urlparse

import pytest
from botocore.exceptions import ClientError

from project_management.document_storage import (
    DOWNLOAD_TTL_SECONDS,
    DocumentStorage,
    final_key,
    rfc5987_disposition,
    staging_key,
)

PROJECT_ID = "b1c2d3e4-0000-4000-8000-000000000001"
UPLOAD_ID = "9f8e7d6c-5b4a-3210-9876-543210fedcba"
DOCUMENT_ID = "c3d4e5f6-0000-4000-8000-000000000001"
BUCKET = "galaxy-test-documents"


@pytest.fixture
def s3() -> Any:
    import boto3
    from moto import mock_aws

    with mock_aws():
        client = boto3.client("s3", region_name="us-east-2")
        # The suite's session-scoped moto backend can retain an earlier test's
        # bucket; clear it so each test starts from an empty bucket.
        bucket = boto3.resource("s3", region_name="us-east-2").Bucket(BUCKET)
        try:
            bucket.objects.all().delete()
            bucket.delete()
        except ClientError:
            pass
        client.create_bucket(
            Bucket=BUCKET,
            CreateBucketConfiguration={"LocationConstraint": "us-east-2"},
        )
        yield client


def make_storage(s3: Any) -> DocumentStorage:
    return DocumentStorage(s3=s3, bucket=BUCKET)


# --------------------------------------------------------------------------
# Key formats (server-generated from validated UUIDs)
# --------------------------------------------------------------------------


def test_staging_key_format() -> None:
    key = staging_key(project_id=PROJECT_ID, upload_id=UPLOAD_ID)
    assert key == f"project-documents-staging/{PROJECT_ID}/{UPLOAD_ID}"


def test_final_key_format() -> None:
    key = final_key(project_id=PROJECT_ID, document_id=DOCUMENT_ID, version=2)
    assert key == f"project-documents/{PROJECT_ID}/{DOCUMENT_ID}/v2"


def test_keys_reject_non_uuid_components() -> None:
    # A crafted id can never influence the object key (T-T6).
    with pytest.raises(ValueError):
        staging_key(project_id="../../etc", upload_id=UPLOAD_ID)
    with pytest.raises(ValueError):
        final_key(project_id=PROJECT_ID, document_id="not-a-uuid", version=1)
    with pytest.raises(ValueError):
        final_key(project_id=PROJECT_ID, document_id=DOCUMENT_ID, version=0)


def test_rfc5987_disposition_encodes_arbitrary_names() -> None:
    disposition = rfc5987_disposition("SOW 2027/ﬁnal & signed.pdf")
    assert disposition.startswith("attachment; filename*=UTF-8''")
    # The encoded portion contains no raw spaces, slashes or ampersands.
    encoded = disposition.split("UTF-8''", 1)[1]
    assert " " not in encoded
    assert "/" not in encoded
    assert "&" not in encoded


# --------------------------------------------------------------------------
# presign / HEAD / copy / delete (moto)
# --------------------------------------------------------------------------


def test_presign_upload_returns_staging_key_and_url(s3: Any) -> None:
    storage = make_storage(s3)
    key, url = storage.presign_upload(
        project_id=PROJECT_ID, upload_id=UPLOAD_ID, mime_type="application/pdf"
    )
    assert key == f"project-documents-staging/{PROJECT_ID}/{UPLOAD_ID}"
    parsed = urlparse(url)
    assert parsed.netloc.startswith(BUCKET)
    assert f"/{key}" in parsed.path
    # The URL is a presigned PUT (query carries the signature + expiry).
    assert "X-Amz-Expires" in parsed.query


def test_head_returns_size_and_mime_for_a_stored_object(s3: Any) -> None:
    storage = make_storage(s3)
    key = f"project-documents-staging/{PROJECT_ID}/{UPLOAD_ID}"
    body = b"%PDF-1.4 fake content"
    s3.put_object(Bucket=BUCKET, Key=key, Body=body, ContentType="application/pdf")
    head = storage.head(key=key)
    assert head is not None
    assert head.size_bytes == len(body)
    assert head.mime_type == "application/pdf"


def test_head_returns_none_for_a_missing_object(s3: Any) -> None:
    storage = make_storage(s3)
    head = storage.head(key=f"project-documents-staging/{PROJECT_ID}/{UPLOAD_ID}")
    assert head is None


def test_copy_staging_to_final(s3: Any) -> None:
    storage = make_storage(s3)
    staging = f"project-documents-staging/{PROJECT_ID}/{UPLOAD_ID}"
    final = final_key(project_id=PROJECT_ID, document_id=DOCUMENT_ID, version=1)
    body = b"%PDF-1.4 content"
    s3.put_object(Bucket=BUCKET, Key=staging, Body=body, ContentType="application/pdf")
    storage.copy_staging_to_final(staging_key=staging, final_key=final)
    stored = s3.get_object(Bucket=BUCKET, Key=final)
    assert stored["Body"].read() == body


def test_delete_staging_removes_the_object(s3: Any) -> None:
    storage = make_storage(s3)
    key = f"project-documents-staging/{PROJECT_ID}/{UPLOAD_ID}"
    s3.put_object(Bucket=BUCKET, Key=key, Body=b"x", ContentType="application/pdf")
    storage.delete_staging(key=key)
    with pytest.raises(ClientError):
        s3.head_object(Bucket=BUCKET, Key=key)


def test_delete_staging_is_best_effort(s3: Any) -> None:
    # A failing delete never raises (the 1-day lifecycle is the backstop).
    class FailingS3:
        def delete_object(self, **_: Any) -> None:
            raise RuntimeError("s3 down")

    storage = DocumentStorage(s3=FailingS3(), bucket=BUCKET)
    storage.delete_staging(key="some/key")  # must not raise


def test_presign_download_carries_disposition_and_content_type(s3: Any) -> None:
    storage = make_storage(s3)
    final = final_key(project_id=PROJECT_ID, document_id=DOCUMENT_ID, version=1)
    url = storage.presign_download(
        key=final, file_name="SOW-2027.pdf", mime_type="application/pdf"
    )
    parsed = urlparse(url)
    assert "X-Amz-Expires" in parsed.query
    # The response overrides are part of the signed query.
    assert "response-content-disposition" in parsed.query.lower()
    assert "response-content-type" in parsed.query.lower()


def test_download_ttl_is_fifteen_minutes() -> None:
    assert DOWNLOAD_TTL_SECONDS == 900

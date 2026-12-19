"""The S3 content client for project documents (add-project-documents-and-notes,
design › Handlers / S3 details / ADR-0023 — task 3.4).

Every S3 key is **server-generated from validated UUIDs** — no caller-supplied
path component ever reaches S3 (threat-model T-T6). The two prefixes:

- staging: ``project-documents-staging/{projectId}/{uploadId}`` (the presigned
  PUT target; a 1-day lifecycle expiry garbage-collects confirms that never
  arrive);
- final: ``project-documents/{projectId}/{documentId}/v{n}`` (immutable; the
  confirm copies staging → final before the transaction writes the rows that
  reference the key).

Operations: presigned PUT (15-min, ``Content-Type`` pinned), ``HeadObject``
staging check, staging→final ``CopyObject``, best-effort staging
``DeleteObject``, and a presigned GET with a server-side RFC 5987
``filename*=UTF-8''`` disposition and stored-MIME ``response-content-type``.

**Note on ``content-length-range``:** a presigned **PUT** URL cannot carry the
S3 ``content-length-range`` condition (that is a POST-object-policy feature).
The PUT leg pins ``Content-Type`` via the signature; the **size** bound is
enforced at confirm by re-``HEAD``ing the stored object (the design's own
confirm step 3 — actual size ≤ max), so a lying client is still rejected.
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote

from botocore.exceptions import ClientError

__all__ = [
    "DOWNLOAD_TTL_SECONDS",
    "FINAL_PREFIX",
    "STAGING_PREFIX",
    "DocumentStorage",
    "final_key",
    "rfc5987_disposition",
    "staging_key",
]

_logger = logging.getLogger(__name__)

#: The S3 key prefixes (module constants — server-generated key layouts are
#: code, not configuration; changing them would orphan stored objects).
STAGING_PREFIX = "project-documents-staging"
FINAL_PREFIX = "project-documents"

#: The presigned URL TTL (15 minutes — the delivered report-export precedent;
#: a short-lived bearer credential for one object).
DOWNLOAD_TTL_SECONDS = 900


def _validated_uuid(value: str) -> uuid.UUID:
    """A key component as a UUID — raises ``ValueError`` on anything else, so a
    crafted id can never influence the object key (T-T6)."""
    return uuid.UUID(value)


def staging_key(*, project_id: str, upload_id: str) -> str:
    """The staging key ``project-documents-staging/{projectId}/{uploadId}`` —
    both components are validated UUIDs (no caller-supplied path component
    reaches S3)."""
    project = _validated_uuid(project_id)
    upload = _validated_uuid(upload_id)
    return f"{STAGING_PREFIX}/{project}/{upload}"


def final_key(*, project_id: str, document_id: str, version: int) -> str:
    """The immutable final key
    ``project-documents/{projectId}/{documentId}/v{n}`` — both ids are
    validated UUIDs; ``version`` is a positive int."""
    project = _validated_uuid(project_id)
    document = _validated_uuid(document_id)
    if version < 1:
        raise ValueError("version must be >= 1")
    return f"{FINAL_PREFIX}/{project}/{document}/v{version}"


def rfc5987_disposition(file_name: str) -> str:
    """The ``response-content-disposition`` value with a server-side RFC 5987
    ``filename*=UTF-8''`` percent-encoded file name (arbitrary names are safe —
    the encoding is server-side and the value is a presigned-URL query
    parameter, not a response header; T-T7)."""
    encoded = quote(file_name, safe="")
    return f"attachment; filename*=UTF-8''{encoded}"


@dataclass(frozen=True)
class HeadResult:
    """The ``HeadObject`` result: the stored size and MIME type."""

    size_bytes: int
    mime_type: str


class DocumentStorage:
    """The bounded S3 content client (keys are server-generated; the presigned
    URLs are short-lived bearer credentials for one object — never logged)."""

    def __init__(self, *, s3: Any, bucket: str) -> None:
        self._s3 = s3
        self._bucket = bucket

    def presign_upload(
        self, *, project_id: str, upload_id: str, mime_type: str
    ) -> tuple[str, str]:
        """The presigned PUT offer for the staging key (``Content-Type`` pinned
        via the signature). Returns ``(staging_key, upload_url)``. The size
        bound is enforced at confirm (HEAD), not here — a presigned PUT cannot
        carry ``content-length-range`` (module docstring)."""
        key = staging_key(project_id=project_id, upload_id=upload_id)
        url = str(
            self._s3.generate_presigned_url(
                "put_object",
                Params={
                    "Bucket": self._bucket,
                    "Key": key,
                    "ContentType": mime_type,
                },
                ExpiresIn=DOWNLOAD_TTL_SECONDS,
            )
        )
        return key, url

    def head(self, *, key: str) -> HeadResult | None:
        """The stored object's size + MIME type, or None when the object is
        absent (a 404/NoSuchKey — the confirm's ``UploadNotFound`` path). Any
        other S3 fault propagates (the handler contains it as a 500)."""
        try:
            response = self._s3.head_object(Bucket=self._bucket, Key=key)
        except ClientError as exc:
            code = str(exc.response.get("Error", {}).get("Code", ""))
            if code in ("404", "NoSuchKey"):
                return None
            raise
        size = response.get("ContentLength", 0)
        mime = response.get("ContentType", "")
        return HeadResult(size_bytes=int(size), mime_type=str(mime))

    def copy_staging_to_final(self, *, staging_key: str, final_key: str) -> None:
        """Copy the staged object to its immutable final key (server-side
        copy; idempotent — a re-copy overwrites the same bytes)."""
        self._s3.copy_object(
            Bucket=self._bucket,
            Key=final_key,
            CopySource={"Bucket": self._bucket, "Key": staging_key},
        )

    def delete_staging(self, *, key: str) -> None:
        """Best-effort staging cleanup after a committed confirm (failures are
        inert — the 1-day lifecycle expiry is the backstop)."""
        try:
            self._s3.delete_object(Bucket=self._bucket, Key=key)
        except Exception as exc:  # noqa: BLE001 — best-effort cleanup
            _logger.warning(
                "staging delete failed; the lifecycle expiry is the backstop",
                extra={"failure": type(exc).__name__},
            )

    def presign_download(self, *, key: str, file_name: str, mime_type: str) -> str:
        """The presigned GET for one version's content (15-min, single object),
        carrying the stored file name via ``response-content-disposition``
        (RFC 5987) and the stored MIME via ``response-content-type``."""
        return str(
            self._s3.generate_presigned_url(
                "get_object",
                Params={
                    "Bucket": self._bucket,
                    "Key": key,
                    "ResponseContentDisposition": rfc5987_disposition(file_name),
                    "ResponseContentType": mime_type,
                },
                ExpiresIn=DOWNLOAD_TTL_SECONDS,
            )
        )

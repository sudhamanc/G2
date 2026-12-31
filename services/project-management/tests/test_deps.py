"""Unit tests for the dependency seams (PM-DEFECT-3, TM-1).

The S3 seam must construct its client with an explicit **regional**
``endpoint_url``: without it botocore's presign path emits the global S3 host
(``s3.amazonaws.com``) while signing with a regional credential scope, which
S3 rejects with 400 ``AuthorizationQueryParametersError`` — the report-export
download URL was unfetchable on real AWS (board m-0970).

It must also pin **virtual-hosted** addressing: the portal's CSP
``connect-src`` allows the virtual-hosted documents-bucket host
(``https://<bucket>.s3.<region>.amazonaws.com``) and the browser blocks any
other host before sending the presigned upload PUT (TM-1).
"""

from __future__ import annotations

from typing import Any
from urllib.parse import urlparse

import pytest

from project_management import config, deps

#: The portal CSP ``connect-src`` entry for the documents bucket
#: (``infra/lib/web-hosting-stack.ts:62,188`` — the deployed bucket and
#: region): the exact host the browser permits for the presigned upload PUT.
PORTAL_ALLOWED_DOCUMENTS_HOST = (
    "https://galaxy-dev-project-management-documents.s3.us-east-2.amazonaws.com"
)


@pytest.fixture(autouse=True)
def _reset_s3() -> Any:
    deps.reset()
    yield
    deps.reset()


def _capture_boto_client(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """Replace ``boto3.client`` with a recorder; return the kwargs log."""
    import boto3

    calls: list[dict[str, Any]] = []

    def fake_client(service: str, **kwargs: Any) -> Any:
        calls.append({"service": service, **kwargs})
        return object()

    monkeypatch.setattr(boto3, "client", fake_client)
    return calls


def test_s3_client_uses_regional_endpoint_url(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """PM-DEFECT-3: the lazy S3 client carries an explicit regional
    ``endpoint_url`` matching its ``region_name`` — the presigned download
    URL then signs against the regional host (no global-host/scope mismatch).
    """
    calls = _capture_boto_client(monkeypatch)
    monkeypatch.setenv("GALAXY_AWS_REGION", "us-east-2")

    deps.get_s3()

    assert len(calls) == 1
    call = calls[0]
    assert call["service"] == "s3"
    assert call["region_name"] == "us-east-2"
    assert call["endpoint_url"] == "https://s3.us-east-2.amazonaws.com"


def test_s3_endpoint_follows_configured_region(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The endpoint host tracks the configured region (env), never a stale
    hardcoded one."""
    calls = _capture_boto_client(monkeypatch)
    monkeypatch.delenv("GALAXY_AWS_REGION", raising=False)
    monkeypatch.setenv("AWS_REGION", "eu-west-1")

    deps.get_s3()

    call = calls[0]
    assert call["region_name"] == "eu-west-1"
    assert call["endpoint_url"] == "https://s3.eu-west-1.amazonaws.com"


def test_s3_presigned_put_uses_the_portal_allowed_virtual_hosted_host(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """TM-1: the presigned upload PUT the portal fetches must be on the exact
    virtual-hosted bucket host the portal CSP allows — a path-style URL
    (``https://s3.<region>.amazonaws.com/<bucket>/<key>``) is blocked by the
    browser before the request is sent. Signing is local, so dummy
    credentials suffice (no AWS call)."""
    monkeypatch.setenv("GALAXY_AWS_REGION", "us-east-2")
    monkeypatch.delenv("AWS_REGION", raising=False)
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setenv("AWS_EC2_METADATA_DISABLED", "true")

    s3 = deps.get_s3()
    url = s3.generate_presigned_url(
        "put_object",
        Params={
            "Bucket": "galaxy-dev-project-management-documents",
            "Key": "documents/staging/project/upload-1.pdf",
            "ContentType": "application/pdf",
        },
        ExpiresIn=900,
    )

    parsed = urlparse(str(url))
    assert f"{parsed.scheme}://{parsed.netloc}" == PORTAL_ALLOWED_DOCUMENTS_HOST
    assert parsed.path == "/documents/staging/project/upload-1.pdf"


def test_aws_region_defaults_to_us_east_2(monkeypatch: pytest.MonkeyPatch) -> None:
    """The region resolution: ``GALAXY_AWS_REGION`` → ``AWS_REGION`` → the
    deployed region default (the event-hub pattern)."""
    monkeypatch.delenv("GALAXY_AWS_REGION", raising=False)
    monkeypatch.delenv("AWS_REGION", raising=False)
    assert config.aws_region() == "us-east-2"

    monkeypatch.setenv("AWS_REGION", "eu-west-1")
    assert config.aws_region() == "eu-west-1"

    monkeypatch.setenv("GALAXY_AWS_REGION", "us-west-2")
    assert config.aws_region() == "us-west-2"


def _local_signing(monkeypatch: pytest.MonkeyPatch) -> None:
    """Dummy credentials for local presigning (no AWS call)."""
    monkeypatch.setenv("GALAXY_AWS_REGION", "us-east-2")
    monkeypatch.delenv("AWS_REGION", raising=False)
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setenv("AWS_EC2_METADATA_DISABLED", "true")


def test_every_presigned_url_through_the_seam_uses_the_portal_allowed_host(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """TM-1 (risk 1): pinning virtual-hosted addressing must hold for every
    presign through the seam — the upload PUT, the document content GET and
    the report export GET — so the hosted portal's CSP allows all three."""
    _local_signing(monkeypatch)
    s3 = deps.get_s3()
    bucket = "galaxy-dev-project-management-documents"
    cases = [
        (
            "put_object",
            "project-documents-staging/proj-1/upload-1.pdf",
            {"ContentType": "application/pdf"},
        ),
        (
            "get_object",
            "project-documents/proj-1/doc-1/v1",
            {
                "ResponseContentDisposition": 'attachment; filename="plan.pdf"',
                "ResponseContentType": "application/pdf",
            },
        ),
        ("get_object", "project-reports/proj-1/report-1.pdf", {}),
    ]

    for method, key, extra in cases:
        url = str(
            s3.generate_presigned_url(
                method,
                Params={"Bucket": bucket, "Key": key, **extra},
                ExpiresIn=900,
            )
        )
        parsed = urlparse(url)
        assert f"{parsed.scheme}://{parsed.netloc}" == PORTAL_ALLOWED_DOCUMENTS_HOST, (
            method
        )
        assert parsed.path == f"/{key}", method


def test_presigned_host_follows_the_configured_region(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The virtual-hosted documents host tracks the configured region, so
    the portal CSP host and the presigned host cannot drift apart."""
    monkeypatch.delenv("GALAXY_AWS_REGION", raising=False)
    monkeypatch.setenv("AWS_REGION", "eu-west-1")
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setenv("AWS_EC2_METADATA_DISABLED", "true")

    s3 = deps.get_s3()
    url = str(
        s3.generate_presigned_url(
            "put_object",
            Params={
                "Bucket": "galaxy-dev-project-management-documents",
                "Key": "project-documents-staging/proj-1/upload-2.pdf",
                "ContentType": "application/pdf",
            },
            ExpiresIn=900,
        )
    )
    parsed = urlparse(url)
    assert (
        parsed.netloc
        == "galaxy-dev-project-management-documents.s3.eu-west-1.amazonaws.com"
    )
    assert parsed.path == "/project-documents-staging/proj-1/upload-2.pdf"

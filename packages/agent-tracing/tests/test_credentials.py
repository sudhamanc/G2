"""Task 2.1 tests: resolve_credentials — bounded, fail-open, host-pinned (TM-LF-03).

Every failure case returns None + one value-free WARNING and never raises.
"""

import json
import logging
from typing import Any

import boto3
import pytest
from botocore.exceptions import ClientError

from galaxy_agent_tracing.config import TracingConfig
from galaxy_agent_tracing.credentials import resolve_credentials

SECRET_ID = "galaxy/langfuse"
PK = "pk-lf-test-public-0000"
SK = "sk-lf-test-secret-0000"
BASE_URL = "https://us.cloud.langfuse.com"

CRED_LOGGER = "galaxy_agent_tracing.credentials"


def _payload(
    public_key: str = PK, secret_key: str = SK, base_url: str = BASE_URL
) -> str:
    return json.dumps(
        {"publicKey": public_key, "secretKey": secret_key, "baseUrl": base_url}
    )


def _warnings(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [
        r
        for r in caplog.records
        if r.levelno == logging.WARNING and r.name == CRED_LOGGER
    ]


class _StubClient:
    """Test seam client: returns a fixed payload or raises a fixed error."""

    def __init__(
        self, *, payload: str | None = None, error: Exception | None = None
    ) -> None:
        self._payload = payload
        self._error = error

    def get_secret_value(self, *, SecretId: str) -> dict[str, Any]:
        if self._error is not None:
            raise self._error
        return {"SecretString": self._payload}


def test_success_moto() -> None:
    from moto import mock_aws

    with mock_aws():
        sm = boto3.client("secretsmanager", region_name="us-east-2")
        sm.create_secret(Name=SECRET_ID, SecretString=_payload())
        creds = resolve_credentials(TracingConfig())
        assert creds is not None
        assert creds.public_key == PK
        assert creds.secret_key == SK
        assert creds.base_url == BASE_URL


def test_missing_secret_returns_none_with_one_warning(
    caplog: pytest.LogCaptureFixture,
) -> None:
    from moto import mock_aws

    with mock_aws():
        boto3.client("secretsmanager", region_name="us-east-2")  # no secret created
        with caplog.at_level(logging.WARNING, logger=CRED_LOGGER):
            creds = resolve_credentials(TracingConfig())
    assert creds is None
    assert len(_warnings(caplog)) == 1


def test_access_denied_returns_none_with_one_warning(
    caplog: pytest.LogCaptureFixture,
) -> None:
    error = ClientError(
        error_response={
            "Error": {"Code": "AccessDeniedException", "Message": "denied"}
        },
        operation_name="GetSecretValue",
    )
    with caplog.at_level(logging.WARNING, logger=CRED_LOGGER):
        creds = resolve_credentials(TracingConfig(), client=_StubClient(error=error))
    assert creds is None
    warnings = _warnings(caplog)
    assert len(warnings) == 1
    assert "AccessDeniedException" in warnings[0].getMessage()


def test_malformed_json_returns_none_with_one_warning(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.WARNING, logger=CRED_LOGGER):
        creds = resolve_credentials(
            TracingConfig(), client=_StubClient(payload="this is not json")
        )
    assert creds is None
    assert len(_warnings(caplog)) == 1


def test_missing_field_returns_none_with_one_warning(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.WARNING, logger=CRED_LOGGER):
        creds = resolve_credentials(
            TracingConfig(), client=_StubClient(payload=json.dumps({"publicKey": PK}))
        )
    assert creds is None
    assert len(_warnings(caplog)) == 1


def test_http_base_url_returns_none_with_one_warning(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.WARNING, logger=CRED_LOGGER):
        creds = resolve_credentials(
            TracingConfig(),
            client=_StubClient(
                payload=_payload(base_url="http://us.cloud.langfuse.com")
            ),
        )
    assert creds is None
    assert len(_warnings(caplog)) == 1


def test_disallowed_host_returns_none_with_one_warning(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # TM-LF-03: a compromised secret cannot redirect trace data to an
    # arbitrary HTTPS endpoint.
    with caplog.at_level(logging.WARNING, logger=CRED_LOGGER):
        creds = resolve_credentials(
            TracingConfig(),
            client=_StubClient(payload=_payload(base_url="https://evil.example.com")),
        )
    assert creds is None
    assert len(_warnings(caplog)) == 1


def test_allowed_hosts_constructor_seam_permits_override() -> None:
    config = TracingConfig(allowed_hosts=("evil.example.com",))
    creds = resolve_credentials(
        config,
        client=_StubClient(payload=_payload(base_url="https://evil.example.com")),
    )
    assert creds is not None
    assert creds.base_url == "https://evil.example.com"


def test_wrong_key_prefixes_return_none(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.WARNING, logger=CRED_LOGGER):
        creds = resolve_credentials(
            TracingConfig(),
            client=_StubClient(payload=_payload(public_key="wrong-prefix-abc")),
        )
    assert creds is None
    assert len(_warnings(caplog)) == 1
    with caplog.at_level(logging.WARNING, logger=CRED_LOGGER):
        creds = resolve_credentials(
            TracingConfig(),
            client=_StubClient(payload=_payload(secret_key="wrong-prefix-abc")),
        )
    assert creds is None


def test_warning_never_contains_credential_values(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.WARNING, logger=CRED_LOGGER):
        resolve_credentials(
            TracingConfig(),
            client=_StubClient(payload=_payload(base_url="https://evil.example.com")),
        )
    text = caplog.text
    assert PK not in text
    assert SK not in text


def test_unexpected_exception_never_raises(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.WARNING, logger=CRED_LOGGER):
        creds = resolve_credentials(
            TracingConfig(), client=_StubClient(error=RuntimeError("boom"))
        )
    assert creds is None
    assert len(_warnings(caplog)) == 1


def test_empty_secret_string_returns_none(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.WARNING, logger=CRED_LOGGER):
        creds = resolve_credentials(TracingConfig(), client=_StubClient(payload=None))
    assert creds is None
    assert len(_warnings(caplog)) == 1

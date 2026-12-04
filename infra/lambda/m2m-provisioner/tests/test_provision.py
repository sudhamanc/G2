"""Unit tests for the M2M-provisioning custom resource (add-identity-access task 5.3).

Proves the task's verify criteria with fakes (no AWS, no boto3):
- get-or-create idempotency (re-running never duplicates the client or secret);
- the ``ClientSecret`` never appears in logs, the CFN response, or the returned
  value (threat model TM-06 / T-17).
"""

from __future__ import annotations

import json
import logging
from typing import Any

import pytest

from galaxy_m2m_provisioner.handler import lambda_handler
from galaxy_m2m_provisioner.provision import provision_m2m_client
from galaxy_m2m_provisioner.secrets_guard import (
    REDACTED,
    RedactionFilter,
    SecretLeakError,
    assert_no_secrets,
)

USER_POOL_ID = "us-east-2_pool123"
CLIENT_NAME = "galaxy-dev-m2m"
SECRET_NAME = "galaxy/dev/identity/m2m-client-secret"
# A deliberately secret-shaped value the fakes return: exactly 40 base64-alphabet
# characters (the AWS secret-access-key shape the payload guard rejects).
CLIENT_SECRET = "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY"


class FakeCognito:
    """In-memory ``cognito-idp`` fake recording every call."""

    def __init__(self, existing_clients: list[dict[str, Any]] | None = None) -> None:
        self.existing_clients: list[dict[str, Any]] = existing_clients or []
        self.client_secret = CLIENT_SECRET
        self.create_calls: list[dict[str, Any]] = []
        self.describe_calls: list[dict[str, Any]] = []
        self.list_calls: list[dict[str, Any]] = []
        self._seq = 0

    def list_user_pool_clients(self, **kwargs: Any) -> dict[str, Any]:
        self.list_calls.append(kwargs)
        return {"UserPoolClients": self.existing_clients}

    def create_user_pool_client(self, **kwargs: Any) -> dict[str, Any]:
        self.create_calls.append(kwargs)
        self._seq += 1
        client_id = f"m2m-client-id-{self._seq}"
        self.existing_clients.append(
            {"ClientName": kwargs["ClientName"], "ClientId": client_id}
        )
        return {
            "UserPoolClient": {
                "ClientId": client_id,
                "ClientSecret": self.client_secret,
            }
        }

    def describe_user_pool_client(self, **kwargs: Any) -> dict[str, Any]:
        self.describe_calls.append(kwargs)
        for client in self.existing_clients:
            if client["ClientId"] == kwargs["ClientId"]:
                return {
                    "UserPoolClient": {
                        "ClientId": client["ClientId"],
                        "ClientName": client["ClientName"],
                        "ClientSecret": self.client_secret,
                    }
                }
        raise ValueError("ResourceNotFoundException: client not found")


class FakeSecretsManager:
    """In-memory ``secretsmanager`` fake recording every call."""

    def __init__(self) -> None:
        self.secrets: dict[str, str] = {}
        self.create_calls: list[dict[str, Any]] = []
        self.describe_calls: list[dict[str, Any]] = []

    def describe_secret(self, **kwargs: Any) -> dict[str, Any]:
        self.describe_calls.append(kwargs)
        name = kwargs["SecretId"]
        if name not in self.secrets:
            raise ValueError("ResourceNotFoundException: secret not found")
        return {"Name": name}

    def create_secret(self, **kwargs: Any) -> dict[str, Any]:
        self.create_calls.append(kwargs)
        self.secrets[kwargs["Name"]] = str(kwargs["SecretString"])
        return {"Name": kwargs["Name"]}


def _provision(cognito: FakeCognito, sm: FakeSecretsManager) -> str:
    return provision_m2m_client(
        cognito,
        sm,
        user_pool_id=USER_POOL_ID,
        client_name=CLIENT_NAME,
        secret_name=SECRET_NAME,
    )


# ---------------------------------------------------------------- get-or-create


def test_creates_client_and_secret_when_absent() -> None:
    cognito, sm = FakeCognito(), FakeSecretsManager()
    client_id = _provision(cognito, sm)
    assert len(cognito.create_calls) == 1
    assert len(sm.create_calls) == 1
    assert sm.secrets[SECRET_NAME] == CLIENT_SECRET
    assert client_id.startswith("m2m-client-id-")


def test_idempotent_rerun_creates_no_duplicates() -> None:
    cognito, sm = FakeCognito(), FakeSecretsManager()
    first = _provision(cognito, sm)
    second = _provision(cognito, sm)
    assert first == second
    # The client is created exactly once across two runs...
    assert len(cognito.create_calls) == 1
    # ...and the secret is written exactly once (second run finds it present).
    assert len(sm.create_calls) == 1


def test_existing_client_is_not_recreated() -> None:
    cognito = FakeCognito(
        existing_clients=[{"ClientName": CLIENT_NAME, "ClientId": "existing"}]
    )
    sm = FakeSecretsManager()
    client_id = _provision(cognito, sm)
    assert client_id == "existing"
    assert cognito.create_calls == []
    # The secret is still created (it was absent), fetched from the existing client.
    assert len(sm.create_calls) == 1


def test_existing_secret_skips_cognito_fetch() -> None:
    cognito, sm = FakeCognito(), FakeSecretsManager()
    sm.secrets[SECRET_NAME] = "already-present"
    _provision(cognito, sm)
    # Secret present ⇒ nothing written, and the ClientSecret is never even read
    # from Cognito (minimised secret handling).
    assert sm.create_calls == []
    assert cognito.describe_calls == []


# ------------------------------------------------------------- secret hygiene


def test_secret_never_in_returned_value() -> None:
    cognito, sm = FakeCognito(), FakeSecretsManager()
    client_id = _provision(cognito, sm)
    assert CLIENT_SECRET not in client_id


def test_secret_never_logged(caplog: pytest.LogCaptureFixture) -> None:
    cognito, sm = FakeCognito(), FakeSecretsManager()
    # Attach the redaction filter to the provision logger (as the handler does
    # at the root) so the capture exercises the real log path.
    provision_logger = logging.getLogger("galaxy_m2m_provisioner.provision")
    provision_logger.addFilter(RedactionFilter())
    try:
        with caplog.at_level(logging.INFO):
            _provision(cognito, sm)
    finally:
        provision_logger.filters.remove(provision_logger.filters[-1])
    # The provision logic never logs the secret value (only client id / name).
    assert CLIENT_SECRET not in caplog.text


def test_redaction_filter_masks_sensitive_attribute() -> None:
    record = logging.LogRecord("t", logging.INFO, __file__, 1, "msg", (), None)
    record.client_secret = CLIENT_SECRET  # type: ignore[attr-defined]
    RedactionFilter().filter(record)
    assert record.client_secret == REDACTED  # type: ignore[attr-defined]


def test_assert_no_secrets_rejects_secret_shaped_payload() -> None:
    with pytest.raises(SecretLeakError):
        assert_no_secrets({"data": {"ClientSecret": CLIENT_SECRET}})
    # A clean payload (only a client id) passes.
    assert_no_secrets({"ClientId": "m2m-client-id-1"})


# ------------------------------------------------------------- CFN handler


def _create_event() -> dict[str, Any]:
    return {
        "RequestType": "Create",
        "ResponseURL": "",
        "StackId": "stack-id",
        "RequestId": "request-id",
        "LogicalResourceId": "M2MClient",
        "ResourceProperties": {
            "UserPoolId": USER_POOL_ID,
            "ClientName": CLIENT_NAME,
            "SecretName": SECRET_NAME,
        },
    }


def test_handler_create_returns_only_client_id(monkeypatch: pytest.MonkeyPatch) -> None:
    import galaxy_m2m_provisioner.handler as handler_mod

    cognito, sm = FakeCognito(), FakeSecretsManager()
    monkeypatch.setattr(handler_mod, "_client", lambda: (cognito, sm))

    response = lambda_handler(_create_event(), None)

    assert response["PhysicalResourceId"].startswith("m2m-client-id-")
    assert response["Data"]["ClientId"].startswith("m2m-client-id-")
    # The secret is never in the Data returned to CloudFormation.
    assert CLIENT_SECRET not in json.dumps(response)


def test_handler_delete_is_noop(monkeypatch: pytest.MonkeyPatch) -> None:
    import galaxy_m2m_provisioner.handler as handler_mod

    # Delete must not provision anything (no boto3 client is even built).
    monkeypatch.setattr(
        handler_mod,
        "_client",
        lambda: pytest.fail("Delete must not build boto3 clients"),
    )

    event = _create_event()
    event["RequestType"] = "Delete"
    event["PhysicalResourceId"] = "m2m-client-id-1"
    response = lambda_handler(event, None)

    assert response == {"PhysicalResourceId": "m2m-client-id-1"}

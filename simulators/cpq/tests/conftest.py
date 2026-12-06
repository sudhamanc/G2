"""Test configuration for the CPQ simulator suite.

Sets the environment the handlers read at import (region, fake credentials,
service name, auth config) and provides the ``api`` fixture: the real router
and handlers driven with **real RS256 JWTs** verified against a fake JWKS
client, a moto-backed run-state store, a fake target client, a fake token
provider and fake async-channel clients — no AWS, no network.
"""

from __future__ import annotations

import json
import os
import time
from typing import Any

os.environ.setdefault("GALAXY_ALLOW_TESTING_IMPORT", "1")
os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-2")
os.environ.setdefault("AWS_ACCESS_KEY_ID", "testing")
os.environ.setdefault("AWS_SECRET_ACCESS_KEY", "testing")
os.environ.setdefault("POWERTOOLS_SERVICE_NAME", "galaxy-cpq-simulator-test")
os.environ.setdefault("POWERTOOLS_METRICS_NAMESPACE", "galaxy-cpq-simulator-test")
os.environ.setdefault(
    "GALAXY_AUTH_ISSUER", "https://cognito-idp.us-east-2.amazonaws.com/pool-test"
)
os.environ.setdefault("GALAXY_AUTH_AUDIENCE", "client-web")
os.environ.setdefault(
    "GALAXY_AUTH_JWKS_URL",
    "https://cognito-idp.us-east-2.amazonaws.com/pool-test/.well-known/jwks.json",
)
os.environ.setdefault("IDEMPOTENCY_TABLE_NAME", "galaxy-idempotency-test")

import jwt as pyjwt
import pytest
from cpq_simulator import deps, router
from cpq_simulator.store import CpqSimulatorStore
from cpq_simulator.target_client import TargetResponse
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from galaxy_common import auth as auth_module
from galaxy_common.auth import Caller
from galaxy_common.testing import make_api_event

BASE = "/_sim/cpq"
ISSUER = os.environ["GALAXY_AUTH_ISSUER"]
JWKS_URL = os.environ["GALAXY_AUTH_JWKS_URL"]
STATE_TABLE = "cpq-simulator-state-test"
IDEMPOTENCY_TABLE = "galaxy-idempotency-test"

# --- a real RS256 key pair for the test tokens ---------------------------------

_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
PRIVATE_PEM = _KEY.private_bytes(
    encoding=serialization.Encoding.PEM,
    format=serialization.PrivateFormat.PKCS8,
    encryption_algorithm=serialization.NoEncryption(),
)
PUBLIC_PEM = (
    _KEY.public_key()
    .public_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    )
    .decode()
)


class FakeJWKSClient:
    """Returns the test public key for every token (the fake JWKS)."""

    def get_signing_key_from_jwt(self, token: str) -> Any:
        import types

        return types.SimpleNamespace(key=PUBLIC_PEM)


@pytest.fixture(scope="session", autouse=True)
def _install_fake_jwks() -> None:
    auth_module.reset_jwks_resolvers()
    auth_module._RESOLVERS[JWKS_URL] = auth_module._JwksResolver(
        JWKS_URL, client_factory=lambda url: FakeJWKSClient()
    )


def mint_token(
    *,
    sub: str,
    groups: list[str] | None = None,
    aud: str = "client-web",
    token_use: str = "access",
    client_id: str | None = None,
    expired: bool = False,
) -> str:
    """Mint an RS256 test token with the given claims."""
    now = int(time.time())
    claims: dict[str, Any] = {
        "sub": sub,
        "iss": ISSUER,
        "exp": now - 120 if expired else now + 3600,
        "iat": now - 60,
        "token_use": token_use,
    }
    if aud is not None:
        claims["aud"] = aud
    if groups is not None:
        claims["cognito:groups"] = groups
    if client_id is not None:
        claims["client_id"] = client_id
    return pyjwt.encode(claims, PRIVATE_PEM, algorithm="RS256")


ADMIN_TOKEN = mint_token(sub="admin-sub", groups=["admin"])
PM_TOKEN = mint_token(sub="pm-sub", groups=["customer-project-manager"])
# An M2M client-credentials token: sub == client_id, audience = its own client
# id — NOT the control API's audience (T-2: rejected 401 InvalidAudience).
M2M_TOKEN = mint_token(
    sub="client-cpq-m2m", aud="client-cpq-m2m", client_id="client-cpq-m2m"
)
EXPIRED_TOKEN = mint_token(sub="admin-sub", groups=["admin"], expired=True)

ADMIN = Caller(kind="user", subject="admin-sub", roles=("admin",))
PM = Caller(kind="user", subject="pm-sub", roles=("customer-project-manager",))


# --- fakes ----------------------------------------------------------------------


class FakeTargetClient:
    """Records calls; replays scripted responses or raises scripted errors."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        #: Queue of TargetResponse or Exception instances, consumed per call.
        self.script: list[Any] = []
        self.default = TargetResponse(
            201, {"@type": "ProductOrder", "id": "po-1", "state": "acknowledged"}
        )

    def _next(self) -> Any:
        return self.script.pop(0) if self.script else self.default

    def _record(self, kind: str, **kwargs: Any) -> Any:
        self.calls.append({"kind": kind, **kwargs})
        scripted = self._next()
        if callable(scripted):
            return scripted(**kwargs)
        if isinstance(scripted, Exception):
            raise scripted
        return scripted

    def post_product_order(self, base_url: str, **kwargs: Any) -> Any:
        return self._record("productOrder", base_url=base_url, **kwargs)

    def post_cancel_product_order(self, base_url: str, **kwargs: Any) -> Any:
        return self._record("cancelProductOrder", base_url=base_url, **kwargs)


class FakeSQS:
    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []

    def send_message(self, **kwargs: Any) -> dict[str, Any]:
        self.sent.append(kwargs)
        return {"MessageId": f"sqs-msg-{len(self.sent)}"}


class FakeEvents:
    def __init__(self) -> None:
        self.entries: list[dict[str, Any]] = []

    def put_events(self, **kwargs: Any) -> dict[str, Any]:
        self.entries.extend(kwargs.get("Entries", []))
        return {"Entries": [{"EventId": f"eb-event-{len(self.entries)}"}]}


class FakeSecrets:
    def __init__(self, secret: str = "SENTINEL-CLIENT-SECRET") -> None:
        self.secret = secret
        self.reads: list[str] = []

    def get_secret_value(self, SecretId: str) -> dict[str, Any]:
        self.reads.append(SecretId)
        return {"SecretString": self.secret}


class Api:
    """Drives the router like API Gateway would and decodes the response."""

    def call(
        self,
        method: str,
        path: str,
        body: Any = None,
        *,
        query: str = "",
        headers: dict[str, str] | None = None,
        token: str | None = ADMIN_TOKEN,
        raw_body: str | None = None,
    ) -> tuple[int, Any, dict[str, str]]:
        all_headers: dict[str, str] = dict(headers or {})
        if token is not None:
            all_headers["Authorization"] = f"Bearer {token}"
        event = make_api_event(
            method=method,
            path=path if path.startswith(BASE) else f"{BASE}{path}",
            headers=all_headers,
            body=raw_body if raw_body is not None else body,
            query_string=query,
        )
        result = router.handler(event, None)
        payload = json.loads(result["body"]) if result.get("body") else None
        return result["statusCode"], payload, result["headers"]


@pytest.fixture(autouse=True)
def _reset_deps() -> Any:
    deps.reset()
    yield
    deps.reset()


@pytest.fixture
def api(monkeypatch: pytest.MonkeyPatch) -> Any:
    """The full handler stack over moto tables with fakes for every seam."""
    import boto3
    from moto import mock_aws

    with mock_aws():
        dynamodb = boto3.resource("dynamodb", region_name="us-east-2")
        dynamodb.create_table(
            TableName=STATE_TABLE,
            KeySchema=[
                {"AttributeName": "pk", "KeyType": "HASH"},
                {"AttributeName": "sk", "KeyType": "RANGE"},
            ],
            AttributeDefinitions=[
                {"AttributeName": "pk", "AttributeType": "S"},
                {"AttributeName": "sk", "AttributeType": "S"},
                {"AttributeName": "entity", "AttributeType": "S"},
                {"AttributeName": "created_at", "AttributeType": "N"},
            ],
            GlobalSecondaryIndexes=[
                {
                    "IndexName": "gsi1",
                    "KeySchema": [
                        {"AttributeName": "entity", "KeyType": "HASH"},
                        {"AttributeName": "created_at", "KeyType": "RANGE"},
                    ],
                    "Projection": {"ProjectionType": "ALL"},
                }
            ],
            BillingMode="PAY_PER_REQUEST",
        )
        dynamodb.create_table(
            TableName=IDEMPOTENCY_TABLE,
            KeySchema=[{"AttributeName": "id", "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": "id", "AttributeType": "S"}],
            BillingMode="PAY_PER_REQUEST",
        )
        deps.set_store(CpqSimulatorStore(STATE_TABLE))
        target = FakeTargetClient()
        deps.set_target_client(target)
        deps.set_token_provider(lambda: "SENTINEL-TOKEN")
        sqs = FakeSQS()
        deps.set_sqs(sqs)
        events = FakeEvents()
        deps.set_events(events)
        deps.set_sleep(lambda _seconds: None)
        # The SSRF guard's DNS seam: every hostname resolves to a public
        # address (the guard's range checks still run on the answer).
        monkeypatch.setattr(
            "socket.getaddrinfo",
            lambda host, port, *args, **kwargs: [
                (2, 1, 6, "", ("93.184.216.34", port or 443))
            ],
        )
        yield Api(), target, sqs, events, dynamodb

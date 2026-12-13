"""Shared test helpers for the CPQ simulator suite (not a conftest).

Lives in a uniquely-named module so the CPQ and order-intake-stub suites can be
collected in one pytest run without their ``conftest`` modules colliding on
``sys.path``. Holds the RS256 test key pair, token minting, the verified
principals, the fake seams and the ``Api`` driver; ``conftest.py`` wires them
into pytest fixtures.
"""

from __future__ import annotations

import json
import os
import time
from typing import Any

import jwt as pyjwt
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from galaxy_common.auth import Caller
from galaxy_common.testing import make_api_event

from cpq_simulator import router
from cpq_simulator.target_client import TargetResponse

BASE = "/_sim/cpq"
#: The TMF651 Agreement read surface's base path (a second base path on the
#: same Lambda; ``Api.call`` passes it through un-prefixed).
AGREEMENT_BASE = "/tmf-api/agreementManagement/v5"
#: The agreement read surface's API key the tests present (the fake secrets
#: client returns it; the router reads it from ``deps.get_secrets()``).
AGREEMENT_API_KEY = "SENTINEL-AGREEMENT-API-KEY"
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
        # The control API paths are relative to /_sim/cpq; the TMF651 agreement
        # read surface paths are absolute (a second base path on the same
        # Lambda) and pass through un-prefixed.
        if path.startswith(AGREEMENT_BASE):
            full_path = path
        elif path.startswith(BASE):
            full_path = path
        else:
            full_path = f"{BASE}{path}"
        event = make_api_event(
            method=method,
            path=full_path,
            headers=all_headers,
            body=raw_body if raw_body is not None else body,
            query_string=query,
        )
        result = router.handler(event, None)
        payload = json.loads(result["body"]) if result.get("body") else None
        return result["statusCode"], payload, result["headers"]

    def agreement_call(
        self,
        method: str,
        path: str,
        *,
        query: str = "",
        api_key: str | None = AGREEMENT_API_KEY,
        headers: dict[str, str] | None = None,
    ) -> tuple[int, Any, dict[str, str]]:
        """Drive a TMF651 agreement read surface request (``X-Api-Key`` auth,
        no JWT). ``path`` is relative to the agreement base path."""
        all_headers: dict[str, str] = dict(headers or {})
        if api_key is not None:
            all_headers["X-Api-Key"] = api_key
        full_path = (
            path if path.startswith(AGREEMENT_BASE) else f"{AGREEMENT_BASE}{path}"
        )
        return self.call(
            method, full_path, query=query, headers=all_headers, token=None
        )

"""WSGI adapter factory for the fulfillment simulators (Cosmos + OSO).

Translates a WSGI request into an API Gateway (HTTP API v2) proxy event,
invokes the simulator shell's ``router.handler`` (the shared
``fulfillment_core.router.build_router(profile)`` engine) and translates the
proxy result back into a WSGI response — the ``cpq_simulator_wsgi.py``
pattern. This lets Schemathesis exercise the real handler code against
``contracts/openapi/simulators/{cosmos,oso}.yaml`` without AWS or a running
server.

The harness always runs a *healthy admin* configuration:

- a verified **admin** caller is injected in place of JWT verification (the
  JWT wiring itself is proven in ``packages/py-common/tests/test_auth.py``
  and ``packages/fulfillment-core/tests/test_router_auth.py``). The fake
  still answers a **missing** bearer token with the TMF 401 ``MissingToken``
  (the deployed behaviour), so the contract's 401 path is exercised for the
  missing-token case; tampered/expired/wrong-audience tokens are unreachable
  here by design (the token content is not verified);
- the run-state store is a moto-backed DynamoDB created by the contract
  test module's fixture (``create_state_table``);
- the vendor surface's ``X-Api-Key`` is served by a fake Secrets-Manager
  client (the sentinel value is an obvious test sentinel — the real key
  lives only in Secrets Manager);
- the callback-lane SQS sender and the sleep (the ``timeout`` hold and the
  injected latency) are fakes; the URL guard runs the **real**
  ``validate_callback_url`` with a fake resolver that answers a public
  address for any hostname — the https/host/IP-literal rules are enforced
  (a malformed or non-https ``callbackUrl`` is a correct 400, so the
  generated suite can never store a value the contract's ``format: uri``
  would reject), while the guard's real resolution behaviour (blocked
  ranges, fail-closed resolution) is exercised by ``tests/security/``;
- the contract document is served at ``/openapi.json`` so Schemathesis can
  load the spec through the same app (``from_wsgi``).

Per-module caller/auth-fake isolation (the m-0200 lesson): every harness
instance owns its ``authenticate`` injection and restores the previous one
on exit (``admin_caller()`` / ``caller(caller)`` context managers), so two
simulator suites — or another component's suite — can run in one process
without leaking fakes into each other.
"""

from __future__ import annotations

import base64
import contextlib
import http
import os
import sys
from collections.abc import Callable, Iterable, Iterator
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]

# Environment the handlers read at import — set BEFORE importing the shells.
os.environ.setdefault(
    "GALAXY_AUTH_ISSUER",
    "https://cognito-idp.us-east-2.amazonaws.com/pool-fulfillment-contract",
)
os.environ.setdefault("GALAXY_AUTH_AUDIENCE", "client-web")
os.environ.setdefault(
    "GALAXY_AUTH_JWKS_URL",
    "https://cognito-idp.us-east-2.amazonaws.com/pool-fulfillment-contract/.well-known/jwks.json",
)
os.environ.setdefault("AWS_ACCESS_KEY_ID", "testing")
os.environ.setdefault("AWS_SECRET_ACCESS_KEY", "testing")
os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-2")
os.environ.setdefault("POWERTOOLS_METRICS_NAMESPACE", "galaxy-fulfillment-contract")

from galaxy_common import auth as auth_module
from galaxy_common.auth import Caller

WSGIEnvironment = dict[str, Any]
StartResponse = Callable[[str, Iterable[tuple[str, str]]], None]

#: The sentinel vendor API key the fake secrets client serves. The real key
#: lives only in Secrets Manager (``galaxy/dev/<sys>-simulator/api-key``);
#: this value is an obvious test sentinel — never a real credential.
SENTINEL_API_KEY = "SENTINEL-FULFILLMENT-API-KEY-CONTRACT"
#: The sentinel secret ARN the router reads (the value is never in the ARN).
SENTINEL_API_KEY_ARN = (
    "arn:aws:secretsmanager:us-east-2:123456789012:secret:galaxy-dev-sentinel-contract"
)

#: The verified admin caller every contract request runs as (JWT is injected,
#: not verified — see the module docstring).
ADMIN_CALLER = Caller(
    kind="user",
    subject="admin-fulfillment-contract-sub",
    roles=("admin",),
    email="admin@example.com",
)

#: The non-admin caller (customer-project-manager role) for the auth matrix.
NON_ADMIN_CALLER = Caller(
    kind="user",
    subject="pm-fulfillment-contract-sub",
    roles=("customerProjectManager",),
    email="pm@example.com",
)


class FakeSecrets:
    """The Secrets Manager seam: serves the sentinel vendor API key."""

    def get_secret_value(self, *, SecretId: str) -> dict[str, Any]:
        return {"SecretString": SENTINEL_API_KEY}


def _public_resolver(host: str, port: int | None) -> list[tuple[Any, ...]]:
    """The URL guard's fake resolver seam: a public address for any
    hostname (the guard's blocked-range rules still apply to IP literals;
    the real resolution behaviour is exercised by ``tests/security/``)."""
    return [(2, 1, 6, "", ("93.184.216.34", 0))]


class FakeSQS:
    """The callback-lane SQS seam (records the fast-lane enqueues)."""

    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []

    def send_message(self, **kwargs: Any) -> dict[str, Any]:
        self.sent.append(kwargs)
        return {"MessageId": f"fulfillment-msg-{len(self.sent)}"}


class Harness:
    """One simulator's contract harness (profile + spec + state table)."""

    def __init__(
        self,
        *,
        system_id: str,
        src_path: Path,
        spec_path: Path,
        table_name: str,
    ) -> None:
        self.system_id = system_id
        self.src_path = src_path
        self.table_name = table_name
        self.spec_path = spec_path
        self._spec_body = spec_path.read_bytes()
        # Make the shell source importable (the CPQ harness convention — the
        # shells are not root dev-group members).
        sys.path.insert(0, str(src_path))
        os.environ["SIM_API_KEY_SECRET_ARN"] = SENTINEL_API_KEY_ARN
        self.profile = self._import_profile()
        os.environ["SIM_CALLBACK_QUEUE_URL"] = (
            "https://sqs.us-east-2.amazonaws.com/123456789012/"
            f"{self.system_id}-simulator-callbacks-contract"
        )
        self._install_fakes()

    def _import_profile(self) -> Any:
        if self.system_id == "cosmos":
            from cosmos_simulator.profile import COSMO_PROFILE

            return COSMO_PROFILE
        from oso_simulator.profile import OSO_PROFILE

        return OSO_PROFILE

    def _install_fakes(self) -> None:
        from fulfillment_core import deps
        from fulfillment_core.router import reset_api_key_cache
        from fulfillment_core.url_guard import validate_callback_url

        deps.reset()
        # The real guard with a fake resolver (a public address for any
        # hostname): the https/host/IP-literal rules are enforced, DNS is
        # not. The guard's real resolution behaviour is tests/security.
        deps.set_url_validator(
            lambda url: validate_callback_url(url, resolver=_public_resolver)
        )
        deps.set_secrets(FakeSecrets())
        self.sqs = FakeSQS()
        deps.set_sqs(self.sqs)
        self.holds: list[float] = []
        deps.set_sleeper(lambda seconds: self.holds.append(seconds))
        reset_api_key_cache()

    # -- store ----------------------------------------------------------------

    def make_store(self) -> Any:
        """The moto-backed store (the table must already exist)."""
        from fulfillment_core.store import FulfillmentStore

        return FulfillmentStore(self.table_name)

    def reset_harness(self) -> None:
        """Recreate the stateful fakes and clear the run state.

        Per-operation isolation: without this, one operation's writes leak
        into the next operation's generated cases (the module-scoped moto
        table persists across tests). The moto-backed table must already
        exist (the test module's fixture creates it).
        """
        self._install_fakes()
        from fulfillment_core import deps
        from fulfillment_core.history import reset
        from fulfillment_core.seed_data import default_config

        store = self.make_store()
        deps.set_store(store)
        # The reset clears every run item (WORK#/WORKIDX#/RECORD#/IDEM#/
        # FAILSEEN#) and restores the seeded state (callbackUrl preserved —
        # null in the harness, the fail-safe default).
        reset(store, self.profile, default_config=default_config())
        self.store = store

    # -- auth injection (per-module isolation — the m-0200 lesson) -----------

    @contextlib.contextmanager
    def caller(self, caller: Caller | None) -> Iterator[None]:
        """Stage ``caller`` as the verified principal for the block.

        ``None`` mirrors the deployed behaviour for a **missing** bearer
        token: no ``Authorization: Bearer …`` header raises the TMF 401
        ``MissingToken``. The token's *content* is not verified here —
        signature/expiry/audience validation is proven in the unit suites.
        """
        from galaxy_common.tmf import TmfApiError, TmfErrorKind

        handler_module = sys.modules["galaxy_common.handler"]
        previous = handler_module.authenticate

        def fake_authenticate(event: Any, config: Any) -> Caller:
            raw = event.get("headers") if isinstance(event, dict) else None
            lowered = (
                {str(k).lower(): str(v) for k, v in raw.items()}
                if isinstance(raw, dict)
                else {}
            )
            authorization = lowered.get("authorization", "")
            scheme, _, token = authorization.partition(" ")
            if scheme.lower() != "bearer" or not token.strip():
                # The deployed behaviour for a missing bearer token (the
                # token's *content* is not verified here — signature/expiry/
                # audience validation is proven in the unit suites).
                raise TmfApiError(TmfErrorKind.AUTHENTICATION, reason="MissingToken")
            if caller is None:
                raise TmfApiError(TmfErrorKind.AUTHENTICATION, reason="MissingToken")
            auth_module._current_caller.set(caller)
            return caller

        handler_module.authenticate = fake_authenticate  # type: ignore[attr-defined]
        try:
            yield
        finally:
            handler_module.authenticate = previous  # type: ignore[attr-defined]

    @contextlib.contextmanager
    def admin_caller(self) -> Iterator[None]:
        """The healthy-admin configuration (the contract suite's default)."""
        with self.caller(ADMIN_CALLER):
            yield

    # -- WSGI app ---------------------------------------------------------------

    def _proxy_event(self, environ: WSGIEnvironment) -> dict[str, Any]:
        """Build an API Gateway HTTP API v2 proxy event from the WSGI env."""
        headers = {
            key[len("HTTP_") :].replace("_", "-").lower(): value
            for key, value in environ.items()
            if key.startswith("HTTP_")
        }
        if "CONTENT_TYPE" in environ:
            headers["content-type"] = environ["CONTENT_TYPE"]
        body = environ.get("wsgi.input")
        body_str: str | None = None
        is_base64 = False
        if body is not None:
            try:
                length = int(environ.get("CONTENT_LENGTH") or 0)
            except ValueError:
                length = 0
            if length > 0:
                raw = body.read(length)
                try:
                    body_str = raw.decode("utf-8")
                except UnicodeDecodeError:
                    # Mirror API Gateway HTTP API: a request body that is not
                    # valid UTF-8 arrives base64-encoded.
                    body_str = base64.b64encode(raw).decode("ascii")
                    is_base64 = True
        event: dict[str, Any] = {
            "requestContext": {
                "http": {
                    "method": environ.get("REQUEST_METHOD", "GET"),
                    "path": environ.get("PATH_INFO", "/"),
                }
            },
            "headers": headers,
            "rawQueryString": environ.get("QUERY_STRING", ""),
            "body": body_str,
        }
        if is_base64:
            event["isBase64Encoded"] = True
        return event

    def _handler(self) -> Callable[[dict[str, Any], Any], dict[str, Any]]:
        if self.system_id == "cosmos":
            from cosmos_simulator.router import handler

            return handler
        from oso_simulator.router import handler

        return handler

    def app(
        self, environ: WSGIEnvironment, start_response: StartResponse
    ) -> Iterable[bytes]:
        """WSGI entrypoint: invoke the Lambda router and return its result.

        Also serves the contract document itself at ``/openapi.json`` so
        Schemathesis can load the spec through this app.
        """
        path = environ.get("PATH_INFO", "/")
        if path == "/openapi.json":
            start_response("200 OK", [("content-type", "application/yaml")])
            return [self._spec_body]
        result = self._handler()(self._proxy_event(environ), None)
        status_code = int(result["statusCode"])
        try:
            status_line = f"{status_code} {http.HTTPStatus(status_code).phrase}"
        except ValueError:
            status_line = f"{status_code} Status"
        headers = [
            (str(key), str(value))
            for key, value in (result.get("headers") or {}).items()
        ]
        start_response(status_line, headers)
        body = result.get("body") or ""
        return [body.encode("utf-8")]


def create_state_table(resource: Any, name: str) -> Any:
    """The simulator-state table shape (design §2): pk/sk STRING, GSI1
    ``records-by-time``, GSI2 ``callbacks-due``, on-demand."""
    resource.create_table(
        TableName=name,
        KeySchema=[
            {"AttributeName": "pk", "KeyType": "HASH"},
            {"AttributeName": "sk", "KeyType": "RANGE"},
        ],
        AttributeDefinitions=[
            {"AttributeName": "pk", "AttributeType": "S"},
            {"AttributeName": "sk", "AttributeType": "S"},
            {"AttributeName": "GSI1PK", "AttributeType": "S"},
            {"AttributeName": "GSI1SK", "AttributeType": "S"},
            {"AttributeName": "GSI2PK", "AttributeType": "S"},
            {"AttributeName": "GSI2SK", "AttributeType": "S"},
        ],
        GlobalSecondaryIndexes=[
            {
                "IndexName": "records-by-time",
                "KeySchema": [
                    {"AttributeName": "GSI1PK", "KeyType": "HASH"},
                    {"AttributeName": "GSI1SK", "KeyType": "RANGE"},
                ],
                "Projection": {"ProjectionType": "ALL"},
            },
            {
                "IndexName": "callbacks-due",
                "KeySchema": [
                    {"AttributeName": "GSI2PK", "KeyType": "HASH"},
                    {"AttributeName": "GSI2SK", "KeyType": "RANGE"},
                ],
                "Projection": {"ProjectionType": "ALL"},
            },
        ],
        BillingMode="PAY_PER_REQUEST",
    )
    return resource.Table(name)

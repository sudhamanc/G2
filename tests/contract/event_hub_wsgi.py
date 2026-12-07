"""WSGI adapter that serves the event-hub Lambda router over HTTP.

Translates a WSGI request into an API Gateway (HTTP API v2) proxy event,
invokes ``event_hub.router.handler`` and translates the proxy result back
into a WSGI response. This lets Schemathesis exercise the real handler code
against ``contracts/openapi/event-hub.yaml`` without AWS or a running server
(the ``identity_wsgi.py`` pattern).

The harness always runs a *healthy operator* configuration:

- a verified **operator** caller is injected in place of JWT verification
  (the JWT wiring itself is proven in ``packages/py-common/tests/test_auth.py``
  and ``test_handler.py``). The fake still answers a **missing** bearer token
  with the TMF 401 ``MissingToken`` (the deployed behaviour), so the contract's
  401 path is exercised for the missing-token case; tampered/expired/
  wrong-audience tokens are unreachable here by design (the token content is
  not verified) — they are covered by the unit suites (see README.md);
- the policy client is the service suite's fake that always returns ``ALLOW``
  (the deny/503 paths are covered by ``services/event-hub/tests/test_router.py``
  ``test_cedar_deny_is_403`` / ``test_policy_outage_fails_closed_503`` and
  ``test_publish.py::test_policy_outage_fails_closed``);
- DSQL is the in-memory ``FakeDSQL`` with the migrations' ``DEFAULT now()``
  columns applied on insert (the fake has no SQL defaults, so the harness
  adds them), plus in-memory EventBridge and SQS fakes and a fixed account
  id — every ``deps.py`` seam is faked;
- the idempotency table is a moto-backed DynamoDB created by the contract
  test module's session fixture.
"""

from __future__ import annotations

import base64
import http
import importlib.util
import os
import sys
from collections.abc import Callable, Iterable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parents[2]

# Make the service source and its test-only fakes importable without `uv sync`
# in the service (same convention as conftest.py for galaxy_health).
sys.path.insert(0, str(ROOT / "services" / "event-hub" / "src"))
sys.path.insert(0, str(ROOT / "services" / "event-hub" / "tests"))

# Environment the handlers read at import — set BEFORE importing event_hub.
os.environ.setdefault("GALAXY_ALLOW_TESTING_IMPORT", "1")
os.environ.setdefault(
    "GALAXY_AUTH_ISSUER", "https://cognito-idp.us-east-2.amazonaws.com/pool-contract"
)
os.environ.setdefault("GALAXY_AUTH_AUDIENCE", "client-web,client-m2m")
os.environ.setdefault("GALAXY_VP_POLICY_STORE_ID", "store-contract")
os.environ.setdefault("GALAXY_EVENT_BUS_NAME", "galaxy-events")
os.environ.setdefault("GALAXY_QUEUE_PREFIX", "galaxy-eventhub")
os.environ.setdefault("IDEMPOTENCY_TABLE_NAME", "galaxy-idempotency-contract")
os.environ.setdefault("AWS_ACCESS_KEY_ID", "testing")
os.environ.setdefault("AWS_SECRET_ACCESS_KEY", "testing")
os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-2")
os.environ.setdefault("POWERTOOLS_SERVICE_NAME", "galaxy-event-hub-contract")
# Powertools serializes the metric set once it reaches MAX_METRICS (100) and
# REQUIRES a namespace (SchemaValidationError otherwise -> a 500). The harness
# runs many requests per operation, so without this the handler's metrics
# 500 mid-suite (the identity-access contract harness hit the same).
os.environ.setdefault("POWERTOOLS_METRICS_NAMESPACE", "galaxy-event-hub-contract")
# The fail-closed toggle must never be set in a healthy configuration (TM-20).
os.environ.pop("GALAXY_POLICY_FORCE_FAIL", None)


def _load_service_fakes() -> Any:
    """Load the service suite's fakes (FakePolicyClient, FakeEventBridge,
    FakeSqs) under a unique module name.

    Importing ``services/event-hub/tests/conftest.py`` as ``conftest`` would
    collide with pytest's own conftest module of the same name, so it is
    loaded explicitly via importlib. The module's import-time side effects
    (env setdefaults, fixture definitions) are harmless here.
    """
    path = ROOT / "services" / "event-hub" / "tests" / "conftest.py"
    spec = importlib.util.spec_from_file_location("event_hub_service_fakes", path)
    if spec is None or spec.loader is None:  # pragma: no cover
        raise ImportError(f"cannot load {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules["event_hub_service_fakes"] = module
    spec.loader.exec_module(module)
    return module


_fakes = _load_service_fakes()

#: The service suite's scriptable policy fake (ALLOW by default; the
#: contract module swaps in a deny client to prove the 403 fail-closed path).
FakePolicyClient = _fakes.FakePolicyClient

from event_hub_fakedb import FakeDSQL, FakeDSQLProvider  # noqa: E402
from galaxy_common import auth as auth_module  # noqa: E402
from galaxy_common.auth import Caller  # noqa: E402
from event_hub_principals import OPERATOR  # noqa: E402

from event_hub import deps, router  # noqa: E402

WSGIEnvironment = dict[str, Any]
StartResponse = Callable[[str, Iterable[tuple[str, str]]], None]

#: The verified operator caller every contract request runs as (JWT is
#: injected, not verified — see module docstring).
CONTRACT_CALLER = OPERATOR

#: The fixed account id the queue/rule ARNs are built from (no STS call).
ACCOUNT_ID = "123456789012"


class ContractDSQL(FakeDSQL):
    """FakeDSQL with the migrations' ``DEFAULT now()`` columns applied.

    The in-memory fake has no SQL column defaults; real DSQL fills
    ``created_at`` (``DEFAULT now()``) on ``event_subscription`` and
    ``event_redrive_audit``. The harness applies them on insert so the
    serialized resources carry the contract-required timestamps and the
    ``ORDER BY created_at`` paging queries sort deterministically.
    """

    _DEFAULT_NOW: dict[str, tuple[str, ...]] = {
        "event_subscription": ("created_at",),
        "event_redrive_audit": ("created_at",),
    }

    def _insert(self, match: Any, params: tuple[Any, ...]) -> Any:
        result = super()._insert(match, params)
        table = match.group("table")
        defaults = self._DEFAULT_NOW.get(table)
        if defaults and self.tables.get(table):
            row = self.tables[table][-1]
            now = datetime.now(UTC)
            for column in defaults:
                row.setdefault(column, now)
        return result


_events: Any = None
_sqs: Any = None


def _install_fakes() -> None:
    """Wire the in-memory fakes into every ``deps.py`` seam."""
    global _events, _sqs
    conn = ContractDSQL()
    deps.set_provider(FakeDSQLProvider(conn))
    deps.set_vp_client(_fakes.FakePolicyClient())
    _events = _fakes.FakeEventBridge()
    _sqs = _fakes.FakeSqs()
    deps.set_events(_events)
    deps.set_sqs(_sqs)
    deps.set_account_id(ACCOUNT_ID)
    # The shared probe queue (CDK-provisioned in production) and the canary
    # delivery wiring: a registration's activation check observes the canary
    # on the probe queue (design › D1).
    from event_hub import config as _config

    _probe = _config.probe_queue_name()
    _sqs.seed_queue(_probe, tags={"owner": "event-hub", "project": "galaxy"})

    def _canary_sink(bodies: list[dict[str, Any]]) -> None:
        _sqs.seed_messages(
            _probe,
            [
                _sqs.message(f"canary-{index}", body)
                for index, body in enumerate(bodies)
            ],
        )

    _events.canary_sink = _canary_sink


def reset_harness() -> None:
    """Recreate the stateful fakes (fresh empty DSQL, EventBridge, SQS) so
    every contract test starts from a clean state.

    Per-operation isolation: without this, one operation's writes (created
    registrations, bus rules, idempotency records) leak into the next
    operation's generated cases and the suite's result depends on the run
    order. The caller injection is a one-time module patch, so it does not
    need resetting here.
    """
    _install_fakes()


def events_client() -> Any:
    """The current in-memory EventBridge fake (for direct-call assertions)."""
    return _events


def sqs_client() -> Any:
    """The current in-memory SQS fake (for direct-call assertions)."""
    return _sqs


def _inject_operator_caller() -> None:
    """Replace JWT verification with a fixed verified operator caller.

    ``tmf_handler`` calls ``galaxy_common.handler.authenticate`` after parsing;
    the fake stages the caller in the verified-caller contextvar exactly like
    the real one (the wiring is proven in py-common's test_auth/test_handler).

    It still mirrors the deployed behaviour for a **missing** bearer token:
    no ``Authorization: Bearer …`` header raises the TMF 401 ``MissingToken``
    (so the contract's 401 path and Schemathesis's negative-auth checks see
    the deployed behaviour). The token's *content* is not verified here —
    signature/expiry/audience validation is proven in py-common's unit suites.
    """
    from galaxy_common.tmf import TmfApiError, TmfErrorKind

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
            raise TmfApiError(TmfErrorKind.AUTHENTICATION, reason="MissingToken")
        auth_module._current_caller.set(CONTRACT_CALLER)
        return CONTRACT_CALLER

    auth_module_handler = sys.modules["galaxy_common.handler"]
    auth_module_handler.authenticate = fake_authenticate  # type: ignore[attr-defined]


_install_fakes()
_inject_operator_caller()

# The contract documents, served by the harness so Schemathesis can load the
# spec through the same app (from_wsgi). The event-hub contract cross-references
# identity-access.yaml (the established pattern); Schemathesis's WSGI loader
# resolves relative file refs against the process CWD, so the harness inlines
# the cross-file refs into the served copy (the on-disk contract stays the
# oracle — inlining is a transport detail only).


def _resolve_pointer(document: Any, pointer: str) -> Any:
    """Resolve a JSON pointer (``/components/schemas/Error``) in a document."""
    node = document
    for raw_segment in pointer.split("/"):
        segment = raw_segment.replace("~1", "/").replace("~0", "~")
        if isinstance(node, list):
            node = node[int(segment)]
        else:
            node = node[segment]
    return node


def _dereference(node: Any, doc: Any, cache: dict[str, Any], stack: set[str]) -> Any:
    """Recursively resolve every ``$ref`` in ``node`` against ``doc`` (internal
    ``#/…`` pointers) or its file (external ``file.yaml#/…`` pointers), so the
    served spec is self-contained. ``stack`` guards against ref cycles (a
    cyclic ref is left as-is — Schemathesis tolerates it)."""
    if isinstance(node, dict):
        reference = node.get("$ref")
        if isinstance(reference, str):
            if reference in stack:
                return dict(node)  # cyclic — leave the ref untouched
            stack = stack | {reference}
            if reference.startswith("#"):
                resolved = _dereference(
                    _resolve_pointer(doc, reference.lstrip("#/")), doc, cache, stack
                )
            else:
                file_name, _, pointer = reference.partition("#")
                if file_name not in cache:
                    cache[file_name] = yaml.safe_load(
                        (_SPEC_PATH.parent / file_name).read_text()
                    )
                source = cache[file_name]
                target = (
                    _resolve_pointer(source, pointer.lstrip("#/")) if pointer else source
                )
                # Content from another document: its internal refs resolve
                # against THAT document.
                resolved = _dereference(target, source, cache, stack)
            return resolved
        return {
            key: _dereference(value, doc, cache, stack) for key, value in node.items()
        }
    if isinstance(node, list):
        return [_dereference(item, doc, cache, stack) for item in node]
    return node


_SPEC_PATH = ROOT / "contracts" / "openapi" / "event-hub.yaml"
_SPEC_DOCUMENT = yaml.safe_load(_SPEC_PATH.read_text())
_SPEC_BODY = yaml.safe_dump(
    _dereference(_SPEC_DOCUMENT, _SPEC_DOCUMENT, {}, set()), sort_keys=False
).encode()


def _proxy_event(environ: WSGIEnvironment) -> dict[str, Any]:
    """Build an API Gateway HTTP API v2 proxy event from the WSGI environment."""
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
                # Mirror API Gateway HTTP API: a request body that is not valid
                # UTF-8 is delivered base64-encoded with isBase64Encoded=true.
                # The handler's parse_request decodes it and answers a TMF 400
                # for a body that is not valid JSON — a malformed body is a
                # client error, never a 500 (a strict .decode("utf-8") here
                # would raise UnicodeDecodeError and surface as ST101).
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


def app(environ: WSGIEnvironment, start_response: StartResponse) -> Iterable[bytes]:
    """WSGI entrypoint: invoke the Lambda router and return its proxy result.

    Also serves the contract documents (``/openapi.json`` for the event-hub
    contract, ``/identity-access.yaml`` for its cross-file ``$ref``s) so
    Schemathesis can load the spec through this app.
    """
    path = environ.get("PATH_INFO", "/")
    if path == "/openapi.json":
        start_response("200 OK", [("content-type", "application/yaml")])
        return [_SPEC_BODY]
    if path == "/identity-access.yaml":
        start_response("200 OK", [("content-type", "application/yaml")])
        return [_IDENTITY_SPEC_BODY]
    result = router.handler(_proxy_event(environ), None)
    status_code = int(result["statusCode"])
    try:
        status_line = f"{status_code} {http.HTTPStatus(status_code).phrase}"
    except ValueError:
        status_line = f"{status_code} Status"
    headers = [
        (str(key), str(value)) for key, value in (result.get("headers") or {}).items()
    ]
    start_response(status_line, headers)
    body = result.get("body") or ""
    return [body.encode("utf-8")]
"""WSGI adapter that serves the product-catalog Lambda router over HTTP.

Translates a WSGI request into an API Gateway (HTTP API v2) proxy event,
invokes ``product_catalog.router.handler`` and translates the proxy result
back into a WSGI response. This lets Schemathesis exercise the real handler
code against ``contracts/openapi/product-catalog.yaml`` without AWS or a
running server (the ``identity_wsgi.py`` pattern).

The harness runs a *healthy catalog-manager* configuration by default:

- a verified **catalogManager** caller is injected in place of JWT verification
  (the JWT wiring itself is proven in ``packages/py-common/tests/test_auth.py``
  and ``test_handler.py``). The fake still answers a **missing** bearer token
  with the TMF 401 ``MissingToken`` (the deployed behaviour), so the contract's
  401 path is exercised for the missing-token case; tampered/expired/wrong-
  audience tokens are unreachable here by design (the token content is not
  verified) — they are covered by the unit suites (see README.md);
- the policy client is a **scriptable** fake (``set_policy``): it returns
  ``ALLOW`` by default, and the contract test module scripts ``EXPLICIT_DENY``
  (→ 403) and a raise (→ 503 fail closed) for the explicit shape tests;
- DSQL is the service's in-memory fake (``services/product-catalog/tests/
  fakedb.py``, loaded under a unique module name so it cannot collide with
  the identity-access harness's ``fakedb``), seeded with a small inventory:
  one active version (with a constrained characteristic and a CFS link), one
  unreferenced draft, one test version and one draft referenced by a
  ``product_spec_usage`` row (the delete-guard 409 branch);
- the hub publisher is a fake that collects envelopes (the event leg is
  asserted from the collected envelopes and the outbox rows);
- the Secrets Manager seam is a sentinel fake (never reached — the publisher
  is faked, so the M2M token path is not exercised here; it is covered by
  ``services/product-catalog/tests/test_m2m.py``);
- the idempotency table is a moto-backed DynamoDB created by the contract
  test module's module-scoped fixture (its own table name, isolated from the
  identity harness's).
"""

from __future__ import annotations

import base64
import http
import importlib.util
import io
import os
import sys
import uuid
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]

# Make the service source importable without `uv sync` in the service (same
# convention as the identity harness). The service's test-only fakedb is
# loaded below under a UNIQUE module name — both services ship a
# ``tests/fakedb.py`` and a plain ``import fakedb`` would collide in one
# pytest process.
sys.path.insert(0, str(ROOT / "services" / "product-catalog" / "src"))

# Environment the handlers read at import — set BEFORE importing product_catalog.
os.environ.setdefault("GALAXY_ALLOW_TESTING_IMPORT", "1")
os.environ.setdefault(
    "GALAXY_AUTH_ISSUER", "https://cognito-idp.us-east-2.amazonaws.com/pool-contract"
)
os.environ.setdefault("GALAXY_AUTH_AUDIENCE", "client-web,client-product-catalog-m2m")
os.environ.setdefault("GALAXY_VP_POLICY_STORE_ID", "store-contract")
os.environ.setdefault("AWS_ACCESS_KEY_ID", "testing")
os.environ.setdefault("AWS_SECRET_ACCESS_KEY", "testing")
os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-2")
os.environ.setdefault("POWERTOOLS_SERVICE_NAME", "galaxy-product-catalog-contract")
# Powertools serializes the metric set once it reaches MAX_METRICS (100) and
# REQUIRES a namespace (SchemaValidationError otherwise -> a 500). The harness
# runs many requests per operation, so without this the handler's
# add_metric(...) 500s mid-suite.
os.environ.setdefault("POWERTOOLS_METRICS_NAMESPACE", "galaxy-product-catalog-contract")
# The fail-closed toggle must never be set in a healthy configuration.
os.environ.pop("GALAXY_POLICY_FORCE_FAIL", None)

# Load the service's in-memory DSQL fake under a unique module name (see the
# module docstring — a plain ``import fakedb`` collides with identity-access's).
_fakedb_path = (
    ROOT / "services" / "product-catalog" / "tests" / "product_catalog_fakedb.py"
)
_fakedb_spec = importlib.util.spec_from_file_location(
    "product_catalog_contract_fakedb", _fakedb_path
)
assert _fakedb_spec is not None and _fakedb_spec.loader is not None
_fakedb = importlib.util.module_from_spec(_fakedb_spec)
_fakedb_spec.loader.exec_module(_fakedb)

from galaxy_common import auth as auth_module
from galaxy_common.auth import Caller
from galaxy_common.policy import IsAuthorizedResult
from product_catalog import deps, router
from product_catalog.service_catalog_client import ArchetypeView, ModifierView

WSGIEnvironment = dict[str, Any]
StartResponse = Callable[[str, Iterable[tuple[str, str]]], None]

#: The verified catalogManager caller every contract request runs as by default
#: (JWT is injected, not verified — see module docstring).
CATALOG_MANAGER_CALLER = Caller(
    kind="user", subject="cm-contract-sub", roles=("catalogManager",)
)

#: A platform admin (approves promotions; not the catalogManager requester).
ADMIN_CALLER = Caller(kind="user", subject="admin-contract-sub", roles=("admin",))

# Fixed seed ids (stable across runs; the contract never asserts specific ids).
SPEC_ACTIVE_ID = uuid.UUID("6b1c2d3e-0000-4000-8000-000000000001")
SPEC_DRAFT_ID = uuid.UUID("6b1c2d3e-0000-4000-8000-000000000002")
SPEC_TEST_ID = uuid.UUID("6b1c2d3e-0000-4000-8000-000000000003")
SPEC_REFERENCED_ID = uuid.UUID("6b1c2d3e-0000-4000-8000-000000000004")
SPEC_LEGACY_ID = uuid.UUID("6b1c2d3e-0000-4000-8000-000000000005")
CHAR_ACTIVE_ID = uuid.UUID("4c7d8e9f-0000-4000-8000-000000000001")
LINK_ACTIVE_ID = uuid.UUID("9d2e3f4a-0000-4000-8000-000000000001")
SEED_TS = datetime(2026, 12, 5, 10, 0, 0, tzinfo=UTC)

#: The declaration for archetype ``managed-hardware-service`` (all eight
#: modifiers, normalised by modifier code — design › Seed catalogue).
MANAGED_HARDWARE_DECLARATIONS: list[dict[str, Any]] = [
    {"modifier": "billingModel", "value": "flatRecurring"},
    {"modifier": "buildRequired", "value": "no"},
    {"modifier": "delivery", "value": "onNet"},
    {"modifier": "equipmentOwnership", "value": "rental"},
    {"modifier": "highAvailability", "value": "no"},
    {"modifier": "install", "value": "self"},
    {"modifier": "quantitySeat", "minimum": 1, "maximum": 50},
    {"modifier": "siteBound", "value": "yes"},
]

#: ``pure-service`` applies billingModel, quantitySeat and highAvailability.
PURE_SERVICE_DECLARATIONS: list[dict[str, Any]] = [
    {"modifier": "billingModel", "value": "usage"},
    {"modifier": "highAvailability", "value": "no"},
    {"modifier": "quantitySeat", "minimum": 1, "maximum": 10},
]

#: ``dedicated-connectivity`` applies six modifiers (install pro).
DEDICATED_DECLARATIONS: list[dict[str, Any]] = [
    {"modifier": "billingModel", "value": "flatRecurring"},
    {"modifier": "buildRequired", "value": "no"},
    {"modifier": "delivery", "value": "onNet"},
    {"modifier": "highAvailability", "value": "no"},
    {"modifier": "install", "value": "pro"},
    {"modifier": "siteBound", "value": "yes"},
]

_ALL_MODIFIER_CODES = (
    "siteBound",
    "equipmentOwnership",
    "delivery",
    "buildRequired",
    "billingModel",
    "install",
    "highAvailability",
    "quantitySeat",
)


class _ScriptedPolicyClient:
    """Policy client with a scriptable decision (healthy harness: ALLOW).

    ``set_policy(decision=...)`` scripts an ``EXPLICIT_DENY`` (→ 403) and
    ``set_policy(raises=...)`` scripts an unavailable policy service (→ 503
    fail closed). The default is an explicit ALLOW.
    """

    def __init__(self) -> None:
        self.decision = "ALLOW"
        self.raises: Exception | None = None
        self.calls: list[dict[str, Any]] = []

    def is_authorized(
        self,
        *,
        policy_store_id: str,
        principal: dict[str, Any],
        action: dict[str, Any],
        resource: dict[str, Any],
        context: dict[str, Any],
        entities: list[dict[str, Any]] | None,
    ) -> IsAuthorizedResult:
        self.calls.append(
            {
                "policy_store_id": policy_store_id,
                "principal": principal,
                "action": action,
                "resource": resource,
                "context": context,
                "entities": entities,
            }
        )
        if self.raises is not None:
            raise self.raises
        return IsAuthorizedResult(decision=self.decision)


class _FakePublisher:
    """Collects published envelopes; satisfies the ``Publisher`` protocol."""

    def __init__(self) -> None:
        self.published: list[dict[str, Any]] = []

    def publish(self, envelope: dict[str, Any]) -> None:
        self.published.append(envelope)


class _FakeSecrets:
    """Sentinel Secrets Manager client (never reached — the publisher is faked)."""


def _modifier_views() -> tuple[ModifierView, ...]:
    """The eight active baseline modifier definitions (design › Seed catalogue)."""
    return (
        ModifierView(
            code="siteBound", status="active", value_type="enumerated",
            allowed_values=("yes", "no"),
        ),
        ModifierView(
            code="equipmentOwnership", status="active", value_type="enumerated",
            allowed_values=("rental", "byo", "purchase"),
        ),
        ModifierView(
            code="delivery", status="active", value_type="enumerated",
            allowed_values=("onNet", "offNet", "partner", "external"),
        ),
        ModifierView(
            code="buildRequired", status="active", value_type="enumerated",
            allowed_values=("yes", "no"),
        ),
        ModifierView(
            code="billingModel", status="active", value_type="enumerated",
            allowed_values=(
                "flatRecurring", "tiered", "perSeat", "usage", "oneTime", "milestone",
            ),
        ),
        ModifierView(
            code="install", status="active", value_type="enumerated",
            allowed_values=("self", "pro", "takeover", "none"),
        ),
        ModifierView(
            code="highAvailability", status="active", value_type="enumerated",
            allowed_values=("yes", "no"),
        ),
        ModifierView(
            code="quantitySeat", status="active", value_type="integer",
            minimum=1, maximum=10000,
        ),
    )  # fmt: skip


class _FakeServiceCatalogClient:
    """Fake archetype/modifier registry port (scriptable views and failures).

    Records every call (forwarded headers are asserted by the contract tests)
    and fails both methods with a scripted exception (→ 503 naming the
    archetype and modifier registry). Tests may mutate ``archetypes`` /
    ``modifiers`` to script a retired archetype/modifier view.
    """

    def __init__(self) -> None:
        self.archetypes: dict[str, ArchetypeView] = {
            "managed-hardware-service": ArchetypeView(
                code="managed-hardware-service",
                status="active",
                applicable_modifiers=_ALL_MODIFIER_CODES,
                ponr_milestone="Service activated",
            ),
            "pure-service": ArchetypeView(
                code="pure-service",
                status="active",
                applicable_modifiers=("billingModel", "quantitySeat", "highAvailability"),
                ponr_milestone="Service activated",
            ),
            "dedicated-connectivity": ArchetypeView(
                code="dedicated-connectivity",
                status="active",
                applicable_modifiers=(
                    "siteBound", "delivery", "buildRequired", "billingModel",
                    "install", "highAvailability",
                ),
                ponr_milestone="Handoff complete",
            ),
        }
        self.modifiers: tuple[ModifierView, ...] = _modifier_views()
        self.error: Exception | None = None
        self.archetype_calls: list[dict[str, Any]] = []
        self.modifier_calls: list[dict[str, Any]] = []

    def get_archetype(
        self,
        code: str,
        *,
        authorization: str,
        correlation_id: str | None = None,
        traceparent: str | None = None,
    ) -> ArchetypeView | None:
        self.archetype_calls.append(
            {
                "code": code,
                "authorization": authorization,
                "correlation_id": correlation_id,
                "traceparent": traceparent,
            }
        )
        if self.error is not None:
            raise self.error
        return self.archetypes.get(code)

    def list_active_modifiers(
        self,
        *,
        authorization: str,
        correlation_id: str | None = None,
        traceparent: str | None = None,
    ) -> tuple[ModifierView, ...]:
        self.modifier_calls.append(
            {
                "authorization": authorization,
                "correlation_id": correlation_id,
                "traceparent": traceparent,
            }
        )
        if self.error is not None:
            raise self.error
        return self.modifiers

    def set_error(self, error: Exception | None) -> None:
        self.error = error

    def set_archetype(self, view: ArchetypeView) -> None:
        self.archetypes[view.code] = view

    def set_modifier(self, view: ModifierView) -> None:
        self.modifiers = tuple(
            view if existing.code == view.code else existing
            for existing in self.modifiers
        )


def _seed(conn: Any) -> None:
    """Seed the small inventory the handlers (and the contract examples) use.

    - ``SPEC_ACTIVE_ID`` — an **active** version 1 of the family
      "OTT Security + DIA Bundle" with the constrained ``bandwidthMbps``
      characteristic and one CFS link (the contract's running example);
    - ``SPEC_DRAFT_ID`` — an unreferenced **draft** (the delete-success path);
    - ``SPEC_TEST_ID`` — a **test** version 2 of the "Connectivity DIA" family
      (the activation/event path);
    - ``SPEC_REFERENCED_ID`` — a **draft** referenced by a
      ``product_spec_usage`` row (the delete-guard 409 branch; the usage
      writer arrives with change 4 — the row is the fixed seam).
    """
    conn.seed(
        "product_specification",
        [
            {
                "id": str(SPEC_ACTIVE_ID),
                "family_key": "ott-security-dia-bundle",
                "family_name": "OTT Security + DIA Bundle",
                "version_number": 1,
                "name": "OTT Security + DIA Bundle",
                "description": "Enterprise bundle: OTT security cameras plus dedicated internet access.",
                "lifecycle_status": "active",
                "archetype_code": "managed-hardware-service",
                "modifiers": MANAGED_HARDWARE_DECLARATIONS,
                "created_at": SEED_TS,
                "updated_at": SEED_TS,
            },
            {
                "id": str(SPEC_DRAFT_ID),
                "family_key": "connectivity-dia",
                "family_name": "Connectivity DIA",
                "version_number": 1,
                "name": "Connectivity DIA",
                "description": "Dedicated internet access, single site.",
                "lifecycle_status": "draft",
                "archetype_code": "pure-service",
                "modifiers": PURE_SERVICE_DECLARATIONS,
                "created_at": SEED_TS,
                "updated_at": SEED_TS,
            },
            {
                "id": str(SPEC_TEST_ID),
                "family_key": "connectivity-dia",
                "family_name": "Connectivity DIA",
                "version_number": 2,
                "name": "Connectivity DIA",
                "description": "Dedicated internet access, multi-site.",
                "lifecycle_status": "test",
                "archetype_code": "pure-service",
                "modifiers": PURE_SERVICE_DECLARATIONS,
                "created_at": SEED_TS,
                "updated_at": SEED_TS,
            },
            {
                "id": str(SPEC_REFERENCED_ID),
                "family_key": "referenced-family",
                "family_name": "Referenced Family",
                "version_number": 1,
                "name": "Referenced Family Spec",
                "description": "Referenced by an in-flight order.",
                "lifecycle_status": "draft",
                "archetype_code": "pure-service",
                "modifiers": PURE_SERVICE_DECLARATIONS,
                "created_at": SEED_TS,
                "updated_at": SEED_TS,
            },
        ],
    )
    conn.seed(
        "product_characteristic",
        [
            {
                "id": str(CHAR_ACTIVE_ID),
                "specification_id": str(SPEC_ACTIVE_ID),
                "name": "bandwidthMbps",
                "value_type": "integer",
                "required": True,
                "min_cardinality": 1,
                "max_cardinality": 1,
                "value_constraints": {"minValue": 10, "maxValue": 1000},
            },
        ],
    )
    conn.seed(
        "product_service_link",
        [
            {
                "id": str(LINK_ACTIVE_ID),
                "specification_id": str(SPEC_ACTIVE_ID),
                "service_specification_id": "ss-ott-security",
                "service_specification_href": None,
                "role": "CFS",
                "created_at": SEED_TS,
            },
        ],
    )
    conn.seed(
        "product_spec_usage",
        [{"specification_id": str(SPEC_REFERENCED_ID)}],
    )


# Module-level harness state (recreated by :func:`reset_harness`).
_conn: Any = None
_policy: _ScriptedPolicyClient | None = None
_publisher: _FakePublisher | None = None
_caller: Caller = CATALOG_MANAGER_CALLER
_registry: _FakeServiceCatalogClient | None = None


def _install_fakes() -> None:
    """Wire the in-memory DSQL, policy client, publisher, secrets and the
    fake archetype/modifier registry into the seams, and seed the inventory."""
    global _conn, _policy, _publisher, _caller, _registry
    _conn = _fakedb.FakeDSQL()
    _seed(_conn)
    _policy = _ScriptedPolicyClient()
    _publisher = _FakePublisher()
    _caller = CATALOG_MANAGER_CALLER
    _registry = _FakeServiceCatalogClient()
    deps.set_provider(_fakedb.FakeDSQLProvider(_conn))
    deps.set_vp_client(_policy)
    deps.set_publisher(_publisher)
    deps.set_secrets(_FakeSecrets())
    deps.set_service_catalog_client(_registry)


def reset_harness() -> None:
    """Recreate the stateful fakes (fresh seeded DSQL, policy, publisher) so
    every contract test starts from a clean inventory.

    Per-operation isolation: without this, one operation's writes (created
    specifications, outbox rows, idempotency records) leak into the next
    operation's generated cases and the suite's result depends on run order.
    """
    _install_fakes()


def set_policy(decision: str | None = None, raises: Exception | None = None) -> None:
    """Script the policy fake's next decisions (contract shape tests).

    ``decision="EXPLICIT_DENY"`` → the mutation answers a TMF 403;
    ``raises=<exception>`` → the policy service is unavailable → TMF 503
    (fail closed). ``reset_harness()`` restores the default ALLOW.
    """
    assert _policy is not None
    if decision is not None:
        _policy.decision = decision
    if raises is not None:
        _policy.raises = raises


def published_envelopes() -> list[dict[str, Any]]:
    """The envelopes the fake hub publisher collected (event-leg assertions)."""
    assert _publisher is not None
    return _publisher.published


def dsql() -> Any:
    """The current in-memory DSQL connection (outbox-row assertions)."""
    assert _conn is not None
    return _conn


def set_caller(caller: Caller | None) -> None:
    """The verified caller every subsequent request runs as (shape tests)."""
    global _caller
    _caller = CATALOG_MANAGER_CALLER if caller is None else caller


def registry() -> _FakeServiceCatalogClient:
    """The current fake archetype/modifier registry (call log + scripting)."""
    assert _registry is not None
    return _registry


def set_registry_error(error: Exception | None) -> None:
    """Script a registry outage (both port calls raise → 503 naming it)."""
    assert _registry is not None
    _registry.set_error(error)


def set_archetype_view(view: ArchetypeView) -> None:
    """Script one archetype definition view (e.g. a retired archetype)."""
    assert _registry is not None
    _registry.set_archetype(view)


def set_modifier_view(view: ModifierView) -> None:
    """Script one modifier definition view (e.g. a retired modifier)."""
    assert _registry is not None
    _registry.set_modifier(view)


def seed_legacy_spec() -> str:
    """Seed an active legacy version *without* a declaration (VS-ADV-1 / R-3).

    Not part of the default seed: it is used only by the legacy-row test, so
    the Schemathesis conformance run never sees a schema-violating legacy row
    (the contract declares ``archetype``/``modifiers`` required on read).
    """
    conn = dsql()
    conn.seed(
        "product_specification",
        [
            {
                "id": str(SPEC_LEGACY_ID),
                "family_key": "legacy-family",
                "family_name": "Legacy Family",
                "version_number": 1,
                "name": "Legacy Spec",
                "description": "An active version created before declarations.",
                "lifecycle_status": "active",
                "environment": "dev",
                "created_at": SEED_TS,
                "updated_at": SEED_TS,
            }
        ],
    )
    return str(SPEC_LEGACY_ID)


def _inject_caller() -> None:
    """Replace JWT verification with a fixed verified caller.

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
        auth_module._current_caller.set(_caller)
        return _caller

    handler_module = sys.modules["galaxy_common.handler"]
    handler_module.authenticate = fake_authenticate  # type: ignore[attr-defined]


_install_fakes()
_inject_caller()

# The contract document, served by the harness at /openapi.json so
# Schemathesis can load the spec through the same app (from_wsgi).
_SPEC_PATH = ROOT / "contracts" / "openapi" / "product-catalog.yaml"
_SPEC_BODY = _SPEC_PATH.read_bytes()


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

    Also serves the contract document itself at ``/openapi.json`` so
    Schemathesis can load the spec through this app.
    """
    path = environ.get("PATH_INFO", "/")
    if path == "/openapi.json":
        start_response("200 OK", [("content-type", "application/yaml")])
        return [_SPEC_BODY]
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


# --------------------------------------------------------------------------
# Direct-call helper for the explicit (non-Schemathesis) shape tests
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class CallResult:
    """The outcome of one harness call: status, headers and parsed body."""

    status: int
    headers: dict[str, str]
    body: Any  # parsed JSON (dict/list) or None when the body is empty

    @property
    def json(self) -> Any:
        return self.body


def call(
    method: str,
    path: str,
    *,
    headers: dict[str, str] | None = None,
    json_body: Any = None,
    raw_body: str | None = None,
    content_type: str = "application/json",
) -> CallResult:
    """Invoke the harness app directly and return the parsed result.

    ``path`` may carry a query string (``/productSpecification?limit=2``).
    ``json_body`` is serialized to JSON; ``raw_body`` sends a literal body
    (for malformed-JSON cases). The default headers carry a bearer token (the
    harness injects the caller); pass ``headers={"Authorization": ""}`` or
    omit it via ``auth=False``-style by sending no bearer to exercise 401.
    """
    import json as _json

    query = ""
    if "?" in path:
        path, _, query = path.partition("?")

    if raw_body is not None:
        payload = raw_body.encode("utf-8")
    elif json_body is not None:
        payload = _json.dumps(json_body).encode("utf-8")
    else:
        payload = b""

    environ: WSGIEnvironment = {
        "REQUEST_METHOD": method.upper(),
        "PATH_INFO": path,
        "QUERY_STRING": query,
        "wsgi.input": io.BytesIO(payload),
    }
    all_headers = {"Authorization": "Bearer contract-token"}
    if headers:
        all_headers.update(headers)
    for key, value in all_headers.items():
        if value is None:
            continue
        environ["HTTP_" + key.upper().replace("-", "_")] = value
    if payload:
        environ["CONTENT_TYPE"] = content_type
        environ["CONTENT_LENGTH"] = str(len(payload))

    captured: dict[str, Any] = {}

    def start_response(
        status_line: str, response_headers: Iterable[tuple[str, str]]
    ) -> None:
        captured["status_line"] = status_line
        captured["headers"] = list(response_headers)

    chunks = list(app(environ, start_response))
    body_bytes = b"".join(chunks)
    status = int(captured["status_line"].split(" ", 1)[0])
    response_headers = {str(k).lower(): str(v) for k, v in captured.get("headers", [])}
    parsed: Any = None
    if body_bytes:
        parsed = _json.loads(body_bytes.decode("utf-8"))
    return CallResult(status=status, headers=response_headers, body=parsed)

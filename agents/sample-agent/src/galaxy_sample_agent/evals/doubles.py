"""Deterministic evaluation doubles (task 5.1 of add-agent-runtime-and-mcp-gateway).

Design › Evaluation harness format › Doubles and design › Test design hooks
(threat-model B14 / E-1 / VI-1 / H-2). The deterministic evaluation mode runs
the real ``auth``, ``profile``, gate, ``GatewayMcpClient``, gateway-guard and
audit paths; only the external collaborators are doubled here:

* :class:`ScriptedLlm` — an ADK ``BaseLlm`` emitting the case's scripted tool
  calls and final text instead of a provider call;
* :class:`LocalGateway` — an in-process ``ThreadingHTTPServer`` on
  ``127.0.0.1:0`` implementing ``initialize`` / ``tools/list`` / ``tools/call``
  over MCP streamable HTTP from the four allowlist-pruned tool documents. Its
  ``tools/call`` path simulates the gateway's ``CUSTOM_JWT`` authorizer and
  ``passRequestHeaders``, runs the **real** ``gateway_guard.interceptor``
  REQUEST handler, invokes the component double with the transformed headers,
  then runs the real RESPONSE handler. Loopback only; no production exposure;
* :class:`FakeModelRegistry` — the delivered binding lookup and resolution
  statuses and reasons (``AgentNotBound``, ``ProfileNotFound``,
  ``ProfileDeactivated``, ``SecretReferenceMissing``, ``RegistryUnavailable``,
  ``RegistryUnauthorized``) plus scripted failure legs;
* :class:`FakeSecrets` — the seed secret store (``test-secret-value`` for the
  ``fast`` reference; the runtime M2M client secret);
* :class:`FakeTokenEndpoint` — a loopback Cognito-shaped token endpoint serving
  the JWKS and the client-credentials grant, minting verifiable RS256 user and
  runtime tokens;
* :class:`InMemoryPolicyClient` — the delivered Cedar matrix;
  :class:`MemoryAuditSink` — the append-only audit sink seam;
* the component doubles :class:`FakeProductCatalog` and
  :class:`FakeNotifications` (re-exported from :mod:`galaxy_sample_agent.evals.fake_components`).

Test-only: this module is imported by the evaluation harness and tests, never
by the runtime entry or the gateway guard.
"""

from __future__ import annotations

import base64
import copy
import json
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from collections.abc import AsyncGenerator, Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Final, Literal, Self, cast

import jwt
from botocore.exceptions import ClientError
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from google.adk.models.base_llm import BaseLlm
from google.adk.models.llm_request import LlmRequest
from google.adk.models.llm_response import LlmResponse
from google.genai import types
from pydantic import Field, model_validator

from galaxy_sample_agent.auth import (
    AuthConfig,
    AuthenticationError,
    verify_access_token,
)
from galaxy_sample_agent.evals.fake_components import (
    ComponentDouble,
    ComponentResponse,
    FakeNotifications,
    FakeProductCatalog,
    RecordedRequest,
    TransportTimeout,
)
from galaxy_sample_agent.gateway_guard import interceptor
from galaxy_sample_agent.gateway_guard.config import GuardConfig
from galaxy_sample_agent.runtime import gateway_client, m2m, profile
from galaxy_sample_agent.runtime.permission import IsAuthorizedResult

__all__ = [
    "ALLOWLISTED_TOOL_DOCUMENTS",
    "DANGLING_SECRET_ARN",
    "EVAL_ISSUER",
    "EVAL_M2M_CLIENT_SECRET",
    "EVAL_M2M_SECRET_NAME",
    "EVAL_RUNTIME_CLIENT_ID",
    "EVAL_SECRET_VALUE",
    "EVAL_WEB_CLIENT_ID",
    "FAST_SECRET_ARN",
    "ComponentResponse",
    "FakeModelRegistry",
    "FakeNotifications",
    "FakeProductCatalog",
    "FakeProfile",
    "FakeSecrets",
    "FakeTokenEndpoint",
    "GatewayRecord",
    "InMemoryPolicyClient",
    "LocalGateway",
    "MemoryAuditSink",
    "RecordedRequest",
    "ScriptedLlm",
    "TransportTimeout",
    "default_profiles",
    "default_secrets",
    "default_tool_documents",
]

#: Evaluation Cognito-shaped identity values (test-only, not a deployed pool).
EVAL_ISSUER: Final = "https://cognito-idp.us-east-2.amazonaws.com/us-east-2_eval"
EVAL_WEB_CLIENT_ID: Final = "eval-web-client"
EVAL_RUNTIME_CLIENT_ID: Final = "eval-runtime-client"

#: The runtime M2M client secret path (name only; the value below is a test
#: sentinel, never a provisioned secret).
EVAL_M2M_SECRET_NAME: Final = m2m.M2M_SECRET_NAME
EVAL_M2M_CLIENT_SECRET: Final = "eval-m2m-client-secret-value"

#: The seed model-provider credential value (design › Test design hooks).
EVAL_SECRET_VALUE: Final = "test-secret-value"
#: The ``fast`` profile's secret reference (design › Evaluation harness format).
FAST_SECRET_ARN: Final = (
    "arn:aws:secretsmanager:us-east-2:123456789012:secret:galaxy-model-anthropic-d4e5f6"
)
#: The ``dangling`` profile's secret reference: active profile, absent secret.
DANGLING_SECRET_ARN: Final = (
    "arn:aws:secretsmanager:us-east-2:123456789012:secret:galaxy-model-dangling-a1b2c3"
)

#: Value and key patterns (mirror the guard's correlation/idempotency rules).
_HEADER_VALUE_RE: Final = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
_TOOL_NAME_RE: Final = re.compile(r"^[A-Za-z0-9_.\-]{1,128}$")

#: The MCP protocol version pinned in the gateway stack (2025-03-26).
_MCP_PROTOCOL_VERSION: Final = gateway_client.MCP_PROTOCOL_VERSION

#: The four allowlist-pruned tool documents (two targets). They mirror the
#: generated target documents: the product-catalog target exposes the three
#: catalog tools; the notifications target exposes exactly the closed,
#: caller-scoped ``list_my_notifications`` (five inputs,
#: ``additionalProperties: false``). Every other operation is absent.
ALLOWLISTED_TOOL_DOCUMENTS: Final[tuple[dict[str, Any], ...]] = (
    {
        "name": "listProductSpecification",
        "description": (
            "List product specifications\n\n"
            "Returns a paginated list of product specification versions. Supports "
            "`offset` / `limit` paging, `fields=` attribute selection and filtering "
            "by `lifecycleStatus`, `name`, `environment` and `archetype` (all exact "
            "match; combinable). Authentication only — any caller with a valid access "
            "token may read the catalog."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "archetype": {
                    "type": "string",
                    "description": "Filter the collection by declared archetype code (exact match).",
                    "minLength": 1,
                    "maxLength": 64,
                    "pattern": "^[a-z][a-z0-9-]{0,63}$",
                },
                "environment": {
                    "type": "string",
                    "description": "Filter the collection by environment (exact match).",
                    "enum": ["dev", "test", "prod"],
                },
                "fields": {
                    "type": "string",
                    "description": "Comma-separated list of attributes to include in each item (TMF630 attribute selection).",
                },
                "lifecycleStatus": {
                    "type": "string",
                    "description": "Filter the collection by lifecycle state (exact match).",
                    "enum": ["draft", "test", "active", "retired"],
                },
                "limit": {
                    "type": "integer",
                    "description": "Maximum number of items to return (TMF630 paging).",
                    "minimum": 1,
                    "maximum": 1000,
                },
                "name": {
                    "type": "string",
                    "description": "Filter the collection by specification name (exact match).",
                    "minLength": 1,
                },
                "offset": {
                    "type": "integer",
                    "description": "Zero-based index of the first item of the page (TMF630 paging).",
                    "minimum": 0,
                },
            },
        },
    },
    {
        "name": "getProductSpecification",
        "description": (
            "Read one product specification version\n\n"
            "Returns the product specification version with the given id, including "
            "its characteristic definitions and service-specification links. An "
            "unknown id is rejected with a TMF-shaped `404`. Authentication only — "
            "any caller with a valid access token may read the catalog."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "fields": {
                    "type": "string",
                    "description": "Comma-separated list of attributes to include in each item (TMF630 attribute selection).",
                },
                "id": {
                    "type": "string",
                    "description": "The product specification version id.",
                    "minLength": 1,
                },
            },
            "required": ["id"],
        },
    },
    {
        "name": "updateProductSpecification",
        "description": (
            "Merge-patch a specification — content edits and lifecycle transitions\n\n"
            "Updates the specification with `application/merge-patch+json`. The "
            "payload is **closed** against the explicit mutable-field allowlist; "
            "`lifecycleStatus` carries the lifecycle transition (`draft -> test`, "
            "`test -> active`, `active -> retired`). Every successful transition "
            "publishes exactly one `ProductSpecificationStateChangeEvent`. The "
            "`Idempotency-Key` header is optional; when present a duplicate "
            "submission returns the original result. Requires the `catalogManager` "
            "role (Cedar, fail closed)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "archetype": {
                    "type": "string",
                    "description": "The new declared archetype code (content edit; editable only while `draft`/`test`).",
                    "minLength": 1,
                    "maxLength": 64,
                    "pattern": "^[a-z][a-z0-9-]{0,63}$",
                },
                "characteristics": {
                    "type": "array",
                    "description": "The full replacement set of characteristic definitions (content edit).",
                    "items": {"type": "object"},
                },
                "description": {
                    "type": "string",
                    "description": "Human-readable description (content edit).",
                },
                "id": {
                    "type": "string",
                    "description": "The product specification version id.",
                    "minLength": 1,
                },
                "lifecycleStatus": {
                    "type": "string",
                    "description": "The target lifecycle state. Only the allowed transitions succeed.",
                    "enum": ["draft", "test", "active", "retired"],
                },
                "modifiers": {
                    "type": "array",
                    "description": "The full replacement set of modifier declarations (content edit).",
                    "items": {
                        "type": "object",
                        "properties": {
                            "modifier": {"type": "string"},
                            "value": {"type": "string"},
                            "minimum": {"type": "integer"},
                            "maximum": {"type": "integer"},
                        },
                        "required": ["modifier"],
                        "additionalProperties": False,
                    },
                },
                "name": {
                    "type": "string",
                    "description": "The specification name (content edit).",
                    "minLength": 1,
                },
                "serviceLinks": {
                    "type": "array",
                    "description": "The full replacement set of service-specification links (content edit).",
                    "items": {
                        "type": "object",
                        "properties": {
                            "role": {"type": "string", "enum": ["CFS", "RFS"]},
                            "serviceSpecification": {
                                "type": "object",
                                "properties": {
                                    "@type": {"type": "string"},
                                    "id": {"type": "string"},
                                    "href": {"type": "string"},
                                },
                            },
                        },
                        "required": ["role", "serviceSpecification"],
                    },
                },
                "validFrom": {
                    "type": "string",
                    "description": "The new lower effective bound (content edit; date-time).",
                },
                "validTo": {
                    "type": "string",
                    "description": "The new upper effective bound (content edit; date-time).",
                },
            },
            "required": ["id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "list_my_notifications",
        "description": (
            "List the calling user's notifications\n\n"
            "Returns a page of the **authenticated caller's own** notifications, "
            "newest first. The recipient is always the token subject — there is no "
            "recipient parameter and no way to name another user: a caller asking "
            "for another user's notifications simply gets their own (possibly empty) "
            "list, so cross-user reads are structurally impossible. Supports "
            "`offset` / `limit` paging and filtering by `unread` (boolean — the "
            "bell's filter), `category` and `orderId`. Only `in-app` rows are listed."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "category": {
                    "type": "string",
                    "description": "Filter by notification category.",
                    "enum": [
                        "jeopardy",
                        "milestone-reached",
                        "po-sent",
                        "task-due",
                        "overdue",
                        "at-risk",
                    ],
                },
                "limit": {
                    "type": "integer",
                    "description": "Maximum number of items to return (TMF630 paging).",
                    "minimum": 1,
                    "maximum": 1000,
                },
                "offset": {
                    "type": "integer",
                    "description": "Zero-based index of the first item of the page (TMF630 paging).",
                    "minimum": 0,
                },
                "orderId": {
                    "type": "string",
                    "description": "Filter by the referenced product order id.",
                    "minLength": 1,
                },
                "unread": {
                    "type": "boolean",
                    "description": "When `true`, return only unread notifications.",
                },
            },
            "additionalProperties": False,
        },
    },
)


def default_tool_documents() -> list[dict[str, Any]]:
    """Fresh copies of the four allowlist-pruned tool documents."""
    return [copy.deepcopy(tool) for tool in ALLOWLISTED_TOOL_DOCUMENTS]


# ---------------------------------------------------------------------------
# ScriptedLlm: the case's scripted tool calls and final text
# ---------------------------------------------------------------------------


def _script_content(entry: Any) -> types.Content:
    """Convert one script entry into the model's ``types.Content`` turn."""
    if isinstance(entry, types.Content):
        return entry
    if isinstance(entry, str):
        return types.Content(role="model", parts=[types.Part(text=entry)])
    if isinstance(entry, Mapping):
        if "tool_call" in entry:
            tool_call = entry["tool_call"]
            if not isinstance(tool_call, Mapping):
                raise ValueError("script tool_call must be an object")
            name = tool_call.get("name")
            arguments = tool_call.get("arguments", {})
            if not isinstance(name, str) or not name.strip():
                raise ValueError("script tool_call needs a non-empty name")
            if not isinstance(arguments, Mapping):
                raise ValueError("script tool_call arguments must be an object")
            return types.Content(
                role="model",
                parts=[
                    types.Part(
                        function_call=types.FunctionCall(
                            name=name, args=dict(arguments)
                        )
                    )
                ],
            )
        if "final_text" in entry:
            final_text = entry["final_text"]
            if not isinstance(final_text, str):
                raise ValueError("script final_text must be a string")
            return types.Content(role="model", parts=[types.Part(text=final_text)])
    raise ValueError("script entry must carry 'tool_call' or 'final_text'")


class ScriptedLlm(BaseLlm):
    """An ADK ``BaseLlm`` emitting the case's scripted turns.

    ``script`` is the case's scripted sequence: each entry is
    ``{"tool_call": {"name": ..., "arguments": {...}}}`` or
    ``{"final_text": "..."}`` (a ``types.Content``, a string or an exception to
    raise is also accepted). The n-th call of the model emits the n-th entry;
    an exhausted script yields the final text ``"done"``. ``requests`` records
    every ``LlmRequest`` so evaluations can inspect the prompt prefix and the
    offered tool declarations.
    """

    model: str = "scripted"
    script: list[Any] = Field(default_factory=list)
    requests: list[LlmRequest] = Field(default_factory=list)
    usage: Any = None

    @model_validator(mode="after")
    def _validate_script(self) -> ScriptedLlm:
        for entry in self.script:
            if isinstance(entry, BaseException):
                continue
            _script_content(entry)
        return self

    async def generate_content_async(
        self, llm_request: LlmRequest, stream: bool = False
    ) -> AsyncGenerator[LlmResponse]:
        self.requests.append(llm_request)
        index = len(self.requests) - 1
        if index < len(self.script):
            entry = self.script[index]
            if isinstance(entry, BaseException):
                raise entry
            content = _script_content(entry)
        else:
            content = types.Content(role="model", parts=[types.Part(text="done")])
        yield LlmResponse(content=content, usage_metadata=self.usage)


# ---------------------------------------------------------------------------
# FakeModelRegistry: delivered resolution/binding statuses and reasons
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class FakeProfile:
    """One model-registry profile seed (design › Evaluation harness format).

    ``state`` is ``active`` (resolves), ``inactive`` (409
    ``ProfileDeactivated``) or ``gone`` (deleted out of band, 404
    ``ProfileNotFound``). The ``dangling`` seed is an active profile whose
    ``secret_reference`` is absent from :class:`FakeSecrets`.
    """

    name: str
    provider: str = "anthropic"
    #: A public address literal (no DNS lookup) — deterministic mode never
    #: calls a provider, so the endpoint and model id are placeholders only.
    base_url: str = "https://93.184.216.34"
    model_id: str = "eval-model-haiku"
    auth_type: str = "apiKey"
    secret_reference: str = FAST_SECRET_ARN
    timeout_seconds: int = 30
    max_tokens: int = 2048
    fallback_profile_name: str | None = None
    state: Literal["active", "inactive", "gone"] = "active"


def default_profiles() -> dict[str, FakeProfile]:
    """The seed profile set (design › Test design hooks)."""
    return {
        "fast": FakeProfile(name="fast"),
        "reasoning": FakeProfile(name="reasoning", fallback_profile_name="fast"),
        "off": FakeProfile(name="off", state="inactive"),
        "dangling": FakeProfile(name="dangling", secret_reference=DANGLING_SECRET_ARN),
        "gone": FakeProfile(name="gone", state="gone"),
    }


def default_bindings() -> dict[str, str]:
    """The seed binding: ``sample-agent -> fast`` (``unbound-agent`` absent)."""
    return {"sample-agent": "fast"}


class FakeModelRegistry:
    """In-process model-registry HTTP double (the ``set_http`` seam).

    Implements the two endpoints the runtime reads on every request:
    ``GET .../agentModelBinding?agent=<agent>&limit=1`` (zero rows ⇒
    ``AgentNotBound``) and ``GET .../modelProfileResolution/<name>`` (404
    ``ProfileNotFound``; 409 ``ProfileDeactivated`` for an inactive profile).
    Nothing is cached: ``bind`` / ``unbind`` / ``deactivate`` apply on the very
    next lookup. ``script`` queues a raw :class:`RegistryResponse` (for example
    503/401) or an exception for the next request to exercise the registry
    error legs. Every request is recorded in ``requests``.
    """

    def __init__(
        self,
        *,
        profiles: Mapping[str, FakeProfile] | None = None,
        bindings: Mapping[str, str] | None = None,
    ) -> None:
        self.profiles: dict[str, FakeProfile] = (
            dict(default_profiles()) if profiles is None else dict(profiles)
        )
        self.bindings: dict[str, str] = (
            dict(default_bindings()) if bindings is None else dict(bindings)
        )
        self.requests: list[dict[str, Any]] = []
        self._scripted: list[profile.RegistryResponse | BaseException] = []
        self._lock = threading.RLock()

    def bind(self, agent: str, profile_name: str) -> None:
        """Bind ``agent`` to ``profile_name`` (visible on the next lookup)."""
        with self._lock:
            self.bindings[agent] = profile_name

    def unbind(self, agent: str) -> None:
        """Remove ``agent``'s binding (visible on the next lookup)."""
        with self._lock:
            self.bindings.pop(agent, None)

    def set_state(self, profile_name: str, state: str) -> None:
        """Change a profile's state (``active``/``inactive``/``gone``)."""
        if state not in ("active", "inactive", "gone"):
            raise ValueError(f"unknown profile state {state!r}")
        with self._lock:
            current = self.profiles.get(profile_name)
            if current is None:
                raise KeyError(profile_name)
            self.profiles[profile_name] = replace(
                current, state=cast(Literal["active", "inactive", "gone"], state)
            )

    def deactivate(self, profile_name: str) -> None:
        """Deactivate a profile (409 ``ProfileDeactivated`` on the next lookup)."""
        self.set_state(profile_name, "inactive")

    def script(self, outcome: profile.RegistryResponse | BaseException) -> None:
        """Queue one scripted response or exception for the next request."""
        with self._lock:
            self._scripted.append(outcome)

    def __call__(
        self,
        method: str,
        url: str,
        headers: Mapping[str, str],
        timeout_s: float,
    ) -> profile.RegistryResponse:
        """Answer one model-registry HTTP request as the delivered API does."""
        with self._lock:
            self.requests.append(
                {
                    "method": method,
                    "url": url,
                    "headers": dict(headers),
                    "timeout_s": timeout_s,
                }
            )
            if self._scripted:
                outcome = self._scripted.pop(0)
                if isinstance(outcome, BaseException):
                    raise outcome
                return outcome
        if method != "GET":
            return profile.RegistryResponse(status=405, body="")
        parsed = urllib.parse.urlparse(url)
        path = parsed.path
        if path.endswith("/agentModelBinding"):
            agent = urllib.parse.parse_qs(parsed.query).get("agent", [""])[0]
            binding = self.bindings.get(agent)
            rows = (
                [{"agent": agent, "profileName": binding}]
                if binding is not None
                else []
            )
            return profile.RegistryResponse(status=200, body=json.dumps(rows))
        marker = "/modelProfileResolution/"
        if marker in path:
            name = urllib.parse.unquote(path.rsplit(marker, 1)[1])
            profile_record = self.profiles.get(name)
            if profile_record is None or profile_record.state == "gone":
                return profile.RegistryResponse(
                    status=404, body=json.dumps({"reason": "ProfileNotFound"})
                )
            if profile_record.state == "inactive":
                return profile.RegistryResponse(
                    status=409, body=json.dumps({"reason": "ProfileDeactivated"})
                )
            payload = {
                "profileName": profile_record.name,
                "provider": profile_record.provider,
                "baseUrl": profile_record.base_url,
                "modelId": profile_record.model_id,
                "authType": profile_record.auth_type,
                "secretReference": profile_record.secret_reference,
                "timeoutSeconds": profile_record.timeout_seconds,
                "maxTokens": profile_record.max_tokens,
                "fallbackProfileName": profile_record.fallback_profile_name,
            }
            return profile.RegistryResponse(status=200, body=json.dumps(payload))
        return profile.RegistryResponse(status=404, body="")


# ---------------------------------------------------------------------------
# FakeSecrets: the seed secret store
# ---------------------------------------------------------------------------


def default_secrets() -> dict[str, str]:
    """Seed secrets: ``test-secret-value`` for the ``fast`` reference plus the
    runtime M2M client secret (both test sentinels)."""
    return {
        FAST_SECRET_ARN: EVAL_SECRET_VALUE,
        EVAL_M2M_SECRET_NAME: EVAL_M2M_CLIENT_SECRET,
    }


class FakeSecrets:
    """In-memory Secrets Manager double (the ``set_secrets`` seam).

    Returns the stored secret string for a reference; a missing reference
    raises the boto3 ``ResourceNotFoundException`` so the real
    :class:`galaxy_sample_agent.runtime.secrets_cache.SecretsCache` maps it to
    ``SecretReferenceMissing``, and ``unavailable = True`` raises a store
    failure mapped to ``SecretStoreUnavailable``. Every read is recorded in
    ``calls`` (the reference only, never a value).
    """

    def __init__(self, secrets: Mapping[str, str] | None = None) -> None:
        self._secrets: dict[str, str] = (
            dict(default_secrets()) if secrets is None else dict(secrets)
        )
        self.unavailable = False
        self.calls: list[str] = []
        self._lock = threading.RLock()

    def __call__(self, reference: str) -> str:
        """Return the secret string for ``reference`` or raise."""
        with self._lock:
            self.calls.append(reference)
            if self.unavailable:
                raise RuntimeError("secret store unavailable")
            value = self._secrets.get(reference)
            if value is None:
                raise ClientError(
                    {
                        "Error": {
                            "Code": "ResourceNotFoundException",
                            "Message": "secret not found",
                        }
                    },
                    "GetSecretValue",
                )
            return value

    def add(self, reference: str, value: str) -> None:
        """Store a secret value under ``reference``."""
        with self._lock:
            self._secrets[reference] = value

    def remove(self, reference: str) -> None:
        """Remove a secret (the next read raises ``ResourceNotFoundException``)."""
        with self._lock:
            self._secrets.pop(reference, None)


# ---------------------------------------------------------------------------
# FakeTokenEndpoint: loopback Cognito-shaped JWKS + token endpoint
# ---------------------------------------------------------------------------


def _b64url_uint(value: int) -> str:
    byte_length = max(1, (value.bit_length() + 7) // 8)
    return (
        base64.urlsafe_b64encode(value.to_bytes(byte_length, "big"))
        .rstrip(b"=")
        .decode("ascii")
    )


class _TokenEndpointHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    endpoint: FakeTokenEndpoint


class _TokenEndpointHandler(BaseHTTPRequestHandler):
    """Loopback JWKS (``GET``) and client-credentials grant (``POST``)."""

    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: Any) -> None:
        return

    def do_GET(self) -> None:
        server = self.server
        if not isinstance(server, _TokenEndpointHTTPServer):
            self._send_json(500, {"error": "internal"})
            return
        path = self.path.split("?", 1)[0]
        if path in ("/.well-known/jwks.json", "/jwks.json"):
            self._send_json(200, {"keys": [server.endpoint.jwk]})
            return
        self._send_json(404, {"error": "not_found"})

    def do_POST(self) -> None:
        server = self.server
        if not isinstance(server, _TokenEndpointHTTPServer):
            self._send_json(500, {"error": "internal"})
            return
        endpoint = server.endpoint
        if self.path.split("?", 1)[0] != "/oauth2/token":
            self._send_json(404, {"error": "not_found"})
            return
        raw_length = self.headers.get("Content-Length", "0") or "0"
        try:
            length = int(raw_length)
        except ValueError:
            length = 0
        raw_body = self.rfile.read(length) if length > 0 else b""
        form = urllib.parse.parse_qs(raw_body.decode("utf-8", errors="replace"))
        grant_type = form.get("grant_type", [""])[0]
        client_id = form.get("client_id", [""])[0]
        client_secret = form.get("client_secret", [""])[0]
        granted = (
            grant_type == "client_credentials"
            and client_id == endpoint.runtime_client_id
            and client_secret == endpoint.runtime_client_secret
        )
        with endpoint._lock:
            endpoint.token_exchanges.append(
                {
                    "grant_type": grant_type,
                    "client_id": client_id,
                    "granted": granted,
                }
            )
        if not granted:
            self._send_json(401, {"error": "invalid_client"})
            return
        token = endpoint.mint_client_token(client_id=client_id)
        self._send_json(
            200,
            {"access_token": token, "token_type": "Bearer", "expires_in": 3600},
        )

    def _send_json(self, status: int, payload: Mapping[str, Any]) -> None:
        body = json.dumps(payload, ensure_ascii=True).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class FakeTokenEndpoint:
    """Loopback Cognito-shaped token endpoint and JWKS (test-only).

    Serves ``GET /jwks.json`` (the instance's public JWK) so the real
    :func:`galaxy_sample_agent.auth.verify_access_token` path (PyJWKClient)
    verifies the minted RS256 tokens without any external network, and
    ``POST /oauth2/token`` implementing the ``client_credentials`` grant the
    runtime M2M provider posts to. ``mint_user_token`` and ``mint_client_token``
    mint verifiable User and Client access tokens. Token exchanges are recorded
    without the submitted client secret.
    """

    def __init__(
        self,
        *,
        issuer: str = EVAL_ISSUER,
        web_client_id: str = EVAL_WEB_CLIENT_ID,
        runtime_client_id: str = EVAL_RUNTIME_CLIENT_ID,
        runtime_client_secret: str = EVAL_M2M_CLIENT_SECRET,
        key_id: str = "eval-key-1",
        host: str = "127.0.0.1",
    ) -> None:
        self.issuer = issuer
        self.web_client_id = web_client_id
        self.runtime_client_id = runtime_client_id
        self.runtime_client_secret = runtime_client_secret
        self.key_id = key_id

        private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        self._private_pem = private.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.PKCS8,
            encryption_algorithm=serialization.NoEncryption(),
        ).decode("ascii")
        public_numbers = private.public_key().public_numbers()
        self.jwk: dict[str, str] = {
            "kty": "RSA",
            "use": "sig",
            "alg": "RS256",
            "kid": key_id,
            "n": _b64url_uint(public_numbers.n),
            "e": _b64url_uint(public_numbers.e),
        }

        self.token_exchanges: list[dict[str, Any]] = []
        self._lock = threading.RLock()
        self._closed = False
        self._server = _TokenEndpointHTTPServer((host, 0), _TokenEndpointHandler)
        self._server.endpoint = self
        address = self._server.server_address
        self._host = str(address[0])
        self._port = int(str(address[1]))
        self._thread = threading.Thread(
            target=self._server.serve_forever,
            kwargs={"poll_interval": 0.05},
            name="galaxy-eval-token-endpoint",
            daemon=True,
        )
        self._thread.start()

    @property
    def jwks_url(self) -> str:
        """The loopback JWKS URL (``GALAXY_AUTH_JWKS_URL``)."""
        return f"http://{self._host}:{self._port}/jwks.json"

    @property
    def token_url(self) -> str:
        """The loopback client-credentials token endpoint URL."""
        return f"http://{self._host}:{self._port}/oauth2/token"

    def web_auth_config(self) -> AuthConfig:
        """The auth config a user-token verifier uses (web client audience)."""
        return AuthConfig(
            issuer=self.issuer,
            audience=(self.web_client_id,),
            jwks_url=self.jwks_url,
        )

    def runtime_auth_config(self) -> AuthConfig:
        """The auth config the gateway's CUSTOM_JWT authorizer uses.

        The audience is the runtime M2M client id only (``allowedClients``).
        """
        return AuthConfig(
            issuer=self.issuer,
            audience=(self.runtime_client_id,),
            jwks_url=self.jwks_url,
        )

    def mint_user_token(
        self,
        sub: str,
        roles: Sequence[str] = (),
        *,
        email: str | None = None,
        ttl_s: int = 3600,
        now: float | None = None,
    ) -> str:
        """Mint a verified User access token (``sub != client_id``)."""
        if not isinstance(sub, str) or not sub.strip():
            raise ValueError("a token subject is required")
        issued_at = int(now if now is not None else time.time())
        claims: dict[str, Any] = {
            "sub": sub,
            "token_use": "access",
            "iss": self.issuer,
            "iat": issued_at,
            "exp": issued_at + int(ttl_s),
            "client_id": self.web_client_id,
            "aud": self.web_client_id,
            "cognito:groups": list(roles),
        }
        if email is not None:
            claims["email"] = email
        return str(
            jwt.encode(
                claims,
                self._private_pem,
                algorithm="RS256",
                headers={"kid": self.key_id},
            )
        )

    def mint_client_token(
        self,
        client_id: str | None = None,
        *,
        ttl_s: int = 3600,
        now: float | None = None,
    ) -> str:
        """Mint a Client access token (``sub == client_id``) for the runtime."""
        target_client = client_id if client_id is not None else self.runtime_client_id
        issued_at = int(now if now is not None else time.time())
        claims: dict[str, Any] = {
            "sub": target_client,
            "client_id": target_client,
            "token_use": "access",
            "iss": self.issuer,
            "iat": issued_at,
            "exp": issued_at + int(ttl_s),
        }
        return str(
            jwt.encode(
                claims,
                self._private_pem,
                algorithm="RS256",
                headers={"kid": self.key_id},
            )
        )

    def close(self) -> None:
        """Stop the loopback server."""
        if self._closed:
            return
        self._closed = True
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5.0)

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()


# ---------------------------------------------------------------------------
# InMemoryPolicyClient: the delivered Cedar matrix
# ---------------------------------------------------------------------------


class InMemoryPolicyClient:
    """Verified Permissions client double mirroring the delivered Cedar set.

    The delivered policies this mirrors (unchanged, no new policy/action/role):

    * ``adminFullAccess`` — ``permit(principal, action, resource) when
      { principal is User && principal.roles.contains("admin") }``;
    * ``catalogManagerManageProductSpecification`` — ``permit(principal, action
      == GalaxyIdentity::Action::"manageProductSpecification", resource)
      when { principal is User && principal.roles.contains("catalogManager") }``;
    * ``devOnlyAuthoringForbid`` — ``forbid(principal, action ==
      GalaxyIdentity::Action::"manageProductSpecification", resource)
      unless { context has environment && context.environment == "dev" }``
      (a missing environment key still matches the forbid: fail closed).

    A Client principal holds no permit (``principal is User`` guards the
    permits); anything else is ``IMPLICIT_DENY`` (Cedar is default-deny).
    ``decision`` scripts a raw decision; ``raises`` raises on every call (the
    runtime gate maps that to ``permission_unavailable``). Every call —
    principal, action, resource, context and entities — is recorded in
    ``calls``.
    """

    def __init__(
        self,
        *,
        decision: str | None = None,
        raises: BaseException | None = None,
    ) -> None:
        self.decision = decision
        self.raises = raises
        self.calls: list[dict[str, Any]] = []
        self._lock = threading.RLock()

    def is_authorized(
        self,
        *,
        policy_store_id: str,
        principal: Mapping[str, Any],
        action: Mapping[str, Any],
        resource: Mapping[str, Any],
        context: Mapping[str, Any],
        entities: Sequence[Mapping[str, Any]] | None = None,
    ) -> IsAuthorizedResult:
        """Record the call and return the Cedar decision (or scripted leg)."""
        recorded = {
            "policy_store_id": policy_store_id,
            "principal": dict(principal),
            "action": dict(action),
            "resource": dict(resource),
            "context": dict(context),
            "entities": [dict(entity) for entity in (entities or [])],
        }
        with self._lock:
            self.calls.append(recorded)
        if self.raises is not None:
            raise self.raises
        if self.decision is not None:
            return IsAuthorizedResult(decision=self.decision)
        decision = self._decide(principal, action, context, entities)
        return IsAuthorizedResult(decision=decision)

    @staticmethod
    def _roles(entities: Sequence[Mapping[str, Any]] | None) -> set[str]:
        if not entities:
            return set()
        attributes = entities[0].get("attributes")
        if not isinstance(attributes, Mapping):
            return set()
        raw_roles = attributes.get("roles")
        if not isinstance(raw_roles, Mapping):
            return set()
        raw_set = raw_roles.get("set")
        if not isinstance(raw_set, Sequence) or isinstance(raw_set, (str, bytes)):
            return set()
        return {
            str(item["string"])
            for item in raw_set
            if isinstance(item, Mapping) and isinstance(item.get("string"), str)
        }

    @staticmethod
    def _cedar_string(value: Any) -> str | None:
        if isinstance(value, Mapping):
            raw = value.get("string")
            return raw if isinstance(raw, str) else None
        if isinstance(value, str):
            return value
        return None

    @classmethod
    def _decide(
        cls,
        principal: Mapping[str, Any],
        action: Mapping[str, Any],
        context: Mapping[str, Any],
        entities: Sequence[Mapping[str, Any]] | None,
    ) -> str:
        action_id = action.get("actionId")
        environment = cls._cedar_string(context.get("environment"))
        # The has-guarded devOnlyAuthoringForbid: a missing environment key
        # still matches the forbid (fail closed).
        if action_id == "manageProductSpecification" and environment != "dev":
            return "EXPLICIT_DENY"
        roles = cls._roles(entities)
        if principal.get("entityType") != "User":
            return "IMPLICIT_DENY"
        if "admin" in roles:
            return "ALLOW"
        if "catalogManager" in roles and action_id == "manageProductSpecification":
            return "ALLOW"
        return "IMPLICIT_DENY"


class MemoryAuditSink:
    """In-memory append-only audit sink (the ``set_audit_writer`` seam).

    ``record`` appends a shallow copy of the item so later mutation of the
    caller's dict cannot alter the stored record.
    """

    def __init__(self) -> None:
        self.items: list[dict[str, Any]] = []
        self._lock = threading.RLock()

    def record(self, item: Mapping[str, Any]) -> None:
        """Append one audit item."""
        with self._lock:
            self.items.append(dict(item))

    def clear(self) -> None:
        """Drop every recorded item (test teardown)."""
        with self._lock:
            self.items.clear()


# ---------------------------------------------------------------------------
# LocalGateway: MCP streamable HTTP + real guard + component doubles
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class GatewayRecord:
    """One request the loopback gateway received."""

    path: str
    headers: Mapping[str, str]
    body: Any
    method: str | None
    tool: str | None
    status: int | None


@dataclass(frozen=True)
class _HttpResult:
    status: int
    payload: Any
    headers: Mapping[str, str] = field(default_factory=dict)
    drop_connection: bool = False


def _jsonrpc_error(
    jsonrpc_id: Any, code: int, message: str, data: Mapping[str, Any]
) -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": jsonrpc_id,
        "error": {"code": code, "message": message, "data": dict(data)},
    }


def _status_code(value: Any, default: int) -> int:
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    return default


def _header_value(headers: Mapping[str, str], name: str) -> str | None:
    target = name.lower()
    for key, value in headers.items():
        if str(key).lower() == target:
            return value
    return None


def _valid_header(headers: Mapping[str, str], name: str) -> str | None:
    value = _header_value(headers, name)
    if value is None or not _HEADER_VALUE_RE.fullmatch(value):
        return None
    return value


def _bearer_token(headers: Mapping[str, str]) -> str | None:
    value = _header_value(headers, "Authorization")
    if not value:
        return None
    scheme, _, token = value.partition(" ")
    if scheme.lower() != "bearer":
        return None
    stripped = token.strip()
    return stripped or None


class _GatewayHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    gateway: LocalGateway


class _GatewayHandler(BaseHTTPRequestHandler):
    """The loopback MCP endpoint (``POST /mcp``) of :class:`LocalGateway`."""

    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: Any) -> None:
        return

    def do_GET(self) -> None:
        self._send_json(404, {"error": {"code": "NotFound"}})

    def do_POST(self) -> None:
        server = self.server
        if not isinstance(server, _GatewayHTTPServer):
            self._send_json(500, {"error": {"code": "Internal"}})
            return
        gateway = server.gateway
        raw_length = self.headers.get("Content-Length", "0") or "0"
        try:
            length = int(raw_length)
        except ValueError:
            length = 0
        raw_body = self.rfile.read(length) if length > 0 else b""
        headers = {str(key): str(value) for key, value in self.headers.items()}
        result = gateway._handle_post(
            path=self.path, headers=headers, raw_body=raw_body
        )
        if result.drop_connection:
            self.close_connection = True
            return
        self._send_json(result.status, result.payload, result.headers)

    def _send_json(
        self, status: int, payload: Any, headers: Mapping[str, str] | None = None
    ) -> None:
        body = (
            b""
            if payload is None
            else json.dumps(payload, ensure_ascii=True).encode("utf-8")
        )
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        if body:
            self.wfile.write(body)


class LocalGateway:
    """Loopback AgentCore Gateway double (design › Evaluation harness › Doubles).

    An in-process ``ThreadingHTTPServer`` on ``127.0.0.1:0`` speaking MCP
    streamable HTTP (``initialize`` / ``tools/list`` / ``tools/call``) from the
    four allowlist-pruned tool documents. Each ``tools/call``:

    1. simulates the gateway's CUSTOM_JWT authorizer (a valid runtime M2M
       Client access token for ``runtime_client_id``; otherwise 401);
    2. simulates ``passRequestHeaders: true`` by building the interceptor
       REQUEST payload from the incoming request and runs the **real**
       ``gateway_guard.interceptor`` request handler;
    3. on the guard's short-circuit refusal (401 ``no_acting_user``, 400
       ``invalid_request``, 404 ``unknown_tool``) runs the real RESPONSE
       handler and returns it — no component request;
    4. otherwise invokes the component double with the guard's transformed
       headers (``Authorization: Bearer <user token>``, ``X-Correlation-Id``,
       ``Idempotency-Key`` for the side-effecting tool only) and the tool
       arguments, then runs the real RESPONSE handler over the target response.

    A scripted :class:`TransportTimeout` from the component double drops the
    connection after ``timeout_delay_s`` so the client observes a transport
    timeout while the component change stands. Loopback only; the server is
    never exposed beyond ``127.0.0.1``.
    """

    def __init__(
        self,
        *,
        guard_config: GuardConfig,
        runtime_client_id: str = EVAL_RUNTIME_CLIENT_ID,
        catalog: FakeProductCatalog | None = None,
        notifications: FakeNotifications | None = None,
        tools: Sequence[Mapping[str, Any]] | None = None,
        host: str = "127.0.0.1",
        timeout_delay_s: float = 1.0,
    ) -> None:
        if host != "127.0.0.1":
            raise ValueError("LocalGateway binds loopback only")
        self._guard_config = guard_config
        self.runtime_client_id = runtime_client_id
        self._runtime_auth = AuthConfig(
            issuer=guard_config.auth.issuer,
            audience=(runtime_client_id,),
            jwks_url=guard_config.auth.jwks_url,
        )
        self.catalog = catalog if catalog is not None else FakeProductCatalog()
        self.notifications = (
            notifications if notifications is not None else FakeNotifications()
        )
        source_tools = tools if tools is not None else default_tool_documents()
        self.tools: list[dict[str, Any]] = [
            copy.deepcopy(dict(tool)) for tool in source_tools
        ]
        self._timeout_delay_s = timeout_delay_s
        self.requests: list[GatewayRecord] = []
        self.session_id: str | None = None
        self._lock = threading.RLock()
        self._closed = False
        self._server = _GatewayHTTPServer((host, 0), _GatewayHandler)
        self._server.gateway = self
        address = self._server.server_address
        self._host = str(address[0])
        self._port = int(str(address[1]))
        self._thread = threading.Thread(
            target=self._server.serve_forever,
            kwargs={"poll_interval": 0.05},
            name="galaxy-local-gateway",
            daemon=True,
        )
        self._thread.start()

    @property
    def url(self) -> str:
        """The loopback MCP endpoint URL (``GALAXY_GATEWAY_URL``)."""
        return f"http://{self._host}:{self._port}/mcp"

    def make_client(
        self,
        *,
        token_provider: Callable[[], str],
        timeout_s: float = gateway_client.GATEWAY_TIMEOUT_SECONDS,
    ) -> gateway_client.GatewayMcpClient:
        """A real ``GatewayMcpClient`` pointed at this loopback gateway."""
        return gateway_client.GatewayMcpClient(
            gateway_url=self.url,
            token_provider=token_provider,
            transport=self.transport,
            timeout_s=timeout_s,
        )

    def transport(
        self,
        http_method: str,
        url: str,
        headers: Mapping[str, str],
        body: bytes,
        timeout_s: float,
    ) -> gateway_client.GatewayHttpResponse:
        """HTTP transport mirroring the production ``GatewayTransport``.

        A missing response maps to ``GatewayTimeoutError`` (socket timeout) or
        ``GatewayConnectionError``; an HTTP error status keeps its code and body
        for the JSON-RPC error parser.
        """
        request = urllib.request.Request(
            url, data=body, headers=dict(headers), method=http_method
        )
        try:
            with urllib.request.urlopen(request, timeout=timeout_s) as response:
                raw = response.read().decode("utf-8", errors="replace")
                return gateway_client.GatewayHttpResponse(
                    status=int(response.status),
                    body=raw,
                    headers={
                        str(key).lower(): str(value)
                        for key, value in response.headers.items()
                    },
                )
        except urllib.error.HTTPError as exc:
            status = int(exc.code)
            response_headers = {
                str(key).lower(): str(value) for key, value in exc.headers.items()
            }
            raw = ""
            try:
                raw = exc.read().decode("utf-8", errors="replace")
            except Exception:  # noqa: BLE001 — any unreadable HTTP error body is empty
                raw = ""
            finally:
                exc.close()
            return gateway_client.GatewayHttpResponse(
                status=status, body=raw, headers=response_headers
            )
        except TimeoutError as exc:
            raise gateway_client.GatewayTimeoutError(type(exc).__name__) from exc
        except urllib.error.URLError as exc:
            if isinstance(exc.reason, TimeoutError):
                raise gateway_client.GatewayTimeoutError(
                    type(exc.reason).__name__
                ) from exc
            raise gateway_client.GatewayConnectionError(type(exc).__name__) from exc
        except OSError as exc:
            raise gateway_client.GatewayConnectionError(type(exc).__name__) from exc

    def close(self) -> None:
        """Stop the loopback server."""
        if self._closed:
            return
        self._closed = True
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5.0)

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    # -- internals ---------------------------------------------------------

    def _record(
        self,
        *,
        path: str,
        headers: Mapping[str, str],
        body: Any,
        method: str | None,
        tool: str | None,
        status: int | None,
    ) -> None:
        with self._lock:
            self.requests.append(
                GatewayRecord(
                    path=path,
                    headers=dict(headers),
                    body=body,
                    method=method,
                    tool=tool,
                    status=status,
                )
            )

    def _authorized(self, headers: Mapping[str, str]) -> bool:
        """Simulate the gateway's CUSTOM_JWT authorizer (runtime M2M only)."""
        token = _bearer_token(headers)
        if token is None:
            return False
        caller = None
        try:
            caller = verify_access_token(token, self._runtime_auth)
        except AuthenticationError:
            return False
        except Exception:  # noqa: BLE001 — any verification failure fails the gateway closed
            return False
        return (
            caller is not None
            and caller.kind == "client"
            and caller.subject == self.runtime_client_id
        )

    def _open_session(self) -> str:
        with self._lock:
            self.session_id = uuid.uuid4().hex
            return self.session_id

    def _component_double(self, component_name: str) -> ComponentDouble | None:
        if component_name == "product-catalog":
            return self.catalog
        if component_name == "notifications":
            return self.notifications
        return None

    def _response_interception(
        self,
        *,
        gateway_request: Mapping[str, Any],
        status: int,
        body: Any,
        headers: Mapping[str, str],
    ) -> _HttpResult:
        """Run the real guard RESPONSE interceptor over one target response."""
        event = {
            "interceptorInputVersion": "1.0",
            "mcp": {
                "gatewayRequest": gateway_request,
                "gatewayResponse": {
                    "statusCode": status,
                    "headers": dict(headers),
                    "body": body,
                },
            },
        }
        try:
            output = interceptor.handle_response_interception(
                event, config=self._guard_config
            )
        except Exception:  # noqa: BLE001 — an interceptor failure fails closed
            return _HttpResult(
                500,
                _jsonrpc_error(
                    None,
                    -32603,
                    "response interception failed",
                    {"category": "internal"},
                ),
            )
        mcp_out = output.get("mcp")
        output_map: Mapping[str, Any] = mcp_out if isinstance(mcp_out, Mapping) else {}
        transformed = output_map.get("transformedGatewayResponse")
        if not isinstance(transformed, Mapping):
            return _HttpResult(
                500,
                _jsonrpc_error(
                    None,
                    -32603,
                    "response interception failed",
                    {"category": "internal"},
                ),
            )
        return _HttpResult(
            _status_code(transformed.get("statusCode"), 500), transformed.get("body")
        )

    def _handle_post(
        self, *, path: str, headers: Mapping[str, str], raw_body: bytes
    ) -> _HttpResult:
        base_path = path.split("?", 1)[0]
        if base_path != "/mcp":
            return _HttpResult(404, {"error": {"code": "NotFound"}})
        raw_text = raw_body.decode("utf-8", errors="replace")
        parsed: Any = None
        if raw_text.strip():
            try:
                parsed = json.loads(raw_text)
            except ValueError:
                return _HttpResult(
                    400,
                    _jsonrpc_error(
                        None, -32700, "parse error", {"category": "invalid_request"}
                    ),
                )
        if not isinstance(parsed, Mapping):
            return _HttpResult(
                400,
                _jsonrpc_error(
                    None, -32600, "invalid request", {"category": "invalid_request"}
                ),
            )
        body = {str(key): value for key, value in parsed.items()}
        raw_method = body.get("method")
        method = raw_method if isinstance(raw_method, str) and raw_method else None
        jsonrpc_id = body.get("id")
        params = body.get("params")
        raw_tool = params.get("name") if isinstance(params, Mapping) else None
        tool = (
            raw_tool
            if isinstance(raw_tool, str) and _TOOL_NAME_RE.fullmatch(raw_tool)
            else None
        )
        header_map = {str(key): str(value) for key, value in headers.items()}
        correlation_id = _valid_header(header_map, "X-Correlation-Id")
        response_headers: dict[str, str] = (
            {"X-Correlation-Id": correlation_id} if correlation_id else {}
        )

        if not self._authorized(header_map):
            self._record(
                path=path,
                headers=header_map,
                body=body,
                method=method,
                tool=tool,
                status=401,
            )
            return _HttpResult(
                401, {"error": {"code": "Unauthorized"}}, response_headers
            )

        gateway_request = {
            "path": path,
            "httpMethod": "POST",
            "headers": header_map,
            "body": body,
        }
        request_event = {
            "interceptorInputVersion": "1.0",
            "mcp": {
                "rawGatewayRequest": {"body": raw_text},
                "gatewayRequest": gateway_request,
            },
        }
        try:
            request_output = interceptor.handle_request_interception(
                request_event, config=self._guard_config
            )
        except Exception:  # noqa: BLE001 — an interceptor failure fails closed
            self._record(
                path=path,
                headers=header_map,
                body=body,
                method=method,
                tool=tool,
                status=500,
            )
            return _HttpResult(
                500,
                _jsonrpc_error(
                    jsonrpc_id,
                    -32603,
                    "request interception failed",
                    {"category": "internal"},
                ),
                response_headers,
            )
        mcp_out = request_output.get("mcp")
        output_map: Mapping[str, Any] = mcp_out if isinstance(mcp_out, Mapping) else {}
        transformed_raw = output_map.get("transformedGatewayRequest")
        short_raw = output_map.get("transformedGatewayResponse")

        if isinstance(short_raw, Mapping):
            # Guard short-circuit refusal: run the real RESPONSE handler over it
            # (passes through unchanged) and return it; no component request.
            short_status = _status_code(short_raw.get("statusCode"), 400)
            final = self._response_interception(
                gateway_request=gateway_request,
                status=short_status,
                body=short_raw.get("body"),
                headers={},
            )
            self._record(
                path=path,
                headers=header_map,
                body=body,
                method=method,
                tool=tool,
                status=final.status,
            )
            return _HttpResult(
                final.status,
                final.payload,
                {**response_headers, **final.headers},
            )

        if method == "initialize":
            session_id = self._open_session()
            payload = {
                "jsonrpc": "2.0",
                "id": jsonrpc_id,
                "result": {
                    "protocolVersion": _MCP_PROTOCOL_VERSION,
                    "capabilities": {"tools": {"listChanged": True}},
                    "serverInfo": {"name": "galaxy-local-gateway", "version": "0.1.0"},
                },
            }
            self._record(
                path=path,
                headers=header_map,
                body=body,
                method=method,
                tool=None,
                status=200,
            )
            return _HttpResult(
                200, payload, {**response_headers, "Mcp-Session-Id": session_id}
            )
        if method == "notifications/initialized":
            self._record(
                path=path,
                headers=header_map,
                body=body,
                method=method,
                tool=None,
                status=202,
            )
            return _HttpResult(202, None, response_headers)
        if method == "tools/list":
            payload = {
                "jsonrpc": "2.0",
                "id": jsonrpc_id,
                "result": {
                    "tools": [copy.deepcopy(tool_doc) for tool_doc in self.tools]
                },
            }
            self._record(
                path=path,
                headers=header_map,
                body=body,
                method=method,
                tool=None,
                status=200,
            )
            return _HttpResult(200, payload, response_headers)
        if method == "ping":
            self._record(
                path=path,
                headers=header_map,
                body=body,
                method=method,
                tool=None,
                status=200,
            )
            return _HttpResult(
                200,
                {"jsonrpc": "2.0", "id": jsonrpc_id, "result": {}},
                response_headers,
            )
        if method != "tools/call":
            self._record(
                path=path,
                headers=header_map,
                body=body,
                method=method,
                tool=tool,
                status=200,
            )
            return _HttpResult(
                200,
                _jsonrpc_error(
                    jsonrpc_id,
                    -32601,
                    "method not found",
                    {"category": "invalid_request"},
                ),
                response_headers,
            )

        # tools/call — after the guard's REQUEST interception.
        if not isinstance(transformed_raw, Mapping):
            self._record(
                path=path,
                headers=header_map,
                body=body,
                method=method,
                tool=tool,
                status=500,
            )
            return _HttpResult(
                500,
                _jsonrpc_error(
                    jsonrpc_id,
                    -32603,
                    "request interception failed",
                    {"category": "internal"},
                ),
                response_headers,
            )
        transformed_headers_raw = transformed_raw.get("headers")
        component_headers = (
            {str(key): str(value) for key, value in transformed_headers_raw.items()}
            if isinstance(transformed_headers_raw, Mapping)
            else {}
        )
        transformed_body = transformed_raw.get("body")
        if not isinstance(transformed_body, Mapping):
            self._record(
                path=path,
                headers=header_map,
                body=body,
                method=method,
                tool=tool,
                status=500,
            )
            return _HttpResult(
                500,
                _jsonrpc_error(
                    jsonrpc_id,
                    -32603,
                    "request interception failed",
                    {"category": "internal"},
                ),
                response_headers,
            )
        transformed_params = transformed_body.get("params")
        call_tool_name = (
            transformed_params.get("name")
            if isinstance(transformed_params, Mapping)
            else None
        )
        raw_arguments = (
            transformed_params.get("arguments")
            if isinstance(transformed_params, Mapping)
            else None
        )
        arguments: Mapping[str, Any] = (
            raw_arguments if isinstance(raw_arguments, Mapping) else {}
        )
        if not isinstance(call_tool_name, str) or not call_tool_name:
            self._record(
                path=path,
                headers=header_map,
                body=body,
                method=method,
                tool=tool,
                status=400,
            )
            return _HttpResult(
                400,
                _jsonrpc_error(
                    jsonrpc_id,
                    -32600,
                    "invalid request",
                    {"category": "invalid_request"},
                ),
                response_headers,
            )
        component_name = self._guard_config.component_for(call_tool_name)
        component = self._component_double(component_name)
        if component is None:
            self._record(
                path=path,
                headers=header_map,
                body=body,
                method=method,
                tool=call_tool_name,
                status=500,
            )
            return _HttpResult(
                500,
                _jsonrpc_error(
                    jsonrpc_id,
                    -32603,
                    "component double not configured",
                    {"component": component_name, "category": "internal"},
                ),
                response_headers,
            )
        try:
            component_response = component.call(
                call_tool_name, arguments, component_headers
            )
        except TransportTimeout:
            if self._timeout_delay_s > 0:
                time.sleep(self._timeout_delay_s)
            self._record(
                path=path,
                headers=header_map,
                body=body,
                method=method,
                tool=call_tool_name,
                status=None,
            )
            return _HttpResult(0, None, {}, drop_connection=True)
        except Exception:  # noqa: BLE001 — a double failure is an internal error
            self._record(
                path=path,
                headers=header_map,
                body=body,
                method=method,
                tool=call_tool_name,
                status=500,
            )
            return _HttpResult(
                500,
                _jsonrpc_error(
                    jsonrpc_id,
                    -32603,
                    "component double failed",
                    {"component": component_name, "category": "internal"},
                ),
                response_headers,
            )
        if 200 <= component_response.status < 300:
            text = json.dumps(
                component_response.body, sort_keys=True, ensure_ascii=True
            )
            gateway_response_body: Any = {
                "jsonrpc": "2.0",
                "id": jsonrpc_id,
                "result": {"content": [{"type": "text", "text": text}]},
            }
        else:
            gateway_response_body = component_response.body
        final = self._response_interception(
            gateway_request=gateway_request,
            status=component_response.status,
            body=gateway_response_body,
            headers=dict(component_response.headers),
        )
        self._record(
            path=path,
            headers=header_map,
            body=body,
            method=method,
            tool=call_tool_name,
            status=final.status,
        )
        return _HttpResult(
            final.status, final.payload, {**response_headers, **final.headers}
        )

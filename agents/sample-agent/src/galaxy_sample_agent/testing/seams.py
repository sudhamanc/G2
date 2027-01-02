"""Test and evaluation seam injectors for galaxy-sample-agent.

Contract (design › Test design hooks; advisory A-7):

* Tests and the deterministic evaluation harness install a double with one of
  the ``set_*`` injectors, read it back with the matching typed getter and
  clear every injector with ``reset_seams()`` (fixture teardown; no test
  depends on another's state).
* A getter returns ``None`` when no double is installed, so the composition
  point falls back to the production collaborator.
* This package is test-only: no production module (``runtime``,
  ``gateway_guard``) may import ``galaxy_sample_agent.testing``. Production
  collaborators are passed in as arguments from the composition point, and
  the tests and the evaluation doubles read the injected values from here.
"""

from __future__ import annotations

import threading
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable

# (secret_reference) -> SecretString, raw value or JSON object text.
SecretsProvider = Callable[[str], str]
# () -> runtime M2M bearer access token.
TokenProvider = Callable[[], str]
# Model-registry HTTP double: request callable, signature is the caller's.
HttpTransport = Callable[..., Any]
# Gateway MCP transport double: request callable, signature is the caller's.
GatewayTransport = Callable[..., Any]
# () -> epoch seconds (confirmation expiry; no sleeps in tests).
Clock = Callable[[], float]
# () -> 26-character Crockford base32 ULID (audit sort-key suffix).
UlidGenerator = Callable[[], str]


@runtime_checkable
class PolicyClient(Protocol):
    """Verified Permissions client seam (design › Permission descriptor)."""

    def is_authorized(
        self,
        *,
        policy_store_id: str,
        principal: Mapping[str, Any],
        action: Mapping[str, Any],
        resource: Mapping[str, Any],
        context: Mapping[str, Any],
        entities: Sequence[Mapping[str, Any]],
    ) -> Any: ...


@runtime_checkable
class AuditWriter(Protocol):
    """Append-only audit writer seam (design › Audit record schema)."""

    def record(self, item: Mapping[str, Any]) -> None: ...


@dataclass
class _SeamState:
    secrets: SecretsProvider | None = None
    token_provider: TokenProvider | None = None
    http: HttpTransport | None = None
    gateway_transport: GatewayTransport | None = None
    policy_client: PolicyClient | None = None
    audit_writer: AuditWriter | None = None
    clock: Clock | None = None
    ulid: UlidGenerator | None = None


_LOCK = threading.RLock()
_STATE = _SeamState()


def set_secrets(provider: SecretsProvider | None) -> None:
    """Install the Secrets Manager seam (or ``None`` to clear it)."""
    with _LOCK:
        _STATE.secrets = provider


def get_secrets() -> SecretsProvider | None:
    """Return the installed Secrets Manager seam, or ``None``."""
    with _LOCK:
        return _STATE.secrets


def set_token_provider(provider: TokenProvider | None) -> None:
    """Install the M2M token provider seam (or ``None`` to clear it)."""
    with _LOCK:
        _STATE.token_provider = provider


def get_token_provider() -> TokenProvider | None:
    """Return the installed M2M token provider seam, or ``None``."""
    with _LOCK:
        return _STATE.token_provider


def set_http(transport: HttpTransport | None) -> None:
    """Install the model-registry HTTP seam (or ``None`` to clear it)."""
    with _LOCK:
        _STATE.http = transport


def get_http() -> HttpTransport | None:
    """Return the installed model-registry HTTP seam, or ``None``."""
    with _LOCK:
        return _STATE.http


def set_gateway_transport(transport: GatewayTransport | None) -> None:
    """Install the gateway transport seam (or ``None`` to clear it)."""
    with _LOCK:
        _STATE.gateway_transport = transport


def get_gateway_transport() -> GatewayTransport | None:
    """Return the installed gateway transport seam, or ``None``."""
    with _LOCK:
        return _STATE.gateway_transport


def set_policy_client(client: PolicyClient | None) -> None:
    """Install the Verified Permissions client seam (or ``None`` to clear it)."""
    with _LOCK:
        _STATE.policy_client = client


def get_policy_client() -> PolicyClient | None:
    """Return the installed Verified Permissions client seam, or ``None``."""
    with _LOCK:
        return _STATE.policy_client


def set_audit_writer(writer: AuditWriter | None) -> None:
    """Install the audit writer seam (or ``None`` to clear it)."""
    with _LOCK:
        _STATE.audit_writer = writer


def get_audit_writer() -> AuditWriter | None:
    """Return the installed audit writer seam, or ``None``."""
    with _LOCK:
        return _STATE.audit_writer


def set_clock(clock: Clock | None) -> None:
    """Install the clock seam used for confirmation expiry (or ``None``)."""
    with _LOCK:
        _STATE.clock = clock


def get_clock() -> Clock | None:
    """Return the installed clock seam, or ``None``."""
    with _LOCK:
        return _STATE.clock


def set_ulid(generator: UlidGenerator | None) -> None:
    """Install the ULID generator seam (or ``None`` to clear it)."""
    with _LOCK:
        _STATE.ulid = generator


def get_ulid() -> UlidGenerator | None:
    """Return the installed ULID generator seam, or ``None``."""
    with _LOCK:
        return _STATE.ulid


def reset_seams() -> None:
    """Clear every seam; call from fixture teardown and at suite start."""
    global _STATE
    with _LOCK:
        _STATE = _SeamState()


__all__ = [
    "AuditWriter",
    "Clock",
    "GatewayTransport",
    "HttpTransport",
    "PolicyClient",
    "SecretsProvider",
    "TokenProvider",
    "UlidGenerator",
    "get_audit_writer",
    "get_clock",
    "get_gateway_transport",
    "get_http",
    "get_policy_client",
    "get_secrets",
    "get_token_provider",
    "get_ulid",
    "reset_seams",
    "set_audit_writer",
    "set_clock",
    "set_gateway_transport",
    "set_http",
    "set_policy_client",
    "set_secrets",
    "set_token_provider",
    "set_ulid",
]

"""Guard configuration: auth settings and the tool → component map.

Design › Configuration › Guard environment: ``GALAXY_AUTH_ISSUER``,
``GALAXY_AUTH_JWKS_URL`` and ``GALAXY_AUTH_AUDIENCE`` (web client id) via the
shared :class:`galaxy_sample_agent.auth.AuthConfig`, plus
``GALAXY_GUARD_TOOL_COMPONENT_MAP`` (a JSON object naming the component of
each gateway tool). The guard reads no secret and has no data permissions.
"""

from __future__ import annotations

import json
import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Final

from galaxy_sample_agent.auth import AuthConfig

__all__ = [
    "AUTHORIZATION_HEADER",
    "CALLER_TOKEN_HEADER",
    "CORRELATION_ID_HEADER",
    "DEFAULT_TOOL_COMPONENT_MAP",
    "GUARD_TOOL_COMPONENT_MAP_ENV",
    "IDEMPOTENCY_SOURCE_HEADER",
    "IDEMPOTENCY_TARGET_HEADER",
    "SIDE_EFFECTING_TOOLS",
    "UNKNOWN_COMPONENT",
    "GuardConfig",
]

#: The acting user's token arrives on this header (runtime → gateway) and is
#: consumed by the guard: never logged, never propagated raw.
CALLER_TOKEN_HEADER: Final = "X-Galaxy-Caller-Token"

CORRELATION_ID_HEADER: Final = "X-Correlation-Id"

#: The runtime's derived command idempotency key; copied to the target header
#: ``Idempotency-Key`` for side-effecting tools only.
IDEMPOTENCY_SOURCE_HEADER: Final = "X-Galaxy-Idempotency-Key"
IDEMPOTENCY_TARGET_HEADER: Final = "Idempotency-Key"

#: Set by the interceptor override (never allowlisted on the target).
AUTHORIZATION_HEADER: Final = "Authorization"

GUARD_TOOL_COMPONENT_MAP_ENV: Final = "GALAXY_GUARD_TOOL_COMPONENT_MAP"

#: The four tools across the two gateway targets (design › MCP and agents).
DEFAULT_TOOL_COMPONENT_MAP: Final[dict[str, str]] = {
    "listProductSpecification": "product-catalog",
    "getProductSpecification": "product-catalog",
    "updateProductSpecification": "product-catalog",
    "list_my_notifications": "notifications",
}

#: Only ``updateProductSpecification`` is side-effecting (design › MCP and
#: agents › Gateway tools exposed).
SIDE_EFFECTING_TOOLS: Final[frozenset[str]] = frozenset({"updateProductSpecification"})

#: Component name used when a tool is not in the configured map.
UNKNOWN_COMPONENT: Final = "unknown"


def _parse_tool_component_map(raw: str) -> dict[str, str]:
    """Parse ``GALAXY_GUARD_TOOL_COMPONENT_MAP``; errors name only the variable."""
    try:
        parsed: Any = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        raise ValueError(f"{GUARD_TOOL_COMPONENT_MAP_ENV} is not valid JSON") from None
    if not isinstance(parsed, dict) or not parsed:
        raise ValueError(
            f"{GUARD_TOOL_COMPONENT_MAP_ENV} must be a non-empty JSON object"
        )
    mapping: dict[str, str] = {}
    for key, value in parsed.items():
        if not isinstance(key, str) or not key.strip():
            raise ValueError(f"{GUARD_TOOL_COMPONENT_MAP_ENV} has an invalid tool name")
        if not isinstance(value, str) or not value.strip():
            raise ValueError(
                f"{GUARD_TOOL_COMPONENT_MAP_ENV} has an invalid component name"
            )
        mapping[key.strip()] = value.strip()
    return mapping


@dataclass(frozen=True)
class GuardConfig:
    """Static guard configuration resolved from the Lambda environment."""

    auth: AuthConfig
    tool_component_map: Mapping[str, str] = field(
        default_factory=lambda: dict(DEFAULT_TOOL_COMPONENT_MAP)
    )
    side_effecting_tools: frozenset[str] = SIDE_EFFECTING_TOOLS

    def component_for(self, tool_name: str | None) -> str:
        """Component of ``tool_name``, or ``unknown`` when not configured."""
        if tool_name is None:
            return UNKNOWN_COMPONENT
        return self.tool_component_map.get(tool_name, UNKNOWN_COMPONENT)

    def knows_tool(self, tool_name: str | None) -> bool:
        """Whether ``tool_name`` is one of the configured gateway tools."""
        return tool_name is not None and tool_name in self.tool_component_map

    def is_side_effecting(self, tool_name: str | None) -> bool:
        """Whether ``tool_name`` changes state and needs the idempotency key."""
        return tool_name is not None and tool_name in self.side_effecting_tools

    @classmethod
    def from_env(cls, environ: Mapping[str, str] | None = None) -> GuardConfig:
        """Build the config from the guard environment variables.

        Missing auth variables raise ``ValueError`` naming only the variable
        (via :meth:`AuthConfig.from_env`); a malformed tool map raises
        ``ValueError`` naming only ``GALAXY_GUARD_TOOL_COMPONENT_MAP``. The
        tool map defaults to the four configured gateway tools when absent.
        """
        source = os.environ if environ is None else environ
        auth = AuthConfig.from_env(source)
        raw_map = source.get(GUARD_TOOL_COMPONENT_MAP_ENV, "").strip()
        tool_map = (
            dict(DEFAULT_TOOL_COMPONENT_MAP)
            if not raw_map
            else _parse_tool_component_map(raw_map)
        )
        return cls(auth=auth, tool_component_map=tool_map)

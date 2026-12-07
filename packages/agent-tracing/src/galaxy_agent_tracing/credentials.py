"""Runtime credential resolution from Secrets Manager (design › Credential resolution).

Bounded, fail-open, in memory only: any failure returns ``None`` with one
value-free WARNING and never raises.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from galaxy_agent_tracing.config import TracingConfig


@dataclass(frozen=True, slots=True)
class LangfuseCredentials:
    """Validated Langfuse key pair + endpoint (design › LangfuseCredentials)."""

    public_key: str
    """Must start with "pk-lf-"."""

    secret_key: str
    """Must start with "sk-lf-"."""

    base_url: str
    """Must be https:// AND its hostname must be in config.allowed_hosts (TM-LF-03)."""


def resolve_credentials(
    config: TracingConfig,
    *,
    client: Any | None = None,
) -> LangfuseCredentials | None:
    """GetSecretValue(config.secret_id), bounded; never raises (task 2.1)."""
    raise NotImplementedError

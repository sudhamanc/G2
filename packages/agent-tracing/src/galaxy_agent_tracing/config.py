"""Non-secret tracing configuration (design › Config).

No credential ever appears in config; credentials resolve at runtime from
Secrets Manager (credentials.py). ``allowed_hosts`` is settable only via the
constructor seam, never via env (TM-LF-03: an env knob would re-open the
baseUrl redirect hole).
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class TracingConfig:
    """Frozen, non-secret tracing configuration."""

    enabled: bool = True
    """GALAXY_TRACING_ENABLED in {"false", "0"} → False."""

    secret_id: str = "galaxy/langfuse"
    """GALAXY_TRACING_SECRET_ID."""

    region: str = "us-east-2"

    credential_timeout_seconds: float = 5.0

    environment: str = "dev"
    """GALAXY_TRACING_ENV → "dev" | "demo"."""

    sample_rate: float = 1.0
    """GALAXY_TRACING_SAMPLE_RATE."""

    mask_pii: bool = True
    """Mask emails/phones (masking.py patterns 9–10)."""

    flush_on_request: bool = False
    """Blocking flush in the request path; off by default (design › Flush/shutdown)."""

    service_name: str = "galaxy-agent"

    allowed_hosts: tuple[str, ...] = ("us.cloud.langfuse.com",)
    """TM-LF-03 host pinning at credential resolution; tests override via the
    constructor seam, never via env."""

    @classmethod
    def from_env(cls, **overrides: object) -> TracingConfig:
        raise NotImplementedError  # task 2.1

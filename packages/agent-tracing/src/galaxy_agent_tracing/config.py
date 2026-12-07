"""Non-secret tracing configuration (design › Config).

No credential ever appears in config; credentials resolve at runtime from
Secrets Manager (:mod:`galaxy_agent_tracing.credentials`). ``allowed_hosts``
is settable only via the constructor seam, never via env (TM-LF-03: an env
knob would re-open the baseUrl redirect hole).

Invalid non-secret env values fall back to the documented default with one
WARNING (fail-open: tracing is best-effort and must never break startup).
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass, fields

_logger = logging.getLogger("galaxy_agent_tracing.config")

_DISABLED_VALUES = frozenset({"false", "0"})


@dataclass(frozen=True, slots=True)
class TracingConfig:
    """Frozen, non-secret tracing configuration."""

    enabled: bool = True
    """GALAXY_TRACING_ENABLED in {"false", "0"} → False."""

    secret_id: str = "galaxy/langfuse"
    """GALAXY_TRACING_SECRET_ID."""

    region: str = "us-east-2"

    credential_timeout_seconds: float = 5.0
    """Nominal total bound for credential resolution. The botocore client is
    configured with connect_timeout=2, read_timeout=3 and max_attempts=1
    (design › Credential resolution), which sums to the 5 s default."""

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
        """Build from non-secret env vars, merged with ``overrides``.

        ``allowed_hosts`` is deliberately NOT env-readable (TM-LF-03); an
        override passed here (constructor seam) wins. Unknown override keys
        are ignored.
        """
        kwargs: dict[str, object] = {}
        enabled_raw = os.environ.get("GALAXY_TRACING_ENABLED")
        if enabled_raw is not None and enabled_raw.strip().lower() in _DISABLED_VALUES:
            kwargs["enabled"] = False
        elif enabled_raw is not None:
            kwargs["enabled"] = True
        secret_id = os.environ.get("GALAXY_TRACING_SECRET_ID")
        if secret_id:
            kwargs["secret_id"] = secret_id
        environment = os.environ.get("GALAXY_TRACING_ENV")
        if environment:
            kwargs["environment"] = environment
        sample_rate_raw = os.environ.get("GALAXY_TRACING_SAMPLE_RATE")
        if sample_rate_raw is not None:
            try:
                kwargs["sample_rate"] = float(sample_rate_raw)
            except ValueError:
                _logger.warning(
                    "Invalid GALAXY_TRACING_SAMPLE_RATE; using default %.1f",
                    cls().sample_rate,
                )
        for key, value in overrides.items():
            if key in {f.name for f in fields(cls)}:
                kwargs[key] = value
        return cls(**kwargs)  # type: ignore[arg-type]

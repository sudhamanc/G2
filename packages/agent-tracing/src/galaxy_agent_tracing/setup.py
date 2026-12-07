"""Tracing setup (design › Setup): one call at agent startup, never raises."""

from __future__ import annotations

from typing import Any

from galaxy_agent_tracing.config import TracingConfig


class TracingHandle:
    """Handle returned by setup_tracing; disabled → agent runs untraced."""

    enabled: bool

    client: Any | None
    """None when disabled."""

    def flush(self) -> None:
        raise NotImplementedError  # task 2.2

    def shutdown(self) -> None:
        raise NotImplementedError  # task 2.2


def setup_tracing(config: TracingConfig | None = None) -> TracingHandle:
    """Set up Langfuse + ADK instrumentation; never raises (task 2.2)."""
    raise NotImplementedError

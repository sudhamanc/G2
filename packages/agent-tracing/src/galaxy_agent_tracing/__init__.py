"""Galaxy shared agent tracing foundation (ADR-0017).

One setup call at agent startup (:func:`setup_tracing`), one entry point per
request (:func:`run_agent`), zero per-agent tracing code. Credentials resolve
from Secrets Manager at runtime; tracing fails open; masking is fail-closed.
"""

from galaxy_agent_tracing.adk import (
    AgentRequestContext,
    AgentTraceScope,
    agent_trace_scope,
    run_agent,
)
from galaxy_agent_tracing.config import TracingConfig
from galaxy_agent_tracing.credentials import LangfuseCredentials, resolve_credentials
from galaxy_agent_tracing.setup import TracingHandle, setup_tracing

__all__ = [
    "AgentRequestContext",
    "AgentTraceScope",
    "LangfuseCredentials",
    "TracingConfig",
    "TracingHandle",
    "agent_trace_scope",
    "resolve_credentials",
    "run_agent",
    "setup_tracing",
]

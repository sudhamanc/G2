"""Skeleton smoke test: the public API surface exists and is importable."""

import galaxy_agent_tracing


def test_public_api_surface() -> None:
    assert galaxy_agent_tracing.__all__ == [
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
    for name in galaxy_agent_tracing.__all__:
        assert hasattr(galaxy_agent_tracing, name)

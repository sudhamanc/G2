"""Gateway-guard Lambda package: AgentCore Gateway request/response interceptor.

One Lambda serves both interception points (design › Handlers and modules ›
Gateway-guard Lambda, › Interceptor contract). The package bundles with only
the guard dependency set: it never imports ``galaxy_sample_agent.runtime``,
``galaxy_sample_agent.evals``, ``galaxy_sample_agent.testing``, google-adk,
litellm or the tracing package.
"""

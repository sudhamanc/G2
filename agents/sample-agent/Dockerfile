# Galaxy sample agent runtime image — Amazon Bedrock AgentCore Runtime container
# contract: POST /invocations and GET /ping on port 8080 (design › Runtime HTTP
# contract › Container). Built as linux/arm64 with the repository root as the
# build context:
#   docker buildx build --platform linux/arm64 -f agents/sample-agent/Dockerfile .
# syntax=docker/dockerfile:1

FROM ghcr.io/astral-sh/uv:python3.13-bookworm-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PROJECT_ENVIRONMENT=/app/.venv

WORKDIR /app

# Non-root runtime user; /app belongs to it so uv can create the workspace venv.
RUN useradd --create-home --uid 10001 --shell /usr/sbin/nologin galaxy && \
    chown galaxy:galaxy /app

# The build context is the repository root. Copy only the workspace inputs the
# runtime needs: the root pyproject.toml and uv.lock, the agent-tracing member
# and the sample-agent package source and metadata. The member's tests/, its
# eval cases and the package-internal evals/ and testing/ seam packages are
# not copied into the runtime image (ADV-5; A-7 asserts the seams are inert).
COPY --chown=galaxy:galaxy pyproject.toml uv.lock ./
COPY --chown=galaxy:galaxy packages/agent-tracing/ ./packages/agent-tracing/
COPY --chown=galaxy:galaxy agents/sample-agent/pyproject.toml ./agents/sample-agent/
COPY --chown=galaxy:galaxy agents/sample-agent/src/galaxy_sample_agent/*.py ./agents/sample-agent/src/galaxy_sample_agent/
COPY --chown=galaxy:galaxy agents/sample-agent/src/galaxy_sample_agent/runtime/ ./agents/sample-agent/src/galaxy_sample_agent/runtime/
COPY --chown=galaxy:galaxy agents/sample-agent/src/galaxy_sample_agent/gateway_guard/ ./agents/sample-agent/src/galaxy_sample_agent/gateway_guard/

USER galaxy

# The runtime image installs the frozen workspace with the agent_runtime extra
# (ADK, LiteLLM, MCP, galaxy-agent-tracing) and no dev group.
RUN uv sync --frozen --no-dev --extra agent_runtime --package galaxy-sample-agent

EXPOSE 8080

# Start the already-installed virtual environment directly (DOCKER-CMD). Never
# invoke uv at run time: uv run re-syncs the root workspace, whose other
# members are not in the image, and fails before the app starts.
CMD ["/app/.venv/bin/python","-m","galaxy_sample_agent.runtime.app"]

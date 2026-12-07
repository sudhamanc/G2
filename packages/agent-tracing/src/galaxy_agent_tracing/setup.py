"""Tracing setup (design › Setup): one call at agent startup, never raises.

``setup_tracing`` resolves credentials from Secrets Manager, constructs the
Langfuse client with the credentials passed EXPLICITLY (never ``LANGFUSE_*``
env — the SDK's env fallback exists but we never set it), instruments the
Google ADK integration once per process, and registers ``atexit`` shutdown.
Every failure path returns a disabled handle with one WARNING: tracing is
best-effort and must never break agent startup (design › Fail-open).

Isolated TracerProvider (HLD Q6): the default is the standard Langfuse SDK
setup — the Python SDK v5 sets up OpenTelemetry itself when the client is
initialized. The AgentCore Runtime image inspection for a preinstalled
ADOT/X-Ray provider is deferred until the first agent stack exists (no agent
stack exists yet); if one is found, the documented existing-OTel-setup
integration is confined to this module behind the same handle API.

Note (design deviation, recorded 2026-12-07): the design's setup sketch passes
``service_name=`` to ``Langfuse(...)``; the installed SDK v5.3.0 constructor
has no such parameter, so ``TracingConfig.service_name`` is carried on the
config only and not passed to the client.
"""

from __future__ import annotations

import atexit
import functools
import logging
from collections.abc import Callable
from typing import Any

from galaxy_agent_tracing.config import TracingConfig
from galaxy_agent_tracing.credentials import LangfuseCredentials, resolve_credentials
from galaxy_agent_tracing.masking import galaxy_mask_otel_spans

_logger = logging.getLogger("galaxy_agent_tracing.setup")

# Module-level once-flag: GoogleADKInstrumentor().instrument() runs at most
# once per process (design › Setup step 5).
_adk_instrumented = False


class TracingHandle:
    """Handle returned by :func:`setup_tracing`.

    ``enabled=False`` → the agent runs untraced: no client, no OTel setup,
    ``agent_trace_scope``/``run_agent`` become no-ops.
    """

    enabled: bool

    client: Any | None
    """The Langfuse client; None when disabled."""

    flush_on_request: bool = False
    """Carried from TracingConfig so run_agent can honour it (design › Flush/shutdown)."""

    environment: str = "dev"
    """Carried from TracingConfig so agent_trace_scope can tag the trace
    (design › Shared contract: environment=<dev|demo>)."""

    _shutdown_done: bool = False

    def __init__(
        self,
        *,
        enabled: bool,
        client: Any | None = None,
        flush_on_request: bool = False,
        environment: str = "dev",
    ) -> None:
        self.enabled = enabled
        self.client = client
        self.flush_on_request = flush_on_request
        self.environment = environment
        self._shutdown_done = False

    def flush(self) -> None:
        """Best-effort flush; catches everything (fail-open)."""
        if not self.enabled or self.client is None:
            return
        try:
            self.client.flush()
        except Exception:  # noqa: BLE001  # fail-open: flush must never raise
            _logger.warning("Langfuse flush failed; continuing untraced")

    def shutdown(self) -> None:
        """Flush + SDK shutdown; idempotent; catches everything (fail-open)."""
        if self._shutdown_done:
            return
        self._shutdown_done = True
        if not self.enabled or self.client is None:
            return
        try:
            self.client.flush()
        except Exception:  # noqa: BLE001  # fail-open: shutdown must never raise
            _logger.warning("Langfuse flush during shutdown failed; continuing")
        try:
            self.client.shutdown()
        except Exception:  # noqa: BLE001  # fail-open: shutdown must never raise
            _logger.warning("Langfuse shutdown failed; continuing")


def _instrument_adk() -> bool:
    """Instrument the ADK integration once; True on success, False on failure.

    Imports are local so a missing/broken instrumentation package degrades to
    "untraced" instead of breaking the module import (fail-open).
    """
    global _adk_instrumented
    if _adk_instrumented:
        return True
    try:
        from openinference.instrumentation.google_adk import GoogleADKInstrumentor

        GoogleADKInstrumentor().instrument()
        _adk_instrumented = True
        return True
    except Exception as exc:  # noqa: BLE001  # fail-open: instrumentation failure disables tracing
        _logger.warning(
            "ADK instrumentation failed; tracing disabled: %s", type(exc).__name__
        )
        return False


def _default_client_factory(config: TracingConfig, creds: LangfuseCredentials) -> Any:
    """Construct the Langfuse client with credentials passed EXPLICITLY.

    Never via ``LANGFUSE_*`` env vars (design › Setup step 4: the SDK's env
    fallback exists but we never set it). ``mask_otel_spans`` is the
    fail-closed galaxy hook; ``sample_rate`` from config.
    """
    from langfuse import Langfuse  # local import: only when tracing is enabled

    return Langfuse(
        public_key=creds.public_key,
        secret_key=creds.secret_key,
        base_url=creds.base_url,
        # mask_pii is bound from config (the hook signature is fixed by the
        # SDK); the design sketch passes the bare function — partial is the
        # minimal way to honour TracingConfig.mask_pii.
        mask_otel_spans=functools.partial(
            galaxy_mask_otel_spans, mask_pii=config.mask_pii
        ),
        sample_rate=config.sample_rate,
    )


def setup_tracing(
    config: TracingConfig | None = None,
    *,
    client_factory: Callable[[TracingConfig, LangfuseCredentials], Any] | None = None,
    instrumentor: Callable[[], bool] | None = None,
) -> TracingHandle:
    """Set up tracing; never raises (design › Setup).

    ``client_factory`` and ``instrumentor`` are test seams (design › Test design
    hooks): ``client_factory(config, credentials)`` builds the client (default:
    ``Langfuse(...)`` with credentials passed explicitly); ``instrumentor()``
    returns True when instrumentation succeeded (default: :func:`_instrument_adk`).
    """
    try:
        resolved = config if config is not None else TracingConfig.from_env()
        if not resolved.enabled:
            return TracingHandle(
                enabled=False, flush_on_request=resolved.flush_on_request
            )

        credentials = resolve_credentials(resolved)
        if credentials is None:
            # resolve_credentials already logged the value-free WARNING.
            return TracingHandle(
                enabled=False, flush_on_request=resolved.flush_on_request
            )

        if client_factory is None:
            client_factory = _default_client_factory

        if instrumentor is None:
            instrumentor = _instrument_adk

        handle = TracingHandle(
            enabled=False,
            flush_on_request=resolved.flush_on_request,
            environment=resolved.environment,
        )
        try:
            client = client_factory(resolved, credentials)
        except Exception as exc:  # noqa: BLE001  # fail-open: client failure disables tracing
            _logger.warning(
                "Langfuse client construction failed; tracing disabled: %s",
                type(exc).__name__,
            )
            return handle
        if not instrumentor():
            # Instrumentation failed: tear the client down again so no partial
            # OTel setup is left behind, and run untraced.
            try:
                client.flush()
                client.shutdown()
            except Exception:  # noqa: BLE001  # fail-open: teardown must never raise
                _logger.warning(
                    "Langfuse teardown after instrumentation failure failed"
                )
            return handle
        handle = TracingHandle(
            enabled=True,
            client=client,
            flush_on_request=resolved.flush_on_request,
            environment=resolved.environment,
        )
        atexit.register(handle.shutdown)
        return handle
    except Exception as exc:  # noqa: BLE001  # design › Setup step 7: no exception escapes
        _logger.warning(
            "setup_tracing failed unexpectedly; tracing disabled: %s",
            type(exc).__name__,
        )
        return TracingHandle(enabled=False)

"""Correlation-aware structured logging and correlation propagation.

This module is the platform's logging/correlation convention (AGENTS.md
§8.5): every log record carries a ``correlation_id``, the id is inherited
from the inbound ``X-Correlation-Id`` header when valid, generated when
absent, and echoed on the response. Inbound correlation ids are **untrusted
input** and are validated against :data:`CORRELATION_ID_RE` before they ever
enter logs, response headers or event envelopes (threat model TM-02).

Nothing here requires an AWS environment at import time: Powertools'
Logger/Tracer/Metrics are safe no-ops/stdout outside Lambda.
"""

from __future__ import annotations

import json
import logging
import re
import uuid
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any, Protocol

from aws_lambda_powertools import Logger, Metrics, Tracer

from galaxy_common.secrets import RedactionFilter

__all__ = [
    "CORRELATION_HEADER",
    "CORRELATION_ID_RE",
    "GALAXY_CONTEXT_KEY",
    "CorrelationContext",
    "CorrelationFilter",
    "Observability",
    "get_correlation",
    "invoke_async",
    "new_correlation_id",
    "resolve_correlation_id",
    "resolve_correlation_value",
    "restore_correlation",
    "setup_observability",
    "stamp_async_invocation",
    "use_correlation",
]

#: Header carrying the correlation id on HTTP requests and responses.
CORRELATION_HEADER = "X-Correlation-Id"

#: TM-02: the only shapes an inbound correlation id may have — bounded length,
#: restricted charset, no control characters. Anything else is discarded.
CORRELATION_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")

#: Payload key carrying the galaxy correlation context across async boundaries.
GALAXY_CONTEXT_KEY = "galaxy"

_logger = logging.getLogger(__name__)


def new_correlation_id() -> str:
    """Generate a fresh correlation id (always inside the request path)."""
    return str(uuid.uuid4())


@dataclass(frozen=True)
class CorrelationContext:
    """The correlation context active for one request/work unit."""

    correlation_id: str
    order_id: str | None = None


_CORRELATION: ContextVar[CorrelationContext | None] = ContextVar(
    "galaxy_correlation", default=None
)


def get_correlation() -> CorrelationContext | None:
    """Return the active correlation context, or None when none is active."""
    return _CORRELATION.get()


@contextmanager
def use_correlation(
    correlation_id: str, order_id: str | None = None
) -> Iterator[CorrelationContext]:
    """Activate a correlation context for the duration of the block.

    Every log record emitted inside gets this id (via :class:`CorrelationFilter`).
    """
    ctx = CorrelationContext(correlation_id=correlation_id, order_id=order_id)
    token = _CORRELATION.set(ctx)
    try:
        yield ctx
    finally:
        _CORRELATION.reset(token)


def _is_valid_correlation_id(value: str) -> bool:
    return CORRELATION_ID_RE.match(value) is not None


def resolve_correlation_id(headers: Mapping[str, str]) -> str | None:
    """Resolve the correlation id from inbound headers (TM-02 validation).

    Returns None when the header is absent. The inbound value is untrusted:
    it must match :data:`CORRELATION_ID_RE` (≤ 64 chars, ``[A-Za-z0-9._-]``
    only, no control characters). On mismatch the value is discarded and a
    fresh id is generated instead; the rejection is logged at debug with the
    rejected value **redacted** — it is never echoed into logs, the response
    header or the event envelope. Only validated ids are ever returned.
    """
    lowered = {key.lower(): value for key, value in headers.items()}
    raw = lowered.get(CORRELATION_HEADER.lower())
    if raw is None:
        return None
    if not _is_valid_correlation_id(raw):
        _logger.debug(
            "inbound %s header rejected (value redacted); generating a fresh correlation id",
            CORRELATION_HEADER,
        )
        return new_correlation_id()
    return raw


def resolve_correlation_value(value: str | None) -> str:
    """Validate one correlation id carried **outside** HTTP headers (TM-02).

    The same validation + substitution :func:`resolve_correlation_id` applies
    to the inbound ``X-Correlation-Id`` header, for ids that arrive in a
    message envelope or another untrusted carrier (e.g. the async command
    envelope's ``correlationId`` — a pass-through of the end caller's header,
    so the producer trust boundary does not extend to its content): a value
    matching :data:`CORRELATION_ID_RE` is returned as-is; ``None`` or a
    mismatch yields a fresh id. The rejected value is logged at debug
    **redacted** — never echoed into logs, responses or event envelopes.
    """
    if value is not None and _is_valid_correlation_id(value):
        return value
    if value is not None:
        _logger.debug(
            "correlation id rejected (value redacted); generating a fresh correlation id"
        )
    return new_correlation_id()


class CorrelationFilter(logging.Filter):
    """Guarantee every log record carries a ``correlation_id``.

    Attached to the Powertools logger's handler by :func:`setup_observability`.
    Sets ``record.correlation_id`` from the active context; when no context is
    active (import-time records, background tasks) it generates one, so the
    "every record" guarantee never depends on call discipline.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        if not hasattr(record, "correlation_id"):
            ctx = get_correlation()
            record.correlation_id = (
                ctx.correlation_id if ctx is not None else new_correlation_id()
            )
        return True


@dataclass(frozen=True)
class Observability:
    """The observability trio built once per environment."""

    logger: Logger
    tracer: Tracer
    metrics: Metrics


def setup_observability() -> Observability:
    """Build the Powertools Logger (JSON), Tracer and Metrics.

    The Logger's JSON formatter serializes non-reserved record attributes, so
    the ``correlation_id`` set by :class:`CorrelationFilter` appears in every
    JSON line alongside ``level`` and ``message``. Service name and log level
    come from ``POWERTOOLS_SERVICE_NAME`` / ``POWERTOOLS_LOG_LEVEL`` (Powertools
    reads them itself). Outside Lambda the tracer/metrics are safe no-ops.
    """
    logger = Logger()
    # CorrelationFilter guarantees correlation_id on every record; RedactionFilter
    # masks sensitive-keyed extras and secret-shaped tokens (design: secrets —
    # "attached to the Powertools logger handler by setup_observability()").
    logger.logger_handler.addFilter(CorrelationFilter())
    logger.logger_handler.addFilter(RedactionFilter())
    return Observability(logger=logger, tracer=Tracer(), metrics=Metrics())


# --------------------------------------------------------------------------
# Async-boundary helpers (design: observability, HLD question 7)
# --------------------------------------------------------------------------


def stamp_async_invocation(payload: dict[str, Any]) -> dict[str, Any]:
    """Stamp the active correlation context into an async-invocation payload.

    Returns a shallow copy with ``payload["galaxy"] = {"correlationId": ...,
    "orderId": ...}``. Raises ``ValueError`` when no correlation context is
    active — fail fast, never silently drop the trace.
    """
    ctx = get_correlation()
    if ctx is None:
        raise ValueError(
            "stamp_async_invocation requires an active correlation context "
            "(use use_correlation(...))"
        )
    stamped = dict(payload)
    stamped[GALAXY_CONTEXT_KEY] = {
        "correlationId": ctx.correlation_id,
        "orderId": ctx.order_id,
    }
    return stamped


class LambdaClient(Protocol):
    """The injectable seam for :func:`invoke_async` (review-code-9).

    A structural match for a boto3 Lambda client's ``invoke``; typing the seam
    lets mypy catch signature drift instead of accepting ``Any``.
    """

    def invoke(self, **kwargs: Any) -> dict[str, Any]: ...


def invoke_async(
    client: LambdaClient,
    function_name: str,
    payload: dict[str, Any],
    *,
    invocation_type: str = "Event",
) -> dict[str, Any]:
    """Invoke a Lambda asynchronously with the correlation context stamped in.

    ``client`` is an injectable boto3 Lambda client (no module-level client).
    The payload is stamped via :func:`stamp_async_invocation` before the call.

    **TM-06 (design rule, enforced at code review):** ``function_name`` MUST be
    a compile-time constant per call site (module-level constant or literal).
    It must NEVER be derived from request input, event data, database rows or
    any other runtime-influenced value — a request-derived target would be an
    invocation-injection vector (arbitrary Lambda invocation).
    """
    stamped = stamp_async_invocation(payload)
    response: dict[str, Any] = client.invoke(
        FunctionName=function_name,
        InvocationType=invocation_type,
        Payload=json.dumps(stamped).encode("utf-8"),
    )
    return response


@contextmanager
def restore_correlation(
    event: dict[str, Any],
) -> Iterator[CorrelationContext | None]:
    """Restore the correlation context on the receiving side of an async edge.

    Shared by async-invocation handlers and (change 4) event consumers. Both
    sources are accepted:

    1. ``event["galaxy"]["correlationId"]`` — async invocation payload shape;
    2. ``event["correlationid"]`` — CloudEvents envelope extension shape.

    TM-02: both sources are untrusted at the boundary — the id must pass
    :data:`CORRELATION_ID_RE` before entering the logger context; an invalid
    id is discarded and a fresh one generated (debug log, rejected value
    redacted). Enters :func:`use_correlation` when an id is found (valid or
    replaced); yields None otherwise.
    """
    raw: Any = None
    galaxy = event.get(GALAXY_CONTEXT_KEY)
    if isinstance(galaxy, dict):
        raw = galaxy.get("correlationId")
    if raw is None:
        raw = event.get("correlationid")

    if raw is None:
        yield None
        return

    if not isinstance(raw, str) or not _is_valid_correlation_id(raw):
        _logger.debug(
            "inbound correlation id rejected at async boundary (value redacted); "
            "restoring a freshly generated id instead"
        )
        raw = new_correlation_id()

    order_id = galaxy.get("orderId") if isinstance(galaxy, dict) else None
    with use_correlation(raw, order_id if isinstance(order_id, str) else None) as ctx:
        yield ctx

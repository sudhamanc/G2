"""Per-invocation state shared across the handler stack.

The Lambda invocation context is invocation-scoped state like the
correlation id: :func:`galaxy_common.handler.tmf_handler` sets it once for
the duration of one invocation, and components below the handler's
parsed-request seam read it. The idempotency gateway needs it to stamp the
in-progress expiry on idempotency records (the invocation's own deadline —
test-1: without it, an invocation killed at its timeout strands the record
IN_PROGRESS for the full retention and every same-key re-dispatch is
blocked). A ContextVar keeps this safe across threads/async tasks.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any

__all__ = ["current_lambda_context", "use_lambda_context"]

_current_lambda_context: ContextVar[Any] = ContextVar(
    "galaxy_lambda_context", default=None
)


def current_lambda_context() -> Any:
    """The invocation's Lambda context, or ``None`` outside a handler."""
    return _current_lambda_context.get()


@contextmanager
def use_lambda_context(context: Any) -> Iterator[None]:
    """Set the invocation's Lambda context for the duration of one block."""
    token = _current_lambda_context.set(context)
    try:
        yield
    finally:
        _current_lambda_context.reset(token)

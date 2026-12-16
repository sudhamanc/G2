"""The failure classification shared by the async consumers (the
project-management ``domain.is_permanent`` pattern).

**Permanent** (acked — retrying cannot help and must never become a double
effect): ``TmfApiError`` of the 400/401/403/404/409 kinds (invalid envelope,
policy deny, unknown id, a stale command's rejected transition) and
validation errors.

**Transient** (raised → SQS redelivery → DLQ after 5): everything else —
DSQL/OCC exhaustion (``OccExhaustedError``), policy service unavailable
(503 ``PolicyServiceUnavailable``), upstream outages, connection losses.
"""

from __future__ import annotations

from galaxy_common.db import OccExhaustedError
from galaxy_common.tmf import TmfApiError, TmfErrorKind

__all__ = ["is_permanent"]

#: The TmfApiError kinds that are permanent (acked) on the consumer path.
_PERMANENT_KINDS = frozenset(
    {
        TmfErrorKind.VALIDATION,
        TmfErrorKind.AUTHENTICATION,
        TmfErrorKind.AUTHORIZATION,
        TmfErrorKind.NOT_FOUND,
        TmfErrorKind.STATE_CONFLICT,
    }
)


def is_permanent(exc: BaseException) -> bool:
    """True when the exception is a permanent (acked) failure."""
    if isinstance(exc, TmfApiError):
        return exc.kind in _PERMANENT_KINDS
    if isinstance(exc, OccExhaustedError):
        return False  # transient — the queue owns the retry
    return False

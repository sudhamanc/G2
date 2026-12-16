"""The Cosmos callback dispatcher (design §5, §10 — task 6.3).

``handler`` is ``build_dispatcher(COSMO_PROFILE).handler`` — the SQS fast
lane's ``{workId}`` messages and the Scheduler ``rate(1 minute)`` backstop
scan over one idempotent delivery path (ADR-0021).
"""

from __future__ import annotations

from typing import Any

from fulfillment_core.dispatch import build_dispatcher

from cosmos_simulator.profile import COSMO_PROFILE

__all__ = ["handler"]

_dispatch = build_dispatcher(COSMO_PROFILE)


def handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    """The Lambda entry point (SQS ESM batch + Scheduler empty payload)."""
    result: dict[str, Any] = _dispatch(event, context)
    return result

"""The OSO simulator Lambda entry point (design §10 — task 6.3).

``handler`` is ``build_router(OSO_PROFILE).handler`` — the API-Gateway v2
proxy handler over the disjoint ``/v1/*`` (vendor, ``X-Api-Key``) and
``/_sim/oso/*`` (control, Cognito JWT + ``admin``) surfaces.
"""

from __future__ import annotations

from typing import Any

from fulfillment_core.router import build_router

from oso_simulator.profile import OSO_PROFILE

__all__ = ["handler", "reset_api_key_cache"]

_router = build_router(OSO_PROFILE)


def handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    """The Lambda entry point."""
    return _router.handler(event, context)


def reset_api_key_cache() -> None:
    """Drop the cached API key (test teardown)."""
    from fulfillment_core.router import reset_api_key_cache as _reset

    _reset()

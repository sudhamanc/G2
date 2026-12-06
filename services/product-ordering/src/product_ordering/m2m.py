"""The dedicated M2M token provider for product-ordering (ADR-0003/0004).

The client secret lives only in Secrets Manager
(``galaxy/dev/product-ordering/m2m-client-secret`` — the SecretString IS the
secret), is read at run time, exchanged at ``GALAXY_AUTH_TOKEN_ENDPOINT`` with
``GALAXY_M2M_CLIENT_ID`` (client-credentials grant) and cached 55 min per warm
environment. **The secret value is never logged, cached or returned.** The same
token serves both audiences: the hub publish boundary and the product-catalog
read API (one client, two audiences — D4/ADR-0009).

(Implemented in task 4.1.)
"""

from __future__ import annotations

from collections.abc import Callable

__all__ = ["M2M_SECRET_NAME", "m2m_token_provider", "reset_token_cache"]

#: The dedicated M2M client secret (Secrets Manager; bound to the
#: ``product-ordering`` source component only — ADR-0003).
M2M_SECRET_NAME = "galaxy/dev/product-ordering/m2m-client-secret"


def reset_token_cache() -> None:
    """Drop the cached token (test teardown)."""


def m2m_token_provider() -> Callable[[], str]:
    """Return the token-provider callable (cached client-credentials grant)."""
    raise NotImplementedError("task 4.1")

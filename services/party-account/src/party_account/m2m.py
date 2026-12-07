"""The dedicated M2M token provider for party-account (ADR-0003/0004).

Implemented in task 3.3 (design §10): the client-credentials grant against
``GALAXY_AUTH_TOKEN_ENDPOINT`` with the secret read from Secrets Manager
(``galaxy/dev/party-account/m2m-client-secret``) at run time, warm-cached.
The secret and the token are never logged, recorded or returned.
"""

from __future__ import annotations

from collections.abc import Callable

__all__ = ["M2M_SECRET_NAME", "m2m_token_provider", "reset_token_cache"]

#: The dedicated M2M client secret (Secrets Manager; the client is bound to the
#: ``party-account`` source component only — ADR-0003 / design D9).
M2M_SECRET_NAME = "galaxy/dev/party-account/m2m-client-secret"


def m2m_token_provider() -> Callable[[], str]:
    """Return the token-provider callable (cached client-credentials grant)."""
    raise NotImplementedError("task 3.3")


def reset_token_cache() -> None:
    """Drop the cached token (test teardown)."""

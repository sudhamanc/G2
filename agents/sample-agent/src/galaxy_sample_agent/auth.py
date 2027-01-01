"""Access-token verification shared by the sample-agent runtime and gateway guard.

Task 2.1 of add-agent-runtime-and-mcp-gateway (design › Handlers › ``auth.py``).
Mirrors the validation rules of the delivered ``galaxy_common.auth`` without
importing ``py-common`` (the agent image and the guard bundle must stay free
of Lambda-service dependencies).

Validation order:

1. bearer extraction — missing/malformed -> ``MissingToken``;
2. RS256 signature against the JWKS, algorithm **pinned** to ``RS256``
   (never a default admitting ``none``/HS256 confusion); an unknown ``kid``
   triggers at most one forced refresh per URL per 60 s cooldown (D-2) and
   otherwise fails -> ``InvalidToken``;
3. ``iss`` == configured issuer and ``exp``/``nbf``/``iat`` — expired or
   not-yet-valid -> ``ExpiredToken``;
4. ``token_use == "access"`` (an ID token is rejected) -> ``InvalidTokenType``;
5. audience with API Gateway semantics (``aud`` when present, else
   ``client_id``) in the comma-split configured audience -> ``InvalidAudience``;
6. deterministic principal-kind rule: ``kind = "client"`` **iff**
   ``sub == client_id`` (never keyed on the absence of ``cognito:groups``);
   returns :class:`Caller` with ``roles`` from ``cognito:groups`` only.

No token value, claim dump or JWKS content is ever logged or included in an
error message.
"""

from __future__ import annotations

import os
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any, Literal

import jwt
from jwt import PyJWKClient
from jwt.exceptions import (
    ExpiredSignatureError,
    ImmatureSignatureError,
    PyJWTError,
)

__all__ = [
    "AuthConfig",
    "AuthFailureReason",
    "AuthenticationError",
    "Caller",
    "extract_bearer_token",
    "get_resolver",
    "reset_jwks_resolvers",
    "verify_access_token",
    "verify_user_access_token",
]

#: D-2/TM-08: at most one forced JWKS refresh per URL per 60 s cooldown.
_JWKS_REFETCH_INTERVAL_S = 60.0

#: TM-01: the only accepted signing algorithm (pinned, never a default that
#: admits ``none``/HS256 confusion).
_ALGORITHMS: list[str] = ["RS256"]

AuthFailureReason = Literal[
    "MissingToken",
    "InvalidToken",
    "ExpiredToken",
    "InvalidTokenType",
    "InvalidAudience",
    "ClientPrincipal",
]


@dataclass(frozen=True)
class AuthConfig:
    """Static authentication configuration shared by runtime and guard.

    ``issuer`` is the Cognito user-pool issuer (``GALAXY_AUTH_ISSUER``),
    ``audience`` the allowed client ids (comma-split ``GALAXY_AUTH_AUDIENCE``)
    and ``jwks_url`` the pool's JWKS endpoint (``GALAXY_AUTH_JWKS_URL``,
    derived from the fixed issuer — never from request input).
    """

    issuer: str
    audience: tuple[str, ...]
    jwks_url: str

    @classmethod
    def from_env(cls, environ: Mapping[str, str] | None = None) -> AuthConfig:
        """Build the config from ``GALAXY_AUTH_ISSUER`` /
        ``GALAXY_AUTH_JWKS_URL`` / ``GALAXY_AUTH_AUDIENCE``.

        The audience is comma-split, trimmed and empty entries dropped. A
        missing or empty variable raises ``ValueError`` naming only the
        variable (never a value).
        """
        source = os.environ if environ is None else environ
        issuer = source.get("GALAXY_AUTH_ISSUER", "").strip()
        jwks_url = source.get("GALAXY_AUTH_JWKS_URL", "").strip()
        audience = tuple(
            part.strip()
            for part in source.get("GALAXY_AUTH_AUDIENCE", "").split(",")
            if part.strip()
        )
        if not issuer:
            raise ValueError("GALAXY_AUTH_ISSUER is not configured")
        if not jwks_url:
            raise ValueError("GALAXY_AUTH_JWKS_URL is not configured")
        if not audience:
            raise ValueError("GALAXY_AUTH_AUDIENCE is not configured")
        return cls(issuer=issuer, audience=audience, jwks_url=jwks_url)


@dataclass(frozen=True)
class Caller:
    """The verified principal of one access token.

    ``kind`` follows the deterministic TM-01 rule (``sub == client_id`` ⇒
    ``"client"``, else ``"user"``); ``subject`` is the ``sub`` (user) or the
    ``client_id`` (M2M, where ``sub == client_id``); ``roles`` the
    ``cognito:groups`` only (empty for clients); ``email`` the ``email``
    claim.
    """

    kind: Literal["user", "client"]
    subject: str
    roles: tuple[str, ...] = ()
    email: str | None = None


class AuthenticationError(Exception):
    """An access token failed verification (401 at runtime / refusal at guard).

    Only the design's reason code is carried; no token value, claim dump or
    JWKS content is ever included.
    """

    def __init__(self, reason: AuthFailureReason) -> None:
        super().__init__(reason)
        self.reason: AuthFailureReason = reason


def _default_jwks_client(jwks_url: str) -> PyJWKClient:
    # cooldown_duration=60 mirrors D-2 inside PyJWKClient itself (an unknown
    # kid triggers at most one forced refresh per cooldown).
    return PyJWKClient(
        jwks_url, cache_keys=True, cooldown_duration=_JWKS_REFETCH_INTERVAL_S
    )


class _JwksResolver:
    """Cached signing-key resolver for one ``jwks_url``.

    On an unknown ``kid`` (or a JWKS fetch failure) it refetches **at most
    once per 60 s per URL** (D-2): inside the window the error propagates
    without another outbound fetch, so a storm of random-``kid`` tokens cannot
    amplify JWKS calls. The clock and the client factory are injectable for
    tests.
    """

    def __init__(
        self,
        jwks_url: str,
        *,
        client_factory: Callable[[str], Any] | None = None,
        clock: Callable[[], float] = time.monotonic,
        refetch_interval_s: float = _JWKS_REFETCH_INTERVAL_S,
    ) -> None:
        self._url = jwks_url
        self._factory = (
            client_factory if client_factory is not None else _default_jwks_client
        )
        self._clock = clock
        self._interval = refetch_interval_s
        self._client: Any = self._factory(jwks_url)
        self._last_refetch: float | None = None

    def get_signing_key(self, token: str) -> Any:
        """The JWKS signing key for the token's ``kid``.

        Raises a :class:`jwt.exceptions.PyJWTError` subclass when no key
        matches or the fetch fails (the caller maps that to 401).
        """
        try:
            return self._client.get_signing_key_from_jwt(token)
        except PyJWTError:
            now = self._clock()
            if (
                self._last_refetch is not None
                and now - self._last_refetch < self._interval
            ):
                # Inside the cooldown an unknown kid does NOT trigger another
                # outbound JWKS fetch.
                raise
            self._last_refetch = now
            # A fresh client has an empty cache: this is the one allowed
            # refetch for this window (handles Cognito key rotation).
            self._client = self._factory(self._url)
            return self._client.get_signing_key_from_jwt(token)


#: One resolver per ``jwks_url`` (created on first use; reused by a warm
#: runtime or guard environment).
_RESOLVERS: dict[str, _JwksResolver] = {}


def get_resolver(
    jwks_url: str,
    *,
    client_factory: Callable[[str], Any] | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> _JwksResolver:
    """The cached resolver for ``jwks_url`` (created on first use)."""
    resolver = _RESOLVERS.get(jwks_url)
    if resolver is None:
        resolver = _JwksResolver(jwks_url, client_factory=client_factory, clock=clock)
        _RESOLVERS[jwks_url] = resolver
    return resolver


def reset_jwks_resolvers() -> None:
    """Drop the cached JWKS resolvers (test isolation only)."""
    _RESOLVERS.clear()


def extract_bearer_token(authorization: str | None) -> str | None:
    """The token of an ``Authorization: Bearer <token>`` header, else ``None``."""
    if not authorization:
        return None
    scheme, _, token = authorization.partition(" ")
    if scheme.lower() != "bearer":
        return None
    stripped = token.strip()
    return stripped or None


def _audience_candidates(claims: Mapping[str, Any]) -> list[str]:
    """``aud`` when present, else ``client_id`` (API Gateway's semantics)."""
    aud = claims.get("aud")
    if isinstance(aud, list):
        return [str(item) for item in aud]
    if isinstance(aud, str):
        return [aud]
    client_id = claims.get("client_id")
    if isinstance(client_id, str) and client_id:
        return [client_id]
    return []


def verify_access_token(token: str | None, config: AuthConfig | None = None) -> Caller:
    """Verify an access token and return the :class:`Caller`.

    ``config`` defaults to :meth:`AuthConfig.from_env`. Raises
    :class:`AuthenticationError` with the design's reason codes:
    ``MissingToken``, ``InvalidToken``, ``ExpiredToken``,
    ``InvalidTokenType``, ``InvalidAudience``.
    """
    resolved = config if config is not None else AuthConfig.from_env()
    if not token or not token.strip():
        raise AuthenticationError("MissingToken")
    token = token.strip()

    # Signature against the JWKS, algorithm pinned (TM-01).
    resolver = get_resolver(resolved.jwks_url)
    try:
        signing_key = resolver.get_signing_key(token)
    except PyJWTError:
        raise AuthenticationError("InvalidToken") from None

    try:
        claims: dict[str, Any] = jwt.decode(
            token,
            signing_key.key,
            algorithms=_ALGORITHMS,  # TM-01: explicit pinning, never a default
            issuer=resolved.issuer,
            options={"verify_aud": False, "require": ["exp", "iat"]},
        )
    except (ExpiredSignatureError, ImmatureSignatureError):
        raise AuthenticationError("ExpiredToken") from None
    except PyJWTError:
        # Bad signature, wrong algorithm (none/HS256 confusion), bad issuer,
        # malformed token, missing exp/iat — all InvalidToken.
        raise AuthenticationError("InvalidToken") from None

    # iat is validated by PyJWT itself (verify_iat defaults to true): a
    # future iat raises ImmatureSignatureError → ExpiredToken; a non-integer
    # iat raises InvalidIssuedAtError → InvalidToken. exp/nbf likewise.
    if claims.get("token_use") != "access":
        raise AuthenticationError("InvalidTokenType")

    # Audience: `aud` when present, else `client_id` (API Gateway semantics).
    candidates = _audience_candidates(claims)
    if not any(candidate in resolved.audience for candidate in candidates):
        raise AuthenticationError("InvalidAudience")

    # Deterministic principal-kind rule (TM-01): kind = "client" iff
    # sub == client_id — never keyed on the absence of cognito:groups.
    sub = claims.get("sub")
    client_id = claims.get("client_id")
    if not isinstance(sub, str) or not sub:
        raise AuthenticationError("InvalidToken")

    if client_id == sub:
        return Caller(kind="client", subject=str(client_id), roles=())

    groups = claims.get("cognito:groups")
    roles = tuple(str(group) for group in groups) if isinstance(groups, list) else ()
    email = claims.get("email")
    return Caller(
        kind="user",
        subject=sub,
        roles=roles,
        email=email if isinstance(email, str) else None,
    )


def verify_user_access_token(
    token: str | None, config: AuthConfig | None = None
) -> Caller:
    """Verify an access token and require a **User** principal.

    A Client-kind token (``sub == client_id``) is refused with
    ``ClientPrincipal``: the runtime and guard act only for a user.
    """
    caller = verify_access_token(token, config)
    if caller.kind != "user":
        raise AuthenticationError("ClientPrincipal")
    return caller

"""Handler-side JWT authentication (add-identity-access, design › Authentication).

HTTP APIs cannot carry custom gateway responses, so the TMF-shaped 401 is
produced **handler-side**: every protected handler is built with
``tmf_handler(..., auth=AuthConfig(...))`` and this module validates the
bearer token inside the handler (after request parsing, before the core), so
the 401 log carries the request's correlation id and the verified principal
reaches the idempotency gateway and the policy helper.

Validation order (design › ``galaxy_common.auth``):

1. ``Authorization: Bearer <token>`` — missing/malformed → 401 ``MissingToken``;
2. RS256 signature against the JWKS — **algorithm pinned** with
   ``algorithms=["RS256"]`` (TM-01: never a default admitting ``none``/HS256
   confusion); bad signature/``kid`` → 401 ``InvalidToken``. A refetch
   triggered by an unknown ``kid`` is rate-limited to **at most one per
   ``jwks_url`` per 60 s** (TM-08), so random-``kid`` traffic cannot amplify
   outbound JWKS fetches;
3. ``iss`` == ``config.issuer`` and ``exp``/``nbf``/``iat`` — expired →
   401 ``ExpiredToken``;
4. ``token_use == "access"`` (TM-01: an ID token — same pool, same signature,
   carries ``cognito:groups`` — must be rejected) → missing/other → 401
   ``InvalidTokenType``;
5. audience with API Gateway's semantics — ``aud`` when present, else
   ``client_id`` (M2M client-credentials tokens carry no ``aud``) → mismatch →
   401 ``InvalidAudience``;
6. build the :class:`Caller` with the **deterministic principal-kind rule**
   (TM-01): ``kind = "client"`` **iff** ``sub == client_id`` — *never* keyed on
   the absence of ``cognito:groups`` (a group-less user must stay a ``User``;
   a ``Client`` would gain the M2M demo permit). Store it in the contextvar
   (:func:`current_caller`) and return it.

No token value, claim dump or JWKS response is ever logged.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any, Literal

import jwt
from jwt import PyJWKClient
from jwt.exceptions import (
    ExpiredSignatureError,
    ImmatureSignatureError,
    PyJWTError,
)

from galaxy_common.tmf import TmfApiError, TmfErrorKind

__all__ = [
    "AuthConfig",
    "Caller",
    "authenticate",
    "current_caller",
    "get_resolver",
    "reset_jwks_resolvers",
    "use_caller",
]

#: TM-08: at most one JWKS refetch per ``jwks_url`` per window (seconds).
_JWKS_REFETCH_INTERVAL_S = 60.0

#: The only accepted signing algorithm (TM-01: pinned — never a default that
#: admits ``none``/HS256 confusion; the pool's JWKS keys are RS256-only).
_ALGORITHMS: list[str] = ["RS256"]


@dataclass(frozen=True)
class AuthConfig:
    """Static authentication configuration for one protected API.

    ``issuer`` is the Cognito user-pool issuer
    (``https://cognito-idp.<region>.amazoncognito.com/<userPoolId>``);
    ``audience`` the allowed client ids (PKCE client + M2M client);
    ``jwks_url`` the pool's JWKS endpoint (derived from the fixed issuer —
    never from request input).
    """

    issuer: str
    audience: tuple[str, ...]
    jwks_url: str


@dataclass(frozen=True)
class Caller:
    """The verified principal of one request.

    ``kind`` follows the deterministic TM-01 rule (``sub == client_id`` ⇒
    ``"client"``, else ``"user"``); ``subject`` is the ``sub`` (user) or the
    ``client_id`` (M2M, where ``sub == client_id``); ``roles`` the
    ``cognito:groups`` (empty for clients); ``email`` the ``email`` claim.
    """

    kind: Literal["user", "client"]
    subject: str
    roles: tuple[str, ...] = ()
    email: str | None = None


# --------------------------------------------------------------------------
# Verified-caller contextvar (read by the policy helper and the idempotency
# principal binding — TM-01).
# --------------------------------------------------------------------------

_current_caller: ContextVar[Caller | None] = ContextVar(
    "galaxy_current_caller", default=None
)


def current_caller() -> Caller | None:
    """The verified :class:`Caller` of the current request, if any."""
    return _current_caller.get()


@contextmanager
def use_caller(caller: Caller | None) -> Iterator[Caller | None]:
    """Set the verified-caller contextvar for the duration of one block.

    ``tmf_handler`` wraps each request in ``use_caller(None)`` so a caller
    never leaks across invocations in a warm environment; tests use it to
    stage a principal without minting tokens.
    """
    token = _current_caller.set(caller)
    try:
        yield caller
    finally:
        _current_caller.reset(token)


# --------------------------------------------------------------------------
# JWKS resolution (one cached resolver per jwks_url; TM-08 refetch bound).
# --------------------------------------------------------------------------


def _default_jwks_client(jwks_url: str) -> Any:
    # cooldown_duration=60 mirrors the TM-08 bound inside PyJWKClient itself
    # (an unknown kid triggers at most one forced refresh per cooldown).
    return PyJWKClient(
        jwks_url, cache_keys=True, cooldown_duration=_JWKS_REFETCH_INTERVAL_S
    )


class _JwksResolver:
    """Cached signing-key resolver for one ``jwks_url``.

    On an unknown ``kid`` (or a JWKS fetch failure) it refetches **at most
    once per :data:`_JWKS_REFETCH_INTERVAL_S` per URL** (TM-08): within the
    window the error propagates without another outbound fetch, so a storm of
    random-``kid`` tokens cannot amplify JWKS calls. The clock and the client
    factory are injectable for tests.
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
        matches or the fetch fails (the caller maps that to 401
        ``InvalidToken``).
        """
        try:
            return self._client.get_signing_key_from_jwt(token)
        except PyJWTError:
            now = self._clock()
            if (
                self._last_refetch is not None
                and now - self._last_refetch < self._interval
            ):
                # TM-08: inside the window an unknown kid does NOT trigger
                # another outbound JWKS fetch.
                raise
            self._last_refetch = now
            # A fresh client has an empty cache: this is the one allowed
            # refetch for this window (handles Cognito key rotation).
            self._client = self._factory(self._url)
            return self._client.get_signing_key_from_jwt(token)


#: Module-level resolver cache: one resolver per ``jwks_url`` per warm
#: environment (Lambda reuses it across invocations).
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


# --------------------------------------------------------------------------
# authenticate()
# --------------------------------------------------------------------------


def _lowered_headers(event: Mapping[str, Any]) -> dict[str, str]:
    raw = event.get("headers")
    if not isinstance(raw, Mapping):
        return {}
    return {str(key).lower(): str(value) for key, value in raw.items()}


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


def authenticate(event: Mapping[str, Any], config: AuthConfig) -> Caller:
    """Verify the bearer token of ``event`` and return the :class:`Caller`.

    Raises ``TmfApiError(AUTHENTICATION, reason=...)`` (→ TMF 401) with the
    design's reasons: ``MissingToken``, ``InvalidToken``, ``ExpiredToken``,
    ``InvalidTokenType``, ``InvalidAudience``. On success the caller is stored
    in the verified-caller contextvar (:func:`current_caller`).
    """
    # 1. Bearer extraction — missing/malformed → MissingToken.
    authorization = _lowered_headers(event).get("authorization", "")
    scheme, _, token = authorization.partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        raise TmfApiError(TmfErrorKind.AUTHENTICATION, reason="MissingToken")
    token = token.strip()

    # 2. Signature against the JWKS, algorithm pinned (TM-01).
    resolver = get_resolver(config.jwks_url)
    try:
        signing_key = resolver.get_signing_key(token)
    except PyJWTError:
        raise TmfApiError(TmfErrorKind.AUTHENTICATION, reason="InvalidToken") from None

    try:
        claims: dict[str, Any] = jwt.decode(
            token,
            signing_key.key,
            algorithms=_ALGORITHMS,  # TM-01: explicit pinning, never a default
            issuer=config.issuer,
            options={"verify_aud": False, "require": ["exp", "iat"]},
        )
    except (ExpiredSignatureError, ImmatureSignatureError):
        raise TmfApiError(TmfErrorKind.AUTHENTICATION, reason="ExpiredToken") from None
    except PyJWTError:
        # Bad signature, wrong algorithm (none/HS256 confusion), bad issuer,
        # malformed token, missing exp/iat — all InvalidToken.
        raise TmfApiError(TmfErrorKind.AUTHENTICATION, reason="InvalidToken") from None

    # iat is validated by PyJWT itself (verify_iat defaults to true: a future
    # iat raises ImmatureSignatureError → ExpiredToken; a non-integer iat
    # raises InvalidIssuedAtError → InvalidToken). exp/nbf likewise.

    # 4. token_use == "access" (TM-01: reject ID-token substitution).
    if claims.get("token_use") != "access":
        raise TmfApiError(TmfErrorKind.AUTHENTICATION, reason="InvalidTokenType")

    # 5. Audience: `aud` when present, else `client_id` (admits M2M tokens).
    candidates = _audience_candidates(claims)
    if not any(candidate in config.audience for candidate in candidates):
        raise TmfApiError(TmfErrorKind.AUTHENTICATION, reason="InvalidAudience")

    # 6. Deterministic principal-kind rule (TM-01): kind = "client" iff
    # sub == client_id — never keyed on the absence of cognito:groups.
    sub = claims.get("sub")
    client_id = claims.get("client_id")
    if not isinstance(sub, str) or not sub:
        raise TmfApiError(TmfErrorKind.AUTHENTICATION, reason="InvalidToken")

    if client_id == sub:
        caller = Caller(kind="client", subject=str(client_id), roles=())
    else:
        groups = claims.get("cognito:groups")
        roles = (
            tuple(str(group) for group in groups) if isinstance(groups, list) else ()
        )
        email = claims.get("email")
        caller = Caller(
            kind="user",
            subject=sub,
            roles=roles,
            email=email if isinstance(email, str) else None,
        )

    _current_caller.set(caller)
    return caller

"""Unit tests for ``galaxy_common.auth`` (tasks 3.1/3.2, TM-01/TM-08).

A fake JWKS (real RSA keys, no network) drives every validation branch: the
task's verify criterion — missing, tampered-signature, expired, ID-token,
wrong-audience, HS256 and ``none`` tokens each yield the correct TMF 401 —
plus the TM-01 deterministic kind rule and the TM-08 JWKS-refetch bound.
"""

from __future__ import annotations

import base64
import json
import time
from types import SimpleNamespace
from typing import Any

import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from jwt.exceptions import PyJWKClientError

from galaxy_common.auth import (
    AuthConfig,
    Caller,
    authenticate,
    current_caller,
    get_resolver,
    reset_jwks_resolvers,
    use_caller,
)
from galaxy_common.tmf import TmfApiError, TmfErrorKind

ISSUER = "https://cognito-idp.us-east-2.amazonaws.com/us-east-2_test"
JWKS_URL = f"{ISSUER}/.well-known/jwks.json"
KID = "test-key-1"


def _b64url_int(value: int) -> str:
    byte_length = max(1, (value.bit_length() + 7) // 8)
    return (
        base64.urlsafe_b64encode(value.to_bytes(byte_length, "big"))
        .rstrip(b"=")
        .decode()
    )


def _generate_key_pair() -> tuple[str, str, dict[str, str]]:
    """(private PEM, public PEM, JWKS entry) for one fresh RSA key."""
    private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    private_pem = private.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode()
    public_pem = (
        private.public_key()
        .public_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PublicFormat.SubjectPublicKeyInfo,
        )
        .decode()
    )
    numbers = private.public_key().public_numbers()
    jwk = {
        "kty": "RSA",
        "use": "sig",
        "alg": "RS256",
        "kid": KID,
        "n": _b64url_int(numbers.n),
        "e": _b64url_int(numbers.e),
    }
    return private_pem, public_pem, jwk


@pytest.fixture(scope="module")
def key_material() -> tuple[str, str, dict[str, str], str]:
    """Signing key, verification key, JWKS entry, and a *different* signing
    key (for the tampered-signature test)."""
    private_pem, public_pem, jwk = _generate_key_pair()
    other_private_pem, _other_public, _other_jwk = _generate_key_pair()
    return private_pem, public_pem, jwk, other_private_pem


class _FakeJwksClient:
    """Mimics PyJWKClient: counts instantiations (one outbound fetch each)
    and raises PyJWKClientError for unknown kids (as the real client does)."""

    def __init__(self, keys: dict[str, str], counter: list[int]) -> None:
        self._keys = keys
        counter.append(1)

    def get_signing_key_from_jwt(self, token: str) -> Any:
        header = jwt.get_unverified_header(token)
        kid = header.get("kid")
        if kid not in self._keys:
            raise PyJWKClientError(f"Unable to find a signing key that matches '{kid}'")
        return SimpleNamespace(key=self._keys[kid])


class _FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


@pytest.fixture(autouse=True)
def _isolate_caller_contextvar() -> Any:
    """authenticate() stores the caller in a contextvar that survives across
    tests in one thread; reset it around every test."""
    with use_caller(None):
        yield


@pytest.fixture
def env(key_material: tuple[str, str, dict[str, str], str]):
    private_pem, public_pem, jwk, other_private_pem = key_material
    counter: list[int] = []
    clock = _FakeClock()
    config = AuthConfig(
        issuer=ISSUER,
        audience=("client-web", "client-m2m"),
        jwks_url=JWKS_URL,
    )

    def factory(_url: str) -> _FakeJwksClient:
        return _FakeJwksClient({jwk["kid"]: public_pem}, counter)

    reset_jwks_resolvers()
    get_resolver(JWKS_URL, client_factory=factory, clock=clock)

    yield SimpleNamespace(
        config=config,
        private_pem=private_pem,
        other_private_pem=other_private_pem,
        factory=factory,
        counter=counter,
        clock=clock,
    )
    reset_jwks_resolvers()


def _event(token: str | None, *, header: str = "Authorization") -> dict[str, Any]:
    headers = {} if token is None else {header: f"Bearer {token}"}
    return {"headers": headers}


def _user_claims(**overrides: Any) -> dict[str, Any]:
    now = int(time.time())
    claims: dict[str, Any] = {
        "sub": "user-sub-1",
        "token_use": "access",
        "iss": ISSUER,
        "exp": now + 3600,
        "iat": now,
        "client_id": "client-web",
        "aud": "client-web",
        "cognito:groups": ["admin"],
        "email": "admin@example.com",
    }
    claims.update(overrides)
    return claims


def _m2m_claims(**overrides: Any) -> dict[str, Any]:
    now = int(time.time())
    claims: dict[str, Any] = {
        # Cognito sets sub == client_id only for client-credentials tokens.
        "sub": "client-m2m",
        "client_id": "client-m2m",
        "token_use": "access",
        "iss": ISSUER,
        "exp": now + 3600,
        "iat": now,
    }
    claims.update(overrides)
    return claims


def _sign(claims: dict[str, Any], env: Any, *, kid: str = KID, **kwargs: Any) -> str:
    return jwt.encode(
        claims, env.private_pem, algorithm="RS256", headers={"kid": kid}, **kwargs
    )


def _none_token(claims: dict[str, Any]) -> str:
    def b64(obj: Any) -> str:
        return base64.urlsafe_b64encode(json.dumps(obj).encode()).rstrip(b"=").decode()

    return f"{b64({'alg': 'none', 'typ': 'JWT', 'kid': KID})}.{b64(claims)}."


def _expect_401(reason: str, fn: Any, *args: Any) -> TmfApiError:
    with pytest.raises(TmfApiError) as exc_info:
        fn(*args)
    exc = exc_info.value
    assert exc.kind is TmfErrorKind.AUTHENTICATION
    assert exc.code == "401"
    assert exc.reason == reason
    return exc


# --------------------------------------------------------------------------
# Task 3.1 — the seven 401 branches (verify criterion)
# --------------------------------------------------------------------------


def test_missing_token_is_rejected(env: Any) -> None:
    _expect_401("MissingToken", authenticate, _event(None), env.config)
    # Wrong scheme and empty bearer are also MissingToken.
    basic = jwt.encode(
        _user_claims(), env.private_pem, algorithm="RS256", headers={"kid": KID}
    )
    _expect_401(
        "MissingToken",
        authenticate,
        {"headers": {"Authorization": f"Basic {basic}"}},
        env.config,
    )
    _expect_401(
        "MissingToken",
        authenticate,
        {"headers": {"Authorization": "Bearer "}},
        env.config,
    )


def test_tampered_signature_is_rejected(env: Any) -> None:
    # Signed with a DIFFERENT RSA key but the same kid: signature must fail.
    token = jwt.encode(
        _user_claims(), env.other_private_pem, algorithm="RS256", headers={"kid": KID}
    )
    _expect_401("InvalidToken", authenticate, _event(token), env.config)


def test_expired_token_is_rejected(env: Any) -> None:
    token = _sign(_user_claims(exp=int(time.time()) - 100), env)
    _expect_401("ExpiredToken", authenticate, _event(token), env.config)


def test_id_token_is_rejected(env: Any) -> None:
    # TM-01: an ID token (same pool, same signature, carries cognito:groups)
    # must not pass as an access token.
    token = _sign(_user_claims(token_use="id"), env)
    _expect_401("InvalidTokenType", authenticate, _event(token), env.config)


def test_missing_token_use_is_rejected(env: Any) -> None:
    claims = _user_claims()
    claims.pop("token_use")
    token = _sign(claims, env)
    _expect_401("InvalidTokenType", authenticate, _event(token), env.config)


def test_wrong_audience_is_rejected(env: Any) -> None:
    # `aud` present wins over client_id (API Gateway semantics).
    token = _sign(_user_claims(aud="client-other", client_id="client-other"), env)
    _expect_401("InvalidAudience", authenticate, _event(token), env.config)


def test_hs256_token_is_rejected(env: Any) -> None:
    # TM-01/T-6: algorithm confusion — an HS256 token signed with a guessable
    # secret must be rejected because algorithms=["RS256"] is pinned.
    token = jwt.encode(
        _user_claims(), "attacker-secret", algorithm="HS256", headers={"kid": KID}
    )
    _expect_401("InvalidToken", authenticate, _event(token), env.config)


def test_none_algorithm_token_is_rejected(env: Any) -> None:
    token = _none_token(_user_claims())
    _expect_401("InvalidToken", authenticate, _event(token), env.config)


# --------------------------------------------------------------------------
# Further validation branches
# --------------------------------------------------------------------------


def test_wrong_issuer_is_rejected(env: Any) -> None:
    token = _sign(_user_claims(iss="https://evil.example/pool"), env)
    _expect_401("InvalidToken", authenticate, _event(token), env.config)


def test_nbf_in_the_future_is_rejected(env: Any) -> None:
    token = _sign(_user_claims(nbf=int(time.time()) + 3600), env)
    _expect_401("ExpiredToken", authenticate, _event(token), env.config)


def test_iat_in_the_future_is_rejected(env: Any) -> None:
    # PyJWT validates iat (verify_iat defaults to true): a future iat raises
    # ImmatureSignatureError, mapped to ExpiredToken ("not yet valid").
    token = _sign(_user_claims(iat=int(time.time()) + 3600), env)
    _expect_401("ExpiredToken", authenticate, _event(token), env.config)


def test_missing_exp_is_rejected(env: Any) -> None:
    claims = _user_claims()
    claims.pop("exp")
    token = _sign(claims, env)
    _expect_401("InvalidToken", authenticate, _event(token), env.config)


def test_unknown_kid_is_rejected(env: Any) -> None:
    token = _sign(_user_claims(), env, kid="unknown-kid")
    _expect_401("InvalidToken", authenticate, _event(token), env.config)


def test_mixed_case_authorization_header_is_accepted(env: Any) -> None:
    token = _sign(_user_claims(), env)
    caller = authenticate(_event(token, header="AUTHORIZATION"), env.config)
    assert caller.kind == "user"


# --------------------------------------------------------------------------
# Task 3.2 — principal-kind rule, contextvar, refetch bound
# --------------------------------------------------------------------------


def test_valid_user_token_builds_user_caller(env: Any) -> None:
    token = _sign(_user_claims(), env)
    caller = authenticate(_event(token), env.config)
    assert caller == Caller(
        kind="user",
        subject="user-sub-1",
        roles=("admin",),
        email="admin@example.com",
    )
    # The verified caller is stored for the policy helper / idempotency.
    assert current_caller() == caller


def test_groupless_user_is_never_classified_as_client(env: Any) -> None:
    # TM-01: the kind rule keys on sub == client_id — NEVER on the absence of
    # cognito:groups. A group-less user must stay a User (a Client would gain
    # the m2mReadDemoCollection permit and see all demo records).
    claims = _user_claims(sub="user-sub-no-groups")
    claims.pop("cognito:groups")
    claims.pop("email")
    token = _sign(claims, env)
    caller = authenticate(_event(token), env.config)
    assert caller.kind == "user"
    assert caller.roles == ()
    assert caller.subject == "user-sub-no-groups"


def test_m2m_token_is_classified_as_client(env: Any) -> None:
    # sub == client_id (Cognito sets this only for client-credentials tokens);
    # no aud claim — the client_id claim carries the audience.
    token = _sign(_m2m_claims(), env)
    caller = authenticate(_event(token), env.config)
    assert caller == Caller(kind="client", subject="client-m2m", roles=())


def test_aud_list_containing_an_allowed_client_is_accepted(env: Any) -> None:
    token = _sign(_user_claims(aud=["client-other", "client-web"]), env)
    caller = authenticate(_event(token), env.config)
    assert caller.kind == "user"


def test_use_caller_scopes_the_contextvar() -> None:
    caller = Caller(kind="user", subject="staged-sub", roles=())
    assert current_caller() is None
    with use_caller(caller):
        assert current_caller() == caller
    assert current_caller() is None


def test_jwks_refetch_is_bounded_per_window(env: Any) -> None:
    # TM-08: a storm of random-kid tokens triggers at most ONE refetch per
    # jwks_url per 60 s window (initial client + one refetch = 2 fetches).
    fetches_before = len(env.counter)
    for i in range(50):
        token = _sign(_user_claims(sub=f"user-{i}"), env, kid=f"random-{i}")
        _expect_401("InvalidToken", authenticate, _event(token), env.config)
    # One refetch happened for the whole storm (the first unknown kid), then
    # the window suppressed every further refetch.
    assert len(env.counter) == fetches_before + 1

    # After the window elapses, exactly one more refetch is allowed.
    env.clock.advance(61)
    token = _sign(_user_claims(), env, kid="random-after-window")
    _expect_401("InvalidToken", authenticate, _event(token), env.config)
    assert len(env.counter) == fetches_before + 2

    # And the next storm within the new window is bounded again.
    for i in range(20):
        token = _sign(_user_claims(sub=f"user-{i}"), env, kid=f"random2-{i}")
        _expect_401("InvalidToken", authenticate, _event(token), env.config)
    assert len(env.counter) == fetches_before + 2

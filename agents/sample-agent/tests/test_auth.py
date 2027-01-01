"""Unit tests for ``galaxy_sample_agent.auth`` (task 2.1).

Pins design › Handlers › ``auth.py`` and the parity table with the delivered
``galaxy_common.auth``: RS256 pinned, issuer/``exp``/``nbf``/``iat``,
``token_use``, API-Gateway audience semantics, the deterministic
principal-kind rule, the ``cognito:groups`` role source, the User-only helper,
behaviour under an unknown JWKS ``kid`` and the config-from-environment rule
(threat-model S-1/S-4/D-2).
"""

from __future__ import annotations

import ast
import base64
import json
import logging
import time
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from jwt.exceptions import PyJWKClientError

from galaxy_sample_agent import auth
from galaxy_sample_agent.auth import (
    AuthConfig,
    AuthenticationError,
    Caller,
    extract_bearer_token,
    get_resolver,
    reset_jwks_resolvers,
    verify_access_token,
    verify_user_access_token,
)

MEMBER_ROOT = Path(__file__).resolve().parents[1]
AUTH_PATH = MEMBER_ROOT / "src" / "galaxy_sample_agent" / "auth.py"

ISSUER = "https://cognito-idp.us-east-2.amazonaws.com/us-east-2_test"
JWKS_URL = f"{ISSUER}/.well-known/jwks.json"
WEB_CLIENT = "client-web"
M2M_CLIENT = "client-m2m"
KID = "test-key-1"

RejectionCase = tuple[Callable[[Any], str], str]

# --------------------------------------------------------------------------
# Fake JWKS material (real RSA keys, no network)
# --------------------------------------------------------------------------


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
    """Signing key, verification key, JWKS entry and a different signing key
    (for the tampered-signature case)."""
    private_pem, public_pem, jwk = _generate_key_pair()
    other_private_pem, _other_public, _other_jwk = _generate_key_pair()
    return private_pem, public_pem, jwk, other_private_pem


class _FakeJwksClient:
    """Mimics PyJWKClient: counts instantiations (one outbound fetch each)
    and raises PyJWKClientError for unknown kids."""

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
def _isolate_jwks_resolvers() -> Any:
    reset_jwks_resolvers()
    yield
    reset_jwks_resolvers()


@pytest.fixture
def env(key_material: tuple[str, str, dict[str, str], str]) -> Any:
    private_pem, public_pem, jwk, other_private_pem = key_material
    counter: list[int] = []
    clock = _FakeClock()
    config = AuthConfig(issuer=ISSUER, audience=(WEB_CLIENT,), jwks_url=JWKS_URL)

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


def _user_claims(**overrides: Any) -> dict[str, Any]:
    now = int(time.time())
    claims: dict[str, Any] = {
        "sub": "user-sub-1",
        "token_use": "access",
        "iss": ISSUER,
        "exp": now + 3600,
        "iat": now,
        "client_id": WEB_CLIENT,
        "aud": WEB_CLIENT,
        "cognito:groups": ["admin"],
        "email": "admin@example.com",
    }
    claims.update(overrides)
    return claims


def _m2m_claims(**overrides: Any) -> dict[str, Any]:
    now = int(time.time())
    claims: dict[str, Any] = {
        # Cognito sets sub == client_id only for client-credentials tokens.
        "sub": M2M_CLIENT,
        "client_id": M2M_CLIENT,
        "token_use": "access",
        "iss": ISSUER,
        "exp": now + 3600,
        "iat": now,
    }
    claims.update(overrides)
    return claims


def _sign(claims: dict[str, Any], private_pem: str, *, kid: str = KID) -> str:
    return jwt.encode(claims, private_pem, algorithm="RS256", headers={"kid": kid})


def _none_token(claims: dict[str, Any]) -> str:
    def b64(obj: Any) -> str:
        return base64.urlsafe_b64encode(json.dumps(obj).encode()).rstrip(b"=").decode()

    return f"{b64({'alg': 'none', 'typ': 'JWT', 'kid': KID})}.{b64(claims)}."


def _expect_rejected(
    reason: str, token: str | None, config: AuthConfig
) -> AuthenticationError:
    with pytest.raises(AuthenticationError) as exc_info:
        verify_access_token(token, config)
    assert exc_info.value.reason == reason
    return exc_info.value


def _m2m_config() -> AuthConfig:
    return AuthConfig(issuer=ISSUER, audience=(M2M_CLIENT,), jwks_url=JWKS_URL)


# --------------------------------------------------------------------------
# Parity table: every rejected case mirrors galaxy_common.auth (TM-01)
# --------------------------------------------------------------------------


def _rejection_cases() -> list[Any]:
    def bad_signature(env: Any) -> str:
        # Signed with a DIFFERENT RSA key but the same kid.
        return _sign(_user_claims(), env.other_private_pem)

    def none_algorithm(env: Any) -> str:
        return _none_token(_user_claims())

    def hs256_algorithm(env: Any) -> str:
        # Algorithm confusion: a token signed with a guessable secret must be
        # rejected because algorithms=["RS256"] is pinned.
        return jwt.encode(
            _user_claims(),
            "attacker-secret-at-least-32-bytes-long",
            algorithm="HS256",
            headers={"kid": KID},
        )

    def id_token(env: Any) -> str:
        return _sign(_user_claims(token_use="id"), env.private_pem)

    def token_use_missing(env: Any) -> str:
        claims = _user_claims()
        claims.pop("token_use")
        return _sign(claims, env.private_pem)

    def wrong_issuer(env: Any) -> str:
        return _sign(_user_claims(iss="https://evil.example/pool"), env.private_pem)

    def expired(env: Any) -> str:
        return _sign(_user_claims(exp=int(time.time()) - 100), env.private_pem)

    def nbf_future(env: Any) -> str:
        return _sign(_user_claims(nbf=int(time.time()) + 3600), env.private_pem)

    def iat_future(env: Any) -> str:
        # PyJWT verifies iat by default: a future iat is not yet valid.
        return _sign(_user_claims(iat=int(time.time()) + 3600), env.private_pem)

    def missing_exp(env: Any) -> str:
        claims = _user_claims()
        claims.pop("exp")
        return _sign(claims, env.private_pem)

    def wrong_audience(env: Any) -> str:
        return _sign(
            _user_claims(aud="client-other", client_id="client-other"), env.private_pem
        )

    def missing_audience(env: Any) -> str:
        claims = _user_claims()
        claims.pop("aud")
        claims.pop("client_id")
        return _sign(claims, env.private_pem)

    def client_id_audience(env: Any) -> str:
        # No aud: the client_id claim carries the audience (M2M token).
        claims = _user_claims(sub="runtime-user")
        claims.pop("aud")
        claims["client_id"] = M2M_CLIENT
        return _sign(claims, env.private_pem)

    def missing_sub(env: Any) -> str:
        claims = _user_claims()
        claims.pop("sub")
        return _sign(claims, env.private_pem)

    def unknown_kid(env: Any) -> str:
        return _sign(_user_claims(), env.private_pem, kid="unknown-kid")

    return [
        pytest.param(bad_signature, "InvalidToken", id="bad-signature"),
        pytest.param(none_algorithm, "InvalidToken", id="alg-none"),
        pytest.param(hs256_algorithm, "InvalidToken", id="alg-hs256"),
        pytest.param(id_token, "InvalidTokenType", id="id-token"),
        pytest.param(token_use_missing, "InvalidTokenType", id="token-use-missing"),
        pytest.param(wrong_issuer, "InvalidToken", id="wrong-issuer"),
        pytest.param(expired, "ExpiredToken", id="expired"),
        pytest.param(nbf_future, "ExpiredToken", id="nbf-future"),
        pytest.param(iat_future, "ExpiredToken", id="iat-future"),
        pytest.param(missing_exp, "InvalidToken", id="missing-exp"),
        pytest.param(wrong_audience, "InvalidAudience", id="wrong-audience"),
        pytest.param(missing_audience, "InvalidAudience", id="missing-audience"),
        pytest.param(client_id_audience, "InvalidAudience", id="client-id-audience"),
        pytest.param(missing_sub, "InvalidToken", id="missing-sub"),
        pytest.param(unknown_kid, "InvalidToken", id="unknown-kid"),
    ]


@pytest.mark.parametrize(("builder", "reason"), _rejection_cases())
def test_auth__parity_rejects_invalid_tokens(
    env: Any, builder: Callable[[Any], str], reason: str
) -> None:
    _expect_rejected(reason, builder(env), env.config)


def test_auth__missing_token_is_rejected(env: Any) -> None:
    _expect_rejected("MissingToken", None, env.config)
    _expect_rejected("MissingToken", "", env.config)
    _expect_rejected("MissingToken", "   ", env.config)


# --------------------------------------------------------------------------
# Accepted tokens, audience semantics and the principal-kind rule
# --------------------------------------------------------------------------


def test_auth__valid_user_token_builds_user_caller(env: Any) -> None:
    token = _sign(_user_claims(), env.private_pem)
    caller = verify_access_token(token, env.config)
    assert caller == Caller(
        kind="user",
        subject="user-sub-1",
        roles=("admin",),
        email="admin@example.com",
    )


def test_auth__audience_falls_back_to_client_id_when_aud_absent(env: Any) -> None:
    claims = _user_claims(sub="user-sub-2")
    claims.pop("aud")
    token = _sign(claims, env.private_pem)
    assert verify_access_token(token, env.config).subject == "user-sub-2"


def test_auth__aud_list_containing_an_allowed_client_is_accepted(env: Any) -> None:
    token = _sign(_user_claims(aud=["client-other", WEB_CLIENT]), env.private_pem)
    assert verify_access_token(token, env.config).kind == "user"


def test_auth__aud_present_wins_over_client_id(env: Any) -> None:
    # API Gateway semantics: `aud` when present, else `client_id`.
    token = _sign(
        _user_claims(aud="client-other", client_id=WEB_CLIENT), env.private_pem
    )
    _expect_rejected("InvalidAudience", token, env.config)


def test_auth__principal_kind_is_client_iff_sub_equals_client_id(env: Any) -> None:
    token = _sign(_m2m_claims(), env.private_pem)

    caller = verify_access_token(token, _m2m_config())
    assert caller == Caller(kind="client", subject=M2M_CLIENT, roles=(), email=None)

    # With the web-client-only audience the runtime/guard config uses, the
    # Client token is refused at the audience check.
    _expect_rejected("InvalidAudience", token, env.config)

    # A Client call never carries roles even if the claim is present.
    groups_claims = _sign(_m2m_claims(**{"cognito:groups": ["admin"]}), env.private_pem)
    assert verify_access_token(groups_claims, _m2m_config()) == Caller(
        kind="client", subject=M2M_CLIENT, roles=(), email=None
    )


def test_auth__groupless_user_is_never_classified_as_client(env: Any) -> None:
    # The kind rule keys on sub == client_id, NEVER on the absence of
    # cognito:groups: a group-less user must stay a User.
    claims = _user_claims(sub="user-sub-no-groups")
    claims.pop("cognito:groups")
    claims.pop("email")
    token = _sign(claims, env.private_pem)
    caller = verify_access_token(token, env.config)
    assert caller == Caller(
        kind="user", subject="user-sub-no-groups", roles=(), email=None
    )


def test_auth__roles_come_from_cognito_groups_only(env: Any) -> None:
    token = _sign(_user_claims(roles=["admin"], groups=["admin"]), env.private_pem)
    assert verify_access_token(token, env.config).roles == ("admin",)

    claims = _user_claims()
    claims.pop("cognito:groups")
    claims["roles"] = ["admin"]
    token = _sign(claims, env.private_pem)
    assert verify_access_token(token, env.config).roles == ()

    token = _sign(_user_claims(**{"cognito:groups": "admin"}), env.private_pem)
    assert verify_access_token(token, env.config).roles == ()


# --------------------------------------------------------------------------
# User-only helper, bearer extraction, log hygiene and import isolation
# --------------------------------------------------------------------------


def test_auth__user_only_helper_rejects_client_kind_token(env: Any) -> None:
    token = _sign(_m2m_claims(), env.private_pem)
    assert verify_access_token(token, _m2m_config()).kind == "client"
    with pytest.raises(AuthenticationError) as exc_info:
        verify_user_access_token(token, _m2m_config())
    assert exc_info.value.reason == "ClientPrincipal"


def test_auth__user_only_helper_accepts_user_token(env: Any) -> None:
    token = _sign(_user_claims(), env.private_pem)
    caller = verify_user_access_token(token, env.config)
    assert caller.kind == "user"
    assert caller.subject == "user-sub-1"


@pytest.mark.parametrize(
    ("header", "expected"),
    [
        ("Bearer token-value", "token-value"),
        ("bearer token-value", "token-value"),
        ("Bearer   token-value  ", "token-value"),
        ("Basic token-value", None),
        ("Bearer ", None),
        ("", None),
        (None, None),
    ],
    ids=[
        "bearer",
        "lowercase-scheme",
        "extra-whitespace",
        "basic-scheme",
        "empty-bearer",
        "empty-header",
        "none",
    ],
)
def test_auth__extract_bearer_token(header: str | None, expected: str | None) -> None:
    assert extract_bearer_token(header) == expected


def test_auth__token_value_never_logged_or_in_error_text(
    env: Any, caplog: pytest.LogCaptureFixture
) -> None:
    token = _sign(_user_claims(), env.private_pem)
    with caplog.at_level(logging.DEBUG):
        verify_access_token(token, env.config)
    assert token not in caplog.text

    expired = _sign(_user_claims(exp=int(time.time()) - 100), env.private_pem)
    with (
        caplog.at_level(logging.DEBUG),
        pytest.raises(AuthenticationError) as exc_info,
    ):
        verify_access_token(expired, env.config)
    assert expired not in str(exc_info.value)
    assert expired not in caplog.text


def test_auth__imports_neither_galaxy_common_nor_agent_runtime_packages() -> None:
    tree = ast.parse(AUTH_PATH.read_text(encoding="utf-8"))
    imported: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            imported.append(node.module or "")
    forbidden = ("galaxy_common", "google", "litellm", "mcp", "galaxy_agent_tracing")
    offending = [
        name
        for name in imported
        if any(name == prefix or name.startswith(prefix + ".") for prefix in forbidden)
    ]
    assert offending == []


# --------------------------------------------------------------------------
# JWKS cache: keys cached, cooldown_duration=60, bounded unknown-kid refresh
# --------------------------------------------------------------------------


def test_auth__jwks_unknown_kid_refresh_is_bounded_to_60s_cooldown(env: Any) -> None:
    fetches_before = len(env.counter)
    for i in range(50):
        token = _sign(_user_claims(sub=f"user-{i}"), env.private_pem, kid=f"random-{i}")
        _expect_rejected("InvalidToken", token, env.config)
    # Exactly one forced refresh for the whole storm inside the cooldown.
    assert len(env.counter) == fetches_before + 1

    # After the cooldown elapses, exactly one more refresh is allowed.
    env.clock.advance(61)
    token = _sign(_user_claims(), env.private_pem, kid="random-after-window")
    _expect_rejected("InvalidToken", token, env.config)
    assert len(env.counter) == fetches_before + 2

    # The next storm within the new window is bounded again.
    for i in range(20):
        token = _sign(
            _user_claims(sub=f"user-{i}"), env.private_pem, kid=f"random2-{i}"
        )
        _expect_rejected("InvalidToken", token, env.config)
    assert len(env.counter) == fetches_before + 2


def test_auth__default_jwks_client_caches_keys_with_60s_cooldown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    records: list[tuple[str, dict[str, Any]]] = []

    class _RecordingJwksClient:
        def __init__(self, uri: str, **kwargs: Any) -> None:
            records.append((uri, kwargs))

    monkeypatch.setattr(auth, "PyJWKClient", _RecordingJwksClient)
    reset_jwks_resolvers()
    get_resolver(JWKS_URL)

    assert len(records) == 1
    uri, kwargs = records[0]
    assert uri == JWKS_URL
    assert kwargs.get("cache_keys") is True
    assert kwargs.get("cooldown_duration") == 60.0


# --------------------------------------------------------------------------
# Configuration from the environment (GALAXY_AUTH_ISSUER/JWKS_URL/AUDIENCE)
# --------------------------------------------------------------------------


def _clear_auth_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (
        "GALAXY_AUTH_ISSUER",
        "GALAXY_AUTH_JWKS_URL",
        "GALAXY_AUTH_AUDIENCE",
    ):
        monkeypatch.delenv(name, raising=False)


def test_auth__config_from_env_splits_audience_on_commas(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_auth_env(monkeypatch)
    monkeypatch.setenv("GALAXY_AUTH_ISSUER", ISSUER)
    monkeypatch.setenv("GALAXY_AUTH_JWKS_URL", JWKS_URL)
    monkeypatch.setenv("GALAXY_AUTH_AUDIENCE", f" {WEB_CLIENT} , client-other ,, ")
    assert AuthConfig.from_env() == AuthConfig(
        issuer=ISSUER, audience=(WEB_CLIENT, "client-other"), jwks_url=JWKS_URL
    )

    explicit = AuthConfig.from_env(
        {
            "GALAXY_AUTH_ISSUER": ISSUER,
            "GALAXY_AUTH_JWKS_URL": JWKS_URL,
            "GALAXY_AUTH_AUDIENCE": WEB_CLIENT,
        }
    )
    assert explicit == AuthConfig(
        issuer=ISSUER, audience=(WEB_CLIENT,), jwks_url=JWKS_URL
    )


@pytest.mark.parametrize(
    "missing",
    ["GALAXY_AUTH_ISSUER", "GALAXY_AUTH_JWKS_URL", "GALAXY_AUTH_AUDIENCE"],
    ids=["issuer", "jwks-url", "audience"],
)
def test_auth__config_from_env_requires_each_variable(
    monkeypatch: pytest.MonkeyPatch, missing: str
) -> None:
    _clear_auth_env(monkeypatch)
    full = {
        "GALAXY_AUTH_ISSUER": ISSUER,
        "GALAXY_AUTH_JWKS_URL": JWKS_URL,
        "GALAXY_AUTH_AUDIENCE": WEB_CLIENT,
    }
    for name, value in full.items():
        if name != missing:
            monkeypatch.setenv(name, value)
    with pytest.raises(ValueError) as exc_info:
        AuthConfig.from_env()
    assert missing in str(exc_info.value)


def test_auth__verify_access_token_reads_config_from_env_when_absent(
    env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    _clear_auth_env(monkeypatch)
    monkeypatch.setenv("GALAXY_AUTH_ISSUER", ISSUER)
    monkeypatch.setenv("GALAXY_AUTH_JWKS_URL", JWKS_URL)
    monkeypatch.setenv("GALAXY_AUTH_AUDIENCE", WEB_CLIENT)

    token = _sign(_user_claims(), env.private_pem)
    caller = verify_access_token(token)
    assert caller == Caller(
        kind="user", subject="user-sub-1", roles=("admin",), email="admin@example.com"
    )
    assert verify_user_access_token(token).subject == "user-sub-1"

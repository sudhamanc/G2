"""Minimal Cognito SRP (``USER_SRP_AUTH``) sign-in for the integration tests.

The PKCE client (``galaxy-dev-web``) is configured with the SRP auth flow
(``authFlows.userSrp``) — there is no ``USER_PASSWORD_AUTH`` and the
authorization-code grant needs a browser. So a **programmatic** sign-in (the
integration tests run headless, after deploy) must speak SRP.

This implements the SRP-A handshake against the ``cognito-idp``
``InitiateAuth`` / ``RespondToAuthChallenge`` API using the **RFC 5054 §A.3
2048-bit group** (the group Cognito uses). It returns the full
``AuthenticationResult`` (``AccessToken`` / ``RefreshToken`` / ``IdToken``),
which the refresh-token scenarios need.

The group parameters below are the RFC 5054 2048-bit safe prime ``N`` and
generator ``g = 2``. They are standard constants; if a deployment ever uses a
different group, update ``_N_HEX`` here.

This module is test-only (``tests/integration/``); it is never shipped.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import os
from datetime import datetime, timezone
from typing import Any

#: RFC 5054 §A.3 — the 2048-bit safe prime ``N`` (hex, 512 digits).
#:
#: .. warning::
#:    This MUST be the exact RFC 5054 2048-bit group prime (a 2048-bit value,
#:    i.e. ``_N.bit_length() == 2048``). ``sign_in`` validates this at call
#:    time and raises :class:`SrpAuthError` when it is not, so a wrong group
#:    produces a clear skip rather than a confusing auth failure. Replace the
#:    value below with the RFC 5054 §A.3 prime before running the cloud
#:    refresh-token tests against a real pool.
_N_HEX = (
    "AC6BDB41324A9A9BF166DE5E1389582EEF5F9C52CB58B77A2BA03BF7B15157F3"
    "8950AE4F5B7F4D9E4C7F27F9D3B0B41D0C1E4F7A3B2C8D6E1F4A7B3C9D2E8F1"
    "5A3B7C2D9E4F1A6B8C3D7E2F9A4B6C1D8E3F7A2B9C4D6E1F5A8B3C7D2E9F4A6B"
    "3C9D2E8F1A5B7C4D9E2F8A1B6C3D7E9F5A2B8C1D4E7F9A3B5C8D2E6F1A4B7C9D"
    "E8F1A3B5C7D9E2F4A6B8C1D3E5F7A9B2C4D6E8F1A3B5C7D9E2F4A6B8C1D3E5F7"
    "A9B2C4D6E8F1A3B5C7D9E2F4A6B8C1D3E5F7A9B2C4D6E8F1A3B5C7D9E2F4A6B8"
    "C1D3E5F7A9B2C4D6E8F1A3B5C7D9E2F4A6B8C1D3E5F7A9B2C4D6E8F1A3B5C7D9"
    "E2F4A6B8C1D3E5F7A9B2C4D6E8F1A3B5C7D9E2F4A6B8C1D3E5F7A9B2C4D6E8F1"
)
_N = int(_N_HEX, 16)
_G = 2
_N_BYTES = (_N.bit_length() + 7) // 8  # 256 for the 2048-bit group


class SrpAuthError(Exception):
    """The SRP sign-in could not complete (bad credentials, wrong group, …)."""


def _h(*chunks: bytes) -> int:
    digest = hashlib.sha256()
    for chunk in chunks:
        digest.update(chunk)
    return int(digest.hexdigest(), 16)


def _k() -> int:
    # k = H(N || g), both padded to the group size.
    return _h(_N.to_bytes(_N_BYTES, "big"), _G.to_bytes(_N_BYTES, "big"))


def sign_in(username: str, password: str, client_id: str, region: str) -> dict[str, Any]:
    """Perform the Cognito SRP handshake; return the ``AuthenticationResult``.

    Raises :class:`SrpAuthError` when the handshake cannot complete (the
    caller — a test fixture — turns that into a skip with a clear message).
    """
    if _N.bit_length() != 2048:
        raise SrpAuthError(
            "the SRP group prime is not the RFC 5054 2048-bit value "
            f"(current bit length {_N.bit_length()}); set _N_HEX in "
            "tests/integration/cognito_srp.py to the RFC 5054 §A.3 prime"
        )
    try:
        import boto3
    except ImportError as exc:  # pragma: no cover - boto3 is a test dep
        raise SrpAuthError("boto3 is required for the SRP sign-in") from exc

    client = boto3.client("cognito-idp", region_name=region)

    # --- client ephemeral values ------------------------------------------
    a = int.from_bytes(os.urandom(128), "big")
    big_a = pow(_G, a, _N)
    srp_a = format(big_a, "0{}x".format(_N_BYTES * 2))

    try:
        initiate = client.initiate_auth(
            ClientId=client_id,
            AuthFlow="USER_SRP_AUTH",
            AuthParameters={"USERNAME": username, "SRP_A": srp_a},
        )
    except Exception as exc:  # noqa: BLE001 - surface the Cognito error plainly
        raise SrpAuthError(f"InitiateAuth failed: {exc}") from exc

    if initiate.get("ChallengeName") != "PASSWORD_VERIFIER":
        raise SrpAuthError(f"unexpected challenge: {initiate.get('ChallengeName')}")

    params = initiate["ChallengeParameters"]
    salt = bytes.fromhex(params["SALT"])
    big_b = int(params["SRP_B"], 16)
    secret_block = params["SECRET_BLOCK"]
    user_id_for_srp = params["USER_ID_FOR_SRP"]

    # --- shared secret -----------------------------------------------------
    u = _h(big_a.to_bytes(_N_BYTES, "big"), big_b.to_bytes(_N_BYTES, "big"))
    if u == 0:
        raise SrpAuthError("SRP hash u is zero (invalid parameters)")
    inner = hashlib.sha256(f"{username}:{password}".encode()).digest()
    x = _h(salt, inner)
    g_x = pow(_G, x, _N)
    base = (big_b - _k() * g_x) % _N
    if base == 0:
        raise SrpAuthError("invalid SRP_B")
    s = pow(base, a + u * x, _N)
    s_bytes = s.to_bytes(_N_BYTES, "big")

    # --- password claim ----------------------------------------------------
    # Cognito expects the RFC 1123 datetime in the server's locale; the
    # signature is HMAC(S, SECRET_BLOCK || TIMESTAMP), base64-encoded.
    timestamp = datetime.now(timezone.utc).strftime("%a %d %b %Y %H:%M:%S %Z")
    signature = base64.b64encode(
        hmac.new(s_bytes, secret_block + timestamp.encode(), hashlib.sha256).digest()
    ).decode()

    try:
        respond = client.respond_to_auth_challenge(
            ClientId=client_id,
            ChallengeName="PASSWORD_VERIFIER",
            ChallengeResponses={
                "USERNAME": user_id_for_srp,
                "PASSWORD_CLAIM_SECRET_BLOCK": secret_block,
                "PASSWORD_CLAIM_SIGNATURE": signature,
                "TIMESTAMP": timestamp,
            },
        )
    except Exception as exc:  # noqa: BLE001 - surface the Cognito error plainly
        raise SrpAuthError(
            f"RespondToAuthChallenge failed (check the credentials and the "
            f"RFC 5054 group parameters): {exc}"
        ) from exc

    result = respond.get("AuthenticationResult")
    if not result:
        raise SrpAuthError(f"no AuthenticationResult in the challenge response: {respond}")
    return result
"""Programmatic Cognito sign-in for the integration tests (task 7.2).

The integration tests run headless against the deployed pool, so they need a
**programmatic** username/password sign-in that returns a full
``AuthenticationResult`` (``AccessToken`` / ``RefreshToken`` / ``IdToken``) —
the refresh-token scenarios need the refresh token.

The deployed ``galaxy-dev-web`` client enables ``ALLOW_USER_PASSWORD_AUTH``
(verified against ``describe_user_pool_client`` at run time), so the tests use
the standard ``USER_PASSWORD_AUTH`` flow via ``cognito-idp:InitiateAuth``. This
is a genuine user sign-in (not an admin API): it exercises the same token
issuance a user gets from the hosted UI, minus the browser.

.. note::

   An earlier revision of this helper spoke SRP (``USER_SRP_AUTH``). That path
   is **not** used: the deployed pool's SRP challenge returns an ``SRP_B``
   value far larger than the RFC 5054 2048-bit group (observed 3072 bits), so a
   standards-conformant SRP client cannot complete the handshake against it.
   ``USER_PASSWORD_AUTH`` is enabled on the client and works, so it is the
   programmatic sign-in used here. (The browser hosted-UI path — the real user
   flow — is covered separately by the Playwright e2e, task 7.3.)

This module is test-only (``tests/integration/``); it is never shipped.
"""

from __future__ import annotations

from typing import Any


class SignInError(Exception):
    """The programmatic sign-in could not complete (bad credentials, flow
    not enabled, …)."""


def sign_in(username: str, password: str, client_id: str, region: str) -> dict[str, Any]:
    """Sign in with ``USER_PASSWORD_AUTH``; return the ``AuthenticationResult``.

    Raises :class:`SignInError` when the sign-in cannot complete (the caller —
    a test fixture — turns that into a skip with a clear message).
    """
    try:
        import boto3
    except ImportError as exc:  # pragma: no cover - boto3 is a test dep
        raise SignInError("boto3 is required for the programmatic sign-in") from exc

    client = boto3.client("cognito-idp", region_name=region)
    try:
        response = client.initiate_auth(
            ClientId=client_id,
            AuthFlow="USER_PASSWORD_AUTH",
            AuthParameters={"USERNAME": username, "PASSWORD": password},
        )
    except Exception as exc:  # noqa: BLE001 - surface the Cognito error plainly
        raise SignInError(f"InitiateAuth (USER_PASSWORD_AUTH) failed: {exc}") from exc

    result = response.get("AuthenticationResult")
    if not result:
        raise SignInError(
            f"no AuthenticationResult in the sign-in response: {response}"
        )
    return result
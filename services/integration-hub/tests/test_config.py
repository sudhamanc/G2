"""Config unit tests (CR-01 regression pin).

The contract/security harnesses fake ``galaxy_common.auth.authenticate``
(shape gate only), so the audience wiring is never exercised against the
real ``AuthConfig`` there — these tests pin ``auth_config()`` against the
**real env names the deployed stack sets** (integration-hub-stack.ts:
``GALAXY_AUTH_AUDIENCE`` = PKCE web client + caller M2M client ids;
``GALAXY_HUB_AUDIENCE_CLIENT_IDS`` = the caller ids). The blocker class
(CR-01): a user-pool access token's ``aud`` is the PKCE web client id —
if the audience omits it, every management route 401s after deploy.
"""

from __future__ import annotations

from typing import Any

import pytest

from integration_hub import config


@pytest.fixture
def clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (
        "GALAXY_AUTH_ISSUER",
        "GALAXY_AUTH_JWKS_URL",
        "GALAXY_AUTH_AUDIENCE",
        "GALAXY_HUB_AUDIENCE_CLIENT_IDS",
    ):
        monkeypatch.delenv(name, raising=False)


def test_audience_includes_the_pkce_web_client_from_galaxy_auth_audience(
    clean_env: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """CR-01 pin: the audience is read from ``GALAXY_AUTH_AUDIENCE`` — the
    env the delivered stack sets with the PKCE web client id + the caller
    M2M ids. A user token's ``aud`` (the PKCE client) must be accepted."""
    monkeypatch.setenv(
        "GALAXY_AUTH_ISSUER", "https://cognito-idp.us-east-2.amazonaws.com/pool1"
    )
    # The stack's exact shape: web client first, caller M2M ids after.
    monkeypatch.setenv("GALAXY_AUTH_AUDIENCE", "webclient123,callerclient456")
    monkeypatch.setenv("GALAXY_HUB_AUDIENCE_CLIENT_IDS", "callerclient456")

    auth = config.auth_config()

    assert "webclient123" in auth.audience, (
        "the PKCE web client id is missing from the audience — every user "
        "token would 401 on every management route (CR-01)"
    )
    assert "callerclient456" in auth.audience
    assert auth.issuer == "https://cognito-idp.us-east-2.amazonaws.com/pool1"
    assert auth.jwks_url == (
        "https://cognito-idp.us-east-2.amazonaws.com/pool1/.well-known/jwks.json"
    )


def test_audience_merges_the_hub_caller_ids_and_dedupes(
    clean_env: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``GALAXY_HUB_AUDIENCE_CLIENT_IDS`` is merged as additional entries
    (defence for a stack that sets only the caller list) and duplicates
    across the two envs collapse to one entry."""
    monkeypatch.setenv("GALAXY_AUTH_AUDIENCE", "webclient123,callerclient456")
    monkeypatch.setenv("GALAXY_HUB_AUDIENCE_CLIENT_IDS", "callerclient456,extra789")

    auth = config.auth_config()

    assert auth.audience == ("webclient123", "callerclient456", "extra789")


def test_audience_from_caller_ids_alone_when_auth_audience_absent(
    clean_env: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The pre-fix env (caller ids only) still yields a usable audience —
    the merge keeps backward compatibility."""
    monkeypatch.setenv("GALAXY_HUB_AUDIENCE_CLIENT_IDS", "callerclient456")

    auth = config.auth_config()

    assert auth.audience == ("callerclient456",)


def test_empty_env_yields_empty_audience_and_derived_jwks(
    clean_env: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No audience envs → empty audience (fail-closed: nothing accepted);
    the jwks_url is derived from the issuer when not set explicitly."""
    monkeypatch.setenv("GALAXY_AUTH_ISSUER", "https://issuer.test/")

    auth = config.auth_config()

    assert auth.audience == ()
    assert auth.jwks_url == "https://issuer.test/.well-known/jwks.json"


def test_explicit_jwks_url_wins(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GALAXY_AUTH_ISSUER", "https://issuer.test")
    monkeypatch.setenv("GALAXY_AUTH_JWKS_URL", "https://jwks.test/keys.json")

    auth = config.auth_config()

    assert auth.jwks_url == "https://jwks.test/keys.json"


def test_hub_config_from_env_reads_the_delivered_envs(
    clean_env: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The HubConfig snapshot keeps reading its own envs (the stack sets
    both audience envs; the config snapshot records the caller list)."""
    monkeypatch.setenv("GALAXY_HUB_AUDIENCE_CLIENT_IDS", "callerclient456")
    monkeypatch.setenv("GALAXY_MAPPING_TIMEOUT_MS", "2500")

    cfg: Any = config.HubConfig.from_env()

    assert cfg.audience_client_ids == ("callerclient456",)
    assert cfg.mapping_timeout_ms == 2500

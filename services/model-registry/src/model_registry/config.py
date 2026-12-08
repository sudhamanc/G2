"""Environment configuration for the model-registry handlers (design §11).

``AuthConfig`` is built from the ``GALAXY_AUTH_*`` environment variables the
``Galaxy-dev-ModelRegistry`` stack sets (the delivered identity-access
pattern). The API base path is the deployed HTTP API's base path (contract ›
servers). The connectivity-test timeout and the model-secret prefix bound the
one value-touching path (D7/R2) and the secret-reference validation (T-1).
"""

from __future__ import annotations

import os

from galaxy_common.auth import AuthConfig

__all__ = [
    "BASE_PATH",
    "auth_config",
    "connectivity_timeout_s",
    "model_secret_prefix",
]

#: Base path of the deployed model-registry HTTP API (contract › servers).
BASE_PATH = "/tmf-api/modelRegistryManagement/v1"

#: The connectivity-test timeout bound (D7): the probe never exceeds it.
_CONNECTIVITY_TIMEOUT_MAX_S = 10.0
_CONNECTIVITY_TIMEOUT_DEFAULT_S = 5.0


def auth_config() -> AuthConfig:
    """The handler-side JWT authentication configuration (inert at build).

    ``issuer`` = ``GALAXY_AUTH_ISSUER``; ``audience`` = the comma-separated
    ``GALAXY_AUTH_AUDIENCE``; ``jwks_url`` = ``GALAXY_AUTH_JWKS_URL``, derived
    from the issuer when absent (the delivered identity-access pattern).
    """
    issuer = os.environ.get("GALAXY_AUTH_ISSUER", "")
    jwks_url = os.environ.get("GALAXY_AUTH_JWKS_URL")
    if not jwks_url and issuer:
        jwks_url = f"{issuer.rstrip('/')}/.well-known/jwks.json"
    audience_raw = os.environ.get("GALAXY_AUTH_AUDIENCE", "")
    audience = tuple(part.strip() for part in audience_raw.split(",") if part.strip())
    return AuthConfig(issuer=issuer, audience=audience, jwks_url=jwks_url or "")


def connectivity_timeout_s() -> float:
    """The connectivity-probe timeout (``GALAXY_CONNECTIVITY_TEST_TIMEOUT_S``).

    Bounded at the design's ceiling (≤ 10 s — D7): a misconfigured value is
    clamped, never honoured above the bound.
    """
    raw = os.environ.get("GALAXY_CONNECTIVITY_TEST_TIMEOUT_S", "")
    try:
        value = float(raw) if raw else _CONNECTIVITY_TIMEOUT_DEFAULT_S
    except ValueError:
        value = _CONNECTIVITY_TIMEOUT_DEFAULT_S
    if value <= 0:
        value = _CONNECTIVITY_TIMEOUT_DEFAULT_S
    return min(value, _CONNECTIVITY_TIMEOUT_MAX_S)


def model_secret_prefix() -> str:
    """The platform model-secret prefix (``GALAXY_MODEL_SECRET_PREFIX``).

    Scopes the ``secretReference`` validation and the connectivity test
    (design §11): a profile's reference must be a Secrets Manager ARN or name
    whose secret name starts with this prefix. The default is the name prefix
    ``galaxy-model-`` (the stack sets the full ARN prefix).
    """
    return os.environ.get("GALAXY_MODEL_SECRET_PREFIX", "galaxy-model-")

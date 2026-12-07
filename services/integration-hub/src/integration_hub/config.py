"""Environment configuration (design §8.4).

Reads the hub's env vars with the delivered naming pattern: the two hub
DynamoDB tables, the OpenAPI bucket, ``GALAXY_MAPPING_TIMEOUT_MS``
(default 2000), ``GALAXY_CORRELATION_TTL_DAYS`` (default 7), the
delivery-sweeper bounds (``GALAXY_DELIVERY_*``), the JWT auth env
(``GALAXY_AUTH_ISSUER`` / ``GALAXY_AUTH_AUDIENCE`` /
``GALAXY_AUTH_JWKS_URL``, the delivered pattern) and
``GALAXY_HUB_AUDIENCE_CLIENT_IDS``. No secrets here — secrets live only
in Secrets Manager (D12).
"""

from __future__ import annotations

import os
from dataclasses import dataclass

from galaxy_common.auth import AuthConfig

__all__ = ["API_BASE_PATH", "HubConfig", "auth_config"]

#: Base path of the deployed integration-hub HTTP API (contract › servers).
API_BASE_PATH = "/tmf-api/integrationHubManagement/v5"

#: The delivery-sweeper backoff bounds (design §4.4).
DELIVERY_BACKOFF_INITIAL_S = 60
DELIVERY_BACKOFF_MAX_S = 1800
DELIVERY_MAX_ATTEMPTS = 10


@dataclass(frozen=True)
class HubConfig:
    """The hub's runtime configuration (design §8.4)."""

    mapping_timeout_ms: int = 2000
    correlation_ttl_days: int = 7
    correlation_table: str = "galaxy-hub-callback-correlation"
    rate_limit_table: str = "galaxy-hub-rate-limit"
    openapi_bucket: str = "galaxy-dev-integration-hub-openapi"
    delivery_backoff_initial_s: int = DELIVERY_BACKOFF_INITIAL_S
    delivery_backoff_max_s: int = DELIVERY_BACKOFF_MAX_S
    delivery_max_attempts: int = DELIVERY_MAX_ATTEMPTS
    audience_client_ids: tuple[str, ...] = ()
    aws_region: str = "us-east-2"
    aws_account_id: str = ""

    @staticmethod
    def from_env() -> HubConfig:
        """Build the config from the environment (defaults per design §8.4)."""

        def _int(name: str, default: int) -> int:
            raw = os.environ.get(name)
            try:
                return int(raw) if raw is not None else default
            except ValueError:
                return default

        audience_raw = os.environ.get("GALAXY_HUB_AUDIENCE_CLIENT_IDS", "")
        audience = tuple(
            part.strip() for part in audience_raw.split(",") if part.strip()
        )
        return HubConfig(
            mapping_timeout_ms=_int("GALAXY_MAPPING_TIMEOUT_MS", 2000),
            correlation_ttl_days=_int("GALAXY_CORRELATION_TTL_DAYS", 7),
            correlation_table=os.environ.get(
                "GALAXY_HUB_CORRELATION_TABLE", "galaxy-hub-callback-correlation"
            ),
            rate_limit_table=os.environ.get(
                "GALAXY_HUB_RATE_LIMIT_TABLE", "galaxy-hub-rate-limit"
            ),
            openapi_bucket=os.environ.get(
                "GALAXY_OPENAPI_BUCKET", "galaxy-dev-integration-hub-openapi"
            ),
            delivery_backoff_initial_s=_int("GALAXY_DELIVERY_BACKOFF_INITIAL_S", 60),
            delivery_backoff_max_s=_int("GALAXY_DELIVERY_BACKOFF_MAX_S", 1800),
            delivery_max_attempts=_int("GALAXY_DELIVERY_MAX_ATTEMPTS", 10),
            audience_client_ids=audience,
            aws_region=os.environ.get("GALAXY_AWS_REGION", "us-east-2"),
            aws_account_id=os.environ.get("GALAXY_AWS_ACCOUNT_ID", ""),
        )


def auth_config() -> AuthConfig:
    """The handler-side JWT authentication configuration (delivered pattern).

    ``issuer`` = ``GALAXY_AUTH_ISSUER``; ``audience`` = the comma-separated
    ``GALAXY_AUTH_AUDIENCE`` — the PKCE web client id (management users) plus
    the caller components' M2M client ids (the delivered convention every
    other component reads, e.g. product-ordering/event-hub/identity-access);
    ``GALAXY_HUB_AUDIENCE_CLIENT_IDS`` is merged in as additional entries
    (defence against a stack that sets only the caller list — the delivered
    stack sets both, with the caller ids already inside
    ``GALAXY_AUTH_AUDIENCE``). ``jwks_url`` derived from the issuer when
    absent.
    """
    issuer = os.environ.get("GALAXY_AUTH_ISSUER", "")
    jwks_url = os.environ.get("GALAXY_AUTH_JWKS_URL")
    if not jwks_url and issuer:
        jwks_url = f"{issuer.rstrip('/')}/.well-known/jwks.json"
    audience: list[str] = []
    for name in ("GALAXY_AUTH_AUDIENCE", "GALAXY_HUB_AUDIENCE_CLIENT_IDS"):
        for part in os.environ.get(name, "").split(","):
            candidate = part.strip()
            if candidate and candidate not in audience:
                audience.append(candidate)
    return AuthConfig(
        issuer=issuer, audience=tuple(audience), jwks_url=jwks_url or ""
    )

"""Runtime credential resolution from Secrets Manager (design › Credential resolution).

Bounded, fail-open, in memory only: any failure (missing secret, access
denied, timeout, malformed JSON, non-HTTPS URL, disallowed host — TM-LF-03)
returns ``None`` with one value-free WARNING and never raises. Credentials
are passed explicitly to the Langfuse constructor (setup.py); they are never
written to env, disk or logs.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

from botocore.exceptions import ClientError
from pydantic import BaseModel, ValidationError

from galaxy_agent_tracing.config import TracingConfig

_logger = logging.getLogger("galaxy_agent_tracing.credentials")


class _SecretPayload(BaseModel):
    """The ``galaxy/langfuse`` secret JSON shape (design › Secrets Manager secret)."""

    publicKey: str
    secretKey: str
    baseUrl: str


@dataclass(frozen=True, slots=True)
class LangfuseCredentials:
    """Validated Langfuse key pair + endpoint."""

    public_key: str
    """Must start with "pk-lf-"."""

    secret_key: str
    """Must start with "sk-lf-"."""

    base_url: str
    """Must be https:// AND its hostname must be in config.allowed_hosts (TM-LF-03):
    a compromised secret cannot redirect trace data to a plain-HTTP URL or to an
    arbitrary HTTPS endpoint."""


def _validate(credentials: LangfuseCredentials, config: TracingConfig) -> str | None:
    """Return a value-free failure reason, or None when valid."""
    if not credentials.public_key.startswith("pk-lf-"):
        return "publicKey does not carry the pk-lf- prefix"
    if not credentials.secret_key.startswith("sk-lf-"):
        return "secretKey does not carry the sk-lf- prefix"
    parts = urlsplit(credentials.base_url)
    if parts.scheme != "https":
        return "baseUrl is not https"
    hostname = (parts.hostname or "").lower()
    if hostname not in config.allowed_hosts:
        return "baseUrl hostname is not in allowed_hosts"
    return None


def resolve_credentials(
    config: TracingConfig,
    *,
    client: Any | None = None,
) -> LangfuseCredentials | None:
    """GetSecretValue(config.secret_id), bounded; never raises.

    ``client`` is a test seam (a boto3 SecretsManager client or any object
    with ``get_secret_value``). When None, a boto3 client is created with
    ``Config(connect_timeout=2, read_timeout=3, retries={"max_attempts": 1},
    region_name=config.region)`` — the total bound matches the 5 s default
    ``credential_timeout_seconds`` (design › Credential resolution).
    """
    try:
        if client is None:
            import boto3
            from botocore.config import Config

            client = boto3.client(
                "secretsmanager",
                config=Config(
                    connect_timeout=2,
                    read_timeout=3,
                    retries={"max_attempts": 1},
                    region_name=config.region,
                ),
            )
        response = client.get_secret_value(SecretId=config.secret_id)
        secret_string = response.get("SecretString")
        if not secret_string:
            _logger.warning(
                "Langfuse credential resolution failed for secret %r: empty secret string",
                config.secret_id,
            )
            return None
        try:
            payload = _SecretPayload.model_validate_json(secret_string)
        except ValidationError:
            _logger.warning(
                "Langfuse credential resolution failed for secret %r: malformed secret JSON",
                config.secret_id,
            )
            return None
        credentials = LangfuseCredentials(
            public_key=payload.publicKey,
            secret_key=payload.secretKey,
            base_url=payload.baseUrl,
        )
        reason = _validate(credentials, config)
        if reason is not None:
            _logger.warning(
                "Langfuse credential resolution failed for secret %r: %s",
                config.secret_id,
                reason,
            )
            return None
        return credentials
    except Exception as exc:  # noqa: BLE001  # fail-open: never raises (design › Error model)
        detail = type(exc).__name__
        if isinstance(exc, ClientError):
            # The error CODE is not a secret and makes the warning actionable.
            code = exc.response.get("Error", {}).get("Code")
            if code:
                detail = f"{detail}({code})"
        _logger.warning(
            "Langfuse credential resolution failed for secret %r: %s",
            config.secret_id,
            detail,
        )
        return None

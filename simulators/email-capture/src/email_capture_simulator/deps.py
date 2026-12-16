"""Injectable dependency seams for the email-capture simulator (the
inventory simulator's pattern)."""

from __future__ import annotations

from typing import Any

__all__ = ["get_secrets", "reset", "set_secrets"]

_secrets_client: Any | None = None


def get_secrets() -> Any:
    """The Secrets Manager client (lazy boto3 in production; tests inject a
    fake — the API-key value is read at run time, never hard-coded)."""
    global _secrets_client
    if _secrets_client is None:
        import boto3

        _secrets_client = boto3.client("secretsmanager", region_name="us-east-2")
    return _secrets_client


def set_secrets(client: Any | None) -> None:
    global _secrets_client
    _secrets_client = client


def reset() -> None:
    """Restore the production seams (test teardown)."""
    global _secrets_client
    _secrets_client = None

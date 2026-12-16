"""Dependency seams for the router (constructor-injected, testable).

One factory per external dependency the handlers touch: the DSQL
connection provider, the DynamoDB resources (correlation + rate-limit
tables), Secrets Manager, S3, SQS/EventBridge (queue transport), the
Lambda client (durable completion, change 6), the SSRF resolver, the
caller-delivery poster and the clock. Tests swap these (design §10);
handlers stay thin. In production the seams are ``None`` and the real
clients are built lazily on first use.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from typing import Any

from galaxy_common.db import ConnectionProvider
from galaxy_common.policy import PolicyClient

from integration_hub.config import HubConfig
from integration_hub.ssrf import Resolver

__all__ = [
    "get_config",
    "get_correlation_table",
    "get_events_client",
    "get_lambda_client",
    "get_poster",
    "get_provider",
    "get_publisher",
    "get_rate_limit_table",
    "get_resolver",
    "get_s3_client",
    "get_secrets_client",
    "get_sqs_client",
    "get_vp_client",
    "now",
    "reset",
    "set_config",
    "set_correlation_table",
    "set_events_client",
    "set_lambda_client",
    "set_poster",
    "set_provider",
    "set_publisher",
    "set_rate_limit_table",
    "set_resolver",
    "set_s3_client",
    "set_secrets_client",
    "set_sqs_client",
    "set_vp_client",
]

_provider: ConnectionProvider | None = None
_vp_client: PolicyClient | None = None
_secrets_client: Any | None = None
_s3_client: Any | None = None
_sqs_client: Any | None = None
_events_client: Any | None = None
_lambda_client: Any | None = None
_correlation_table: Any | None = None
_rate_limit_table: Any | None = None
_resolver: Resolver | None = None
_poster: Callable[[str, bytes, dict[str, str]], tuple[int, bytes]] | None = None
_config: HubConfig | None = None
_publisher: Any | None = None


def now() -> float:
    """The clock seam (epoch seconds; tests inject a fake)."""
    return time.time()


def get_config() -> HubConfig:
    """The hub config (cached per warm environment; tests inject)."""
    global _config
    if _config is None:
        _config = HubConfig.from_env()
    return _config


def set_config(config: HubConfig | None) -> None:
    global _config
    _config = config


def get_provider() -> ConnectionProvider | None:
    """The DSQL connection provider (None → the ``GALAXY_DSQL_*`` default)."""
    return _provider


def set_provider(provider: ConnectionProvider | None) -> None:
    global _provider
    _provider = provider


def get_vp_client() -> PolicyClient | None:
    """The policy decision client (None → the lazy boto3 VP client)."""
    return _vp_client


def set_vp_client(client: PolicyClient | None) -> None:
    global _vp_client
    _vp_client = client


def get_secrets_client() -> Any:
    """The Secrets Manager client (lazy boto3 in production)."""
    global _secrets_client
    if _secrets_client is None:
        import boto3

        _secrets_client = boto3.client("secretsmanager", region_name="us-east-2")
    return _secrets_client


def set_secrets_client(client: Any | None) -> None:
    global _secrets_client
    _secrets_client = client


def get_s3_client() -> Any:
    """The S3 client (lazy boto3 in production)."""
    global _s3_client
    if _s3_client is None:
        import boto3

        _s3_client = boto3.client("s3", region_name="us-east-2")
    return _s3_client


def set_s3_client(client: Any | None) -> None:
    global _s3_client
    _s3_client = client


def get_sqs_client() -> Any:
    """The SQS client (queue transport; lazy boto3 in production)."""
    global _sqs_client
    if _sqs_client is None:
        import boto3

        _sqs_client = boto3.client("sqs", region_name="us-east-2")
    return _sqs_client


def set_sqs_client(client: Any | None) -> None:
    global _sqs_client
    _sqs_client = client


def get_events_client() -> Any:
    """The EventBridge client (queue transport; lazy boto3 in production)."""
    global _events_client
    if _events_client is None:
        import boto3

        _events_client = boto3.client("events", region_name="us-east-2")
    return _events_client


def set_events_client(client: Any | None) -> None:
    global _events_client
    _events_client = client


def get_lambda_client() -> Any:
    """The Lambda client (durable completion primitive, §4.5; lazy boto3)."""
    global _lambda_client
    if _lambda_client is None:
        import boto3

        _lambda_client = boto3.client("lambda", region_name="us-east-2")
    return _lambda_client


def set_lambda_client(client: Any | None) -> None:
    global _lambda_client
    _lambda_client = client


def get_correlation_table() -> Any:
    """The correlation-store table resource (lazy boto3 in production)."""
    global _correlation_table
    if _correlation_table is None:
        import boto3

        resource = boto3.resource("dynamodb", region_name="us-east-2")
        _correlation_table = resource.Table(get_config().correlation_table)
    return _correlation_table


def set_correlation_table(table: Any | None) -> None:
    global _correlation_table
    _correlation_table = table


def get_rate_limit_table() -> Any:
    """The rate-limit table resource (lazy boto3 in production)."""
    global _rate_limit_table
    if _rate_limit_table is None:
        import boto3

        resource = boto3.resource("dynamodb", region_name="us-east-2")
        _rate_limit_table = resource.Table(get_config().rate_limit_table)
    return _rate_limit_table


def set_rate_limit_table(table: Any | None) -> None:
    global _rate_limit_table
    _rate_limit_table = table


def get_resolver() -> Resolver | None:
    """The SSRF resolver seam (None → ``socket.getaddrinfo``)."""
    return _resolver


def set_resolver(resolver: Resolver | None) -> None:
    global _resolver
    _resolver = resolver


def get_poster() -> Callable[[str, bytes, dict[str, str]], tuple[int, bytes]]:
    """The caller-delivery poster (signed POST to ``hub_caller.callback_url``).

    ``(url, body, headers) -> (status, response_body)``. Lazy in production
    (a fresh, un-pooled HTTPS POST — the caller URL is hub-registered data,
    deploy-time configuration, not runtime data).
    """
    global _poster
    if _poster is None:
        _poster = _default_poster
    return _poster


def set_poster(
    poster: Callable[[str, bytes, dict[str, str]], tuple[int, bytes]] | None,
) -> None:
    global _poster
    _poster = poster


def get_publisher() -> Any:
    """The hub event publisher (add-appointment-flowback D3 — the hub's first
    publish path; lazy :class:`~galaxy_common.events.HubPublisher` with the
    dedicated M2M token in production; tests inject a fake)."""
    global _publisher
    if _publisher is None:
        import os

        from galaxy_common.events import HubPublisher

        from integration_hub import m2m

        _publisher = HubPublisher(
            token_provider=m2m.m2m_token_provider(),
            url=os.environ.get("GALAXY_HUB_PUBLISH_URL", ""),
        )
    return _publisher


def set_publisher(publisher: Any | None) -> None:
    global _publisher
    _publisher = publisher


def _default_poster(
    url: str, body: bytes, headers: dict[str, str]
) -> tuple[int, bytes]:
    """The signed completion POST (SR-03 hardened).

    Two rules the old ``urllib.request.urlopen`` poster broke:

    - **https only** — an ``http`` ``callback_url`` would send the
      HMAC-signed body in cleartext; a non-https URL is rejected here
      (``(0, b"")`` → the sweeper's bounded retry + ``HubDeliveryExhausted``
      path) before any connection is made;
    - **redirects are never followed** — a 301/302/303 re-requests via GET
      (307/308 preserves the body), so following one could re-send the
      signed completion body to the redirect target. The poster uses
      ``http.client`` (like the SSRF transport): a 3xx is returned as-is.
    """
    import http.client
    from urllib.parse import urlsplit

    try:
        parts = urlsplit(url)
        host = parts.hostname
        port = parts.port
    except ValueError:
        return 0, b""
    if parts.scheme != "https" or not host:
        return 0, b""
    path = parts.path or "/"
    if parts.query:
        path = f"{path}?{parts.query}"
    conn: http.client.HTTPSConnection | None = None
    try:
        conn = http.client.HTTPSConnection(host, port, timeout=10)
        conn.request("POST", path, body=body, headers=headers)
        response = conn.getresponse()
        return response.status, response.read()
    except (OSError, http.client.HTTPException):
        return 0, b""
    finally:
        if conn is not None:
            conn.close()


def reset() -> None:
    """Drop every seam (test isolation)."""
    global _provider, _vp_client, _secrets_client, _s3_client, _sqs_client
    global _events_client, _lambda_client, _correlation_table, _rate_limit_table
    global _resolver, _poster, _config, _publisher
    _provider = None
    _vp_client = None
    _secrets_client = None
    _s3_client = None
    _sqs_client = None
    _events_client = None
    _lambda_client = None
    _correlation_table = None
    _rate_limit_table = None
    _resolver = None
    _poster = None
    _config = None
    _publisher = None

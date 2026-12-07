"""Configuration for the event-hub handlers (design › Configuration).

``AuthConfig`` is built from the ``GALAXY_AUTH_*`` environment variables the
``Galaxy-dev-EventHub`` stack sets (the delivered identity-access pattern);
the bus name and the queue/rule prefix come from ``GALAXY_EVENT_BUS_NAME``
and ``GALAXY_QUEUE_PREFIX``.
"""

from __future__ import annotations

import os

from galaxy_common.auth import AuthConfig

#: Base path of the deployed event-hub HTTP API (contract › servers; the
#: TMF688 v4 base path).
API_BASE_PATH = "/tmf-api/event/v4"

#: The EventBridge custom bus that is the TMF688 hub (design › Contracts).
DEFAULT_EVENT_BUS_NAME = "galaxy-events"

#: Queue/DLQ/rule naming prefix (design › Provisioning and retirement).
DEFAULT_QUEUE_PREFIX = "galaxy-eventhub"

#: The shared hub-owned probe queue the activation canary is observed on
#: (design › Security and IAM — the underscore is invalid in the consumer
#: grammar, so no consumer registration can ever produce this name).
DEFAULT_PROBE_QUEUE_NAME = "galaxy-eventhub-_probe"

#: The total activation-verification budget in seconds (design › Answers —
#: bounded-window sizing; inside the API Gateway 30 s integration limit).
DEFAULT_ACTIVATION_BUDGET_S = 20

#: The deployment environment tag value (design › Security and IAM tags).
DEFAULT_ENV = "dev"


def auth_config() -> AuthConfig:
    """The handler-side JWT authentication configuration (inert at build)."""
    issuer = os.environ.get("GALAXY_AUTH_ISSUER", "")
    jwks_url = os.environ.get("GALAXY_AUTH_JWKS_URL")
    if not jwks_url and issuer:
        jwks_url = f"{issuer.rstrip('/')}/.well-known/jwks.json"
    audience_raw = os.environ.get("GALAXY_AUTH_AUDIENCE", "")
    audience = tuple(part.strip() for part in audience_raw.split(",") if part.strip())
    return AuthConfig(issuer=issuer, audience=audience, jwks_url=jwks_url or "")


def event_bus_name() -> str:
    """The EventBridge custom bus name (``GALAXY_EVENT_BUS_NAME``)."""
    return os.environ.get("GALAXY_EVENT_BUS_NAME", DEFAULT_EVENT_BUS_NAME)


def queue_prefix() -> str:
    """The queue/DLQ/rule naming prefix (``GALAXY_QUEUE_PREFIX``)."""
    return os.environ.get("GALAXY_QUEUE_PREFIX", DEFAULT_QUEUE_PREFIX)


def probe_queue_name() -> str:
    """The shared probe queue name (``GALAXY_EVENTHUB_PROBE_QUEUE``)."""
    return os.environ.get("GALAXY_EVENTHUB_PROBE_QUEUE", DEFAULT_PROBE_QUEUE_NAME)


def activation_budget_s() -> int:
    """The total activation-verification budget in seconds
    (``GALAXY_EVENTHUB_ACTIVATION_BUDGET_S``; the delivered int-guard style —
    an invalid value falls back to the default)."""
    raw = os.environ.get("GALAXY_EVENTHUB_ACTIVATION_BUDGET_S", "")
    try:
        return int(raw)
    except ValueError:
        return DEFAULT_ACTIVATION_BUDGET_S


def aws_region() -> str:
    """The deployment region (queue ARNs are region-scoped)."""
    return (
        os.environ.get("GALAXY_AWS_REGION")
        or os.environ.get("AWS_REGION")
        or "us-east-2"
    )


def deployment_env() -> str:
    """The ``env`` tag value for hub-created resources."""
    return os.environ.get("GALAXY_DEPLOYMENT_ENV", DEFAULT_ENV)

"""Environment configuration for the notifications handlers (design ›
Configuration — the per-function env split, the m-1254 lesson applied up
front: every function names its own upstream URLs).

``AuthConfig`` is built from the ``GALAXY_AUTH_*`` environment variables the
``Galaxy-dev-Notifications`` stack sets (the delivered project-management
pattern). The API base path is the deployed HTTP API's base path (contract ›
servers): ``/tmf-api/notificationManagement/v1``.

The consumer function's env drops the JWT/Cedar/idempotency vars
(``GALAXY_AUTH_ISSUER``, ``GALAXY_AUTH_JWKS_URL``, ``GALAXY_AUTH_AUDIENCE``,
``GALAXY_VP_POLICY_STORE_ID``, ``IDEMPOTENCY_TABLE_NAME``) and retains the
machine-only vars (``GALAXY_M2M_*``, the hub publish URL, the upstream read
URLs, the transport/AppSync/dedup/run-lock config). The command-consumer
retains the auth + policy vars (it verifies the envelope principal's token
per the project-management pattern).

The identity-directory vars (``GALAXY_DIRECTORY_DSQL_HOST`` / ``_REGION`` /
``_USER`` — the shared Foundation cluster, board m-2674; ADR-0034) ride with
the two Cedar-deciding functions only: ``notifications-api`` and
``notifications-command-consumer`` (the deps seam reads them directly, as
``get_provider`` reads ``GALAXY_DSQL_*`` — no ``config`` accessor). The
``sweep`` and ``event-consumer`` functions make no Cedar decisions and carry
neither the policy nor the directory vars.
"""

from __future__ import annotations

import os

from galaxy_common.auth import AuthConfig

__all__ = [
    "BASE_PATH",
    "appsync_events_api_key_secret",
    "appsync_events_endpoint",
    "auth_config",
    "aws_region",
    "consumed_events_table",
    "email_capture_api_key_secret",
    "email_capture_url",
    "email_from_address",
    "email_transport",
    "hub_api_url",
    "hub_publish_url",
    "identity_access_api_url",
    "notification_retention_days",
    "outbox_sweep_delay_seconds",
    "product_ordering_api_url",
    "project_management_api_url",
    "run_lock_table",
    "sweep_default_window_days",
    "sweep_function_name",
]

#: The base path of the deployed notifications HTTP API (contract › servers).
BASE_PATH = "/tmf-api/notificationManagement/v1"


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


def aws_region() -> str:
    """The deployment region (the project-management ``aws_region()`` pattern)."""
    return (
        os.environ.get("GALAXY_AWS_REGION")
        or os.environ.get("AWS_REGION")
        or "us-east-2"
    )


def hub_publish_url() -> str:
    """The hub boundary publish URL (consumer/sweep — ADR-0001)."""
    return os.environ.get("GALAXY_HUB_PUBLISH_URL", "")


def hub_api_url() -> str:
    """The hub HTTP API endpoint (the API function's listener reconcile)."""
    return os.environ.get("GALAXY_HUB_API_URL", "")


def product_ordering_api_url() -> str:
    """The fixed product-ordering read base URL (the projectPm chain — never
    caller-supplied; no SSRF surface). Includes the product-ordering API base
    path (``/tmf-api/productOrderingManagement/v5``)."""
    return os.environ.get("GALAXY_PRODUCT_ORDERING_API_URL", "")


def project_management_api_url() -> str:
    """The fixed project-management read base URL (the sweep task reads —
    never caller-supplied; no SSRF surface)."""
    return os.environ.get("GALAXY_PROJECT_MANAGEMENT_API_URL", "")


def identity_access_api_url() -> str:
    """The fixed identity-access read base URL (role holders, user emails,
    customerAssignment — never caller-supplied; no SSRF surface)."""
    return os.environ.get("GALAXY_IDENTITY_ACCESS_API_URL", "")


def email_transport() -> str:
    """The configured email transport (``ses`` | ``capture`` — fixed stack
    config, never rule- or user-editable, ADR-0028)."""
    return os.environ.get("GALAXY_EMAIL_TRANSPORT", "")


def email_capture_url() -> str:
    """The capture simulator's base URL (required when transport=capture;
    validated absolute-https at startup)."""
    return os.environ.get("GALAXY_EMAIL_CAPTURE_URL", "")


def email_capture_api_key_secret() -> str:
    """The Secrets Manager reference for the capture API key (TM-1 — the
    ``X-Api-Key`` the transport presents; the value is never an env value)."""
    return os.environ.get("GALAXY_EMAIL_CAPTURE_API_KEY_SECRET", "")


def email_from_address() -> str:
    """The verified SES sender / capture sender identity."""
    return os.environ.get("GALAXY_EMAIL_FROM_ADDRESS", "")


def appsync_events_endpoint() -> str:
    """The AppSync Events endpoint (optional — D7: either of the pair absent
    makes the live publish a no-op)."""
    return os.environ.get("GALAXY_APPSYNC_EVENTS_ENDPOINT", "")


def appsync_events_api_key_secret() -> str:
    """The Secrets Manager reference for the AppSync events API key (optional;
    read-only; never logged)."""
    return os.environ.get("GALAXY_APPSYNC_EVENTS_API_KEY_SECRET", "")


def consumed_events_table() -> str:
    """The DynamoDB consumed-event dedup table (``galaxy-notifications-consumed-events``)."""
    return os.environ.get("GALAXY_CONSUMED_EVENTS_TABLE", "")


def run_lock_table() -> str:
    """The DynamoDB sweep run-lock table (``galaxy-notifications-run-lock``)."""
    return os.environ.get("GALAXY_RUN_LOCK_TABLE", "")


def sweep_function_name() -> str:
    """The sweep function's name (the API's on-demand trigger async-invokes
    it — the only ``lambda:InvokeFunction`` grant the API role holds)."""
    return os.environ.get("GALAXY_SWEEP_FUNCTION_NAME", "")


def sweep_default_window_days() -> int:
    """The fallback task-due window when a rule omits one (seed sets 3;
    default 3 — design › Configuration)."""
    raw = os.environ.get("GALAXY_SWEEP_DEFAULT_WINDOW_DAYS", "3")
    try:
        return int(raw)
    except ValueError:
        return 3


def outbox_sweep_delay_seconds() -> int:
    """The bounded delay before an unpublished outbox row becomes eligible
    for the outbox-recovery mode (``GALAXY_OUTBOX_SWEEP_DELAY_SECONDS``,
    default 60 — the same bounded-delay shape as the shared sweeper; design
    › Workflows 5)."""
    raw = os.environ.get("GALAXY_OUTBOX_SWEEP_DELAY_SECONDS", "60")
    try:
        return int(raw)
    except ValueError:
        return 60


def notification_retention_days() -> int:
    """The age-based retention window (180 days — design › Data model;
    checkpoints are EXEMPT, TM-3)."""
    raw = os.environ.get("GALAXY_NOTIFICATION_RETENTION_DAYS", "180")
    try:
        return int(raw)
    except ValueError:
        return 180

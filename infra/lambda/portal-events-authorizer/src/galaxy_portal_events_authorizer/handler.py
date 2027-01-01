"""AppSync Events Lambda authorizer for the Galaxy Project Portal
(add-pm-assignment-and-checklists task 11.5; design › UI › Live updates ›
Subscription-side authentication; threat-model TM-1/S13).

This is the load-bearing subscription-side control (TM-1):

1. **Valid Cognito user JWT on every connection** — the token arrives as the
   AppSync ``authorizationToken`` and is verified through
   :func:`galaxy_common.auth.authenticate` (RS256 pinned, issuer, expiry,
   ``token_use == "access"``, audience). Missing/expired/tampered tokens, ID
   tokens, M2M client tokens and the shared events API key (the key is
   publish-side only) are all refused — no anonymous subscribe.
2. **Per-user channels** ``/users/{userId}/*`` require token ``sub`` == path
   ``{userId}``. Any other subscriber — including an admin — is refused; this
   closes the cross-user leak class pinned by notification-service TM-6.
3. **Per-project channel** ``/projects/{projectId}`` requires the subscriber's
   effective-customer coverage of the project's customer, read at decision
   time through the one shared resolution
   (:func:`galaxy_common.directory.customer_scope`, the same resolution
   :func:`galaxy_common.policy.authorize` uses): the caller's direct
   ``identity_customer_assignment`` rows ∪ customers covered by the user
   groups the caller is a member of (``identity_user_group_member`` ⋈
   ``identity_user_group_customer``), plus, for a ``programManager``, the
   union of the supervised PMs' effective coverage
   (``identity_program_assignment``). ``admin`` passes; an unknown project, a
   project without a customer, or an uncovered customer is refused for
   everyone else.
4. **Default deny** — any other channel family (wildcards, extra path
   segments), ``EVENT_PUBLISH`` and any unknown operation are refused; publish
   stays API-key-only on the bridge side.

Fail closed: a verification or directory-read error refuses the request, the
response never carries a reason or principal data (no oracle), and no token,
claim or channel value is logged. ``ttlOverride`` is 0 and the API's
authorizer cache TTL is 0, so coverage is re-evaluated on every connect and
subscribe (an unassignment revokes live-channel access on the next decision).
"""

from __future__ import annotations

import logging
import os
import re
import uuid
from collections.abc import Mapping
from typing import Any

from galaxy_common.auth import AuthConfig, Caller, authenticate
from galaxy_common.db import (
    ConnectionProvider,
    Executor,
    _rows_of,
    directory_provider_from_env,
    transaction,
)
from galaxy_common.directory import customer_scope
from galaxy_common.tmf import TmfApiError

__all__ = [
    "auth_config",
    "get_provider",
    "lambda_handler",
    "set_provider",
]

_logger = logging.getLogger("galaxy.portal_events_authorizer")

#: The Cognito group name (ADR-0024 / design D11). ``admin`` passes the
#: project-coverage gate; a ``programManager``'s supervised union is resolved
#: by the shared ``galaxy_common.directory.customer_scope`` helper.
_ADMIN_ROLE = "admin"

#: The pinned channel families: ``/users/{userId}/*`` (per-user follow-ups /
#: notifications) and ``/projects/{projectId}`` (the per-project channel).
_USERS_CHANNEL_RE = re.compile(r"/users/([^/]+)/.+")
_PROJECT_CHANNEL_RE = re.compile(r"/projects/([^/]+)")

#: The project row's typed customer key — one parameterized decision-time read
#: (DSQL rule: values are always ``%s``-bound, never interpolated).
_SELECT_PROJECT_CUSTOMER = (
    "SELECT customer_external_id FROM project_customer_project WHERE id = %s"
)

#: Injectable connection provider override (tests only); ``None`` uses the
#: ``GALAXY_DIRECTORY_DSQL_*`` / ``GALAXY_DSQL_*`` environment default.
_provider: ConnectionProvider | None = None


def auth_config() -> AuthConfig:
    """The Cognito JWT verification config from ``GALAXY_AUTH_*`` (the
    delivered ``project_management.config.auth_config`` pattern)."""
    issuer = os.environ.get("GALAXY_AUTH_ISSUER", "")
    jwks_url = os.environ.get("GALAXY_AUTH_JWKS_URL")
    if not jwks_url and issuer:
        jwks_url = f"{issuer.rstrip('/')}/.well-known/jwks.json"
    audience_raw = os.environ.get("GALAXY_AUTH_AUDIENCE", "")
    audience = tuple(part.strip() for part in audience_raw.split(",") if part.strip())
    return AuthConfig(issuer=issuer, audience=audience, jwks_url=jwks_url or "")


def get_provider() -> ConnectionProvider | None:
    """The DSQL provider for the decision-time reads.

    ``None`` routes :func:`galaxy_common.db.transaction` to the default
    ``GALAXY_DSQL_*`` provider (the shared Foundation cluster); a dedicated
    cluster's directory env is honoured when set — the same precedence the
    policy helper uses.
    """
    if _provider is not None:
        return _provider
    return directory_provider_from_env()


def set_provider(provider: ConnectionProvider | None) -> None:
    """Set the connection provider override (tests only)."""
    global _provider
    _provider = provider


def _verify_user_token(token: Any) -> Caller | None:
    """Verify the AppSync ``authorizationToken`` as a Cognito **user** JWT.

    Returns ``None`` on any failure (missing/expired/tampered token, wrong
    audience, ID token, M2M client token, the shared API key). The token value
    is never logged.
    """
    if not isinstance(token, str):
        return None
    raw = token.strip()
    if raw.lower().startswith("bearer "):
        raw = raw[7:].strip()
    if not raw:
        return None
    # Reuse the delivered handler-side verification (RS256 pinned, issuer,
    # exp/iat, token_use == access, audience, TM-01 kind rule) by presenting
    # the token as a bearer Authorization header.
    event: dict[str, Any] = {"headers": {"authorization": f"Bearer {raw}"}}
    try:
        caller = authenticate(event, auth_config())
    except TmfApiError:
        return None
    if caller.kind != "user":
        # Browser subscriptions are user tokens only; M2M client tokens never
        # subscribe to per-user or per-project channels.
        return None
    return caller


def _project_id_from_channel(channel: str) -> str | None:
    """The canonical project UUID from ``/projects/{projectId}``, else None.

    Wildcards and malformed ids are refused before any database read (an
    admin cannot wildcard-subscribe across projects).
    """
    match = _PROJECT_CHANNEL_RE.fullmatch(channel)
    if match is None:
        return None
    raw = match.group(1)
    if "*" in raw:
        return None
    try:
        return str(uuid.UUID(raw))
    except (ValueError, AttributeError, TypeError):
        return None


def _project_customer(
    project_id: str, provider: ConnectionProvider | None
) -> str | None:
    """The project's ``customer_external_id`` at decision time, or None.

    One parameterized read (``id = %s``) through the shared transaction helper
    (OCC retry / connection hygiene); a missing row or an empty customer key
    is None — fail closed for every non-admin subscriber.
    """

    def work(conn: Executor) -> str | None:
        rows = _rows_of(conn.execute(_SELECT_PROJECT_CUSTOMER, (project_id,)))
        if not rows:
            return None
        value = rows[0][0]
        if value is None:
            return None
        customer = str(value).strip()
        return customer or None

    return transaction(work, provider=provider)


def _customer_covered(
    caller: Caller, customer: str, provider: ConnectionProvider | None
) -> bool:
    """Whether the caller's effective customer coverage includes ``customer``.

    Uses the one shared decision-time resolution
    (:func:`galaxy_common.directory.customer_scope`): the caller's direct
    ``identity_customer_assignment`` rows ∪ the customers covered by every user
    group the caller is a member of, plus for a ``programManager`` the union of
    the supervised PMs' effective coverage. No cache: a membership or
    covered-customer change takes effect on the next decision. A directory
    failure propagates and the caller fails closed.
    """
    assigned, _supervised = customer_scope(
        caller.subject, caller.roles, provider=provider
    )
    return customer in assigned


def _allow(reason: str) -> dict[str, Any]:
    _logger.info("authorization decision: outcome=allow reason=%s", reason)
    # Decision-time re-evaluation: never cache an allow.
    return {"isAuthorized": True, "ttlOverride": 0}


def _deny(reason: str) -> dict[str, Any]:
    _logger.info("authorization decision: outcome=deny reason=%s", reason)
    return {"isAuthorized": False, "ttlOverride": 0}


def _decide(event: Mapping[str, Any]) -> dict[str, Any]:
    request_context = event.get("requestContext")
    if not isinstance(request_context, Mapping):
        return _deny("invalid_event")
    caller = _verify_user_token(event.get("authorizationToken"))
    if caller is None:
        return _deny("unauthorized_principal")

    operation = request_context.get("operation")
    if operation == "EVENT_CONNECT":
        return _allow("valid_user_token")
    if operation != "EVENT_SUBSCRIBE":
        return _deny("unsupported_operation")

    channel = request_context.get("channel")
    if not isinstance(channel, str) or not channel:
        return _deny("missing_channel")

    # /users/{userId}/* — token sub must equal the path userId. Applied to
    # every role (including admin): a user never subscribes to another user's
    # channel.
    if _USERS_CHANNEL_RE.fullmatch(channel):
        match = _USERS_CHANNEL_RE.fullmatch(channel)
        if match is not None and match.group(1) == caller.subject:
            return _allow("own_user_channel")
        return _deny("user_channel_mismatch")

    project_id = _project_id_from_channel(channel)
    if project_id is None:
        return _deny("unsupported_channel")

    # admins pass the project coverage gate (read-any, design › Security and
    # IAM); the channel must still be a valid /projects/{uuid} path.
    if _ADMIN_ROLE in caller.roles:
        return _allow("admin_project_channel")

    provider = get_provider()
    customer = _project_customer(project_id, provider)
    if customer is None:
        return _deny("project_not_covered")
    if _customer_covered(caller, customer, provider):
        return _allow("project_customer_covered")
    return _deny("project_not_covered")


def lambda_handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    """AppSync Events Lambda authorizer entry point.

    Returns ``{"isAuthorized": bool, "ttlOverride": 0}``. Any unexpected
    failure fails closed with no detail in the response and no token/claim in
    the logs.
    """
    try:
        return _decide(event if isinstance(event, Mapping) else {})
    except Exception as exc:  # noqa: BLE001 - fail closed on any evaluation error
        _logger.warning(
            "authorization evaluation failed closed: %s", type(exc).__name__
        )
        return {"isAuthorized": False, "ttlOverride": 0}

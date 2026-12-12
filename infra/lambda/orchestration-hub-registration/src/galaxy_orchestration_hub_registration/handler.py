"""CloudFormation custom-resource handler for the orchestration deploy-time
hub listener registrations (add-orchestration task 7.2; design › Integration
— Hub listener registration + queue layout (Q6)).

This is the ``onEvent`` handler of a CDK ``custom-resources.Provider``. On
**Create/Update** it registers the orchestration consumer as THREE TMF688
listeners — all with callback ``sqs:orchestration`` (the hub derives the
bus-rule queue name from the callback, so all three rules target the ONE
pre-provisioned delivery queue ``galaxy-eventhub-orchestration`` and the
coordinator branches on ``detail.type``):

1. ``component=service-ordering`` — the plan-build trigger
   (``ServiceOrderCreateEvent``) + cancellation (``CancelServiceOrderCreateEvent``);
2. ``component=product-ordering`` — the revision branch
   (``ProductOrderCreateEvent`` referencing an original);
3. ``component=orchestration`` — orchestration's OWN item events
   (``PlanItemStateChangeEvent`` / ``PlanItemFalloutEvent`` — the coordinator's
   plan-advance branch; events are triggers, never data sources).

Each registration is a ``POST {GALAXY_HUB_API_URL}/tmf-api/event/v4/hub`` with
``{callback, query}``, authenticated with the component's OWN dedicated M2M
token (client-credentials grant at ``GALAXY_AUTH_TOKEN_ENDPOINT``; the client
secret is read from Secrets Manager — ``GALAXY_M2M_SECRET_NAME`` — at run
time, never an env var). The additive Cedar policy
``name/orchestrationRegisterHub`` (Galaxy-dev-Orchestration) grants this
client ``registerHub``.

**Ensure-idempotent semantics (design › Migration Plan):** per registration,
``201`` → done; ``409 AlreadyRegistered`` → done (the consumer already has an
active registration — log and succeed, so a re-deploy or a CFN retry
converges); any other error → fail the deploy (CloudFormation rolls back).
Each POST carries a **fixed** ``Idempotency-Key`` (one per registration): the
hub's idempotency gateway replays the original result on a CFN retry with the
same key, so the registration converges instead of racing.

The hub verifies the pre-provisioned queue's dead-letter policy
(``maxReceiveCount`` = 5, the producer-trust invariant m-0919/m-1119) and
never mutates a queue it does not own (the queue carries no ``owner=event-hub``
tag).

On **Delete** this is a no-op: the queue is owned by this stack and is removed
with it; the teardown runbook (docs/runbooks/deploy-dev.md) covers the
registration cleanup.

**Secret hygiene:** the client secret and the exchanged token are never logged,
cached or echoed — the token-exchange request body carries the secret, so its
error path is raised with a generic message only.
"""

from __future__ import annotations

import json
import logging
import os
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

logger = logging.getLogger()

__all__ = ["lambda_handler"]

#: The hub API base path (the delivered event-hub API_BASE).
_HUB_API_BASE = "/tmf-api/event/v4"

#: The three deploy-time registrations (design › Integration Q6): all with
#: callback ``sqs:orchestration``; the hub derives the delivery-queue name
#: ``galaxy-eventhub-orchestration`` from the callback.
_DEFAULT_REGISTRATIONS: tuple[tuple[str, str], ...] = (
    ("sqs:orchestration", "component=service-ordering"),
    ("sqs:orchestration", "component=product-ordering"),
    ("sqs:orchestration", "component=orchestration"),
)

#: The fixed idempotency-key prefix (one key per registration — a CFN retry
#: replays the original result per registration).
_IDEMPOTENCY_KEY_PREFIX = "galaxy-orchestration-hub-registration"


def _get_secrets() -> Any:
    """The Secrets Manager client (lazy import; tests never need the runtime)."""
    import boto3

    return boto3.client("secretsmanager")


def _http_post(url: str, headers: dict[str, str], body: bytes) -> tuple[int, str]:
    """POST ``body`` to ``url``; return ``(status, body_text)``.

    Network/HTTP-protocol errors raise ``urllib.error.URLError`` (the caller
    turns them into a generic deploy failure). HTTP error statuses are NOT
    raised here — the caller inspects them (409 AlreadyRegistered is success).
    """
    request = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return response.status, response.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", errors="replace")


def _m2m_token() -> str:
    """Exchange the component M2M client's credentials for an access token.

    The client secret is read from Secrets Manager at run time (the SecretString
    IS the client secret — the delivered m2m-provisioner pattern). The error
    path carries NO secret detail (the request body carries the client secret,
    so it is never echoed).
    """
    client_id = os.environ["GALAXY_M2M_CLIENT_ID"]
    endpoint = os.environ["GALAXY_AUTH_TOKEN_ENDPOINT"]
    secret_name = os.environ["GALAXY_M2M_SECRET_NAME"]

    secret_response = _get_secrets().get_secret_value(SecretId=secret_name)
    client_secret = str(secret_response["SecretString"])

    body = urllib.parse.urlencode(
        {
            "grant_type": "client_credentials",
            "client_id": client_id,
            "client_secret": client_secret,
        }
    ).encode("utf-8")
    status, text = _http_post(
        endpoint,
        {"Content-Type": "application/x-www-form-urlencoded"},
        body,
    )
    if status != 200:
        # Generic message only — the response body could echo request detail.
        raise RuntimeError(f"M2M token exchange failed (HTTP {status})")
    try:
        token = str(json.loads(text)["access_token"])
    except (KeyError, ValueError, TypeError) as exc:
        raise RuntimeError("M2M token exchange returned no access token") from exc
    if not token:
        raise RuntimeError("M2M token exchange returned an empty access token")
    return token


def _register(token: str, callback: str, query: str, idempotency_key: str) -> str:
    """POST one hub registration; return the outcome (``created``/``already``).

    Raises ``RuntimeError`` on any error other than 409 AlreadyRegistered (the
    Provider framework fails the deploy; CloudFormation rolls back).
    """
    hub_url = os.environ["GALAXY_HUB_API_URL"].rstrip("/") + _HUB_API_BASE + "/hub"
    body = json.dumps({"callback": callback, "query": query}).encode("utf-8")
    status, text = _http_post(
        hub_url,
        {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {token}",
            "Idempotency-Key": idempotency_key,
        },
        body,
    )
    if status == 201:
        return "created"
    if status == 409:
        # Ensure-idempotent: the consumer already has an active registration.
        # The TMF error body carries the reason; only AlreadyRegistered is a
        # success — any other 409 fails the deploy.
        try:
            reason = str(json.loads(text).get("reason", ""))
        except ValueError:
            reason = ""
        if reason == "AlreadyRegistered":
            logger.info(
                "hub registration already active (409 AlreadyRegistered): %s", query
            )
            return "already"
        raise RuntimeError(f"hub registration rejected (HTTP 409, reason={reason!r})")
    raise RuntimeError(f"hub registration failed (HTTP {status})")


def _registrations_from_event(event: dict[str, Any]) -> list[tuple[str, str]]:
    """The registration list: ResourceProperties ``Registrations`` (a JSON
    array of ``{callback, query}``) when present, else the design defaults.
    """
    resource_properties = event.get("ResourceProperties") or {}
    raw = resource_properties.get("Registrations")
    if not raw:
        return list(_DEFAULT_REGISTRATIONS)
    try:
        parsed = json.loads(str(raw))
    except ValueError:
        raise RuntimeError("Registrations property is not valid JSON") from None
    if not isinstance(parsed, list) or not parsed:
        raise RuntimeError("Registrations property must be a non-empty JSON array")
    registrations: list[tuple[str, str]] = []
    for entry in parsed:
        if (
            not isinstance(entry, dict)
            or "callback" not in entry
            or "query" not in entry
        ):
            raise RuntimeError("each Registrations entry needs callback + query")
        registrations.append((str(entry["callback"]), str(entry["query"])))
    return registrations


def lambda_handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    """Provider ``onEvent`` handler. Returns ``{ PhysicalResourceId, Data? }``."""
    request_type = event.get("RequestType", "")
    physical_id = event.get("PhysicalResourceId") or ""

    if request_type == "Delete":
        # No-op: the queue is owned by this stack (removed with it); the
        # teardown runbook covers the registration cleanup.
        return {"PhysicalResourceId": physical_id or "hub-registration"}

    registrations = _registrations_from_event(event)

    try:
        token = _m2m_token()
        outcomes = [
            _register(token, callback, query, f"{_IDEMPOTENCY_KEY_PREFIX}-{index + 1}")
            for index, (callback, query) in enumerate(registrations)
        ]
    except Exception:
        # Log the full exception (type + message + traceback) to CloudWatch,
        # which is access-controlled; the Provider framework still gets only
        # the generic message in the CFN Reason, so no internal detail (and
        # never a secret) is echoed to CloudFormation events.
        logger.exception("hub registration failed")
        raise RuntimeError("Hub registration failed (see CloudWatch Logs)") from None

    logger.info("hub registration outcomes: %s", outcomes)
    return {
        "PhysicalResourceId": physical_id or "hub-registration",
        "Data": {
            "status": "registered",
            "outcomes": outcomes,
            "registrations": len(registrations),
        },
    }

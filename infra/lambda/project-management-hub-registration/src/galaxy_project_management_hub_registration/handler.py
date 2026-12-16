"""CloudFormation custom-resource handler for the project-management deploy-time
hub listener registration (add-project-management-core task 7.2; design › §6, D2).

This is the ``onEvent`` handler of a CDK ``custom-resources.Provider``. On
**Create/Update** it registers the project-management consumer as a TMF688
listener: ``POST {GALAXY_HUB_API_URL}/tmf-api/event/v4/hub`` with
``{callback: "sqs:project-management", query: "component=product-ordering"}``,
authenticated with the component's OWN dedicated M2M token (client-credentials
grant at ``GALAXY_AUTH_TOKEN_ENDPOINT``; the client secret is read from
Secrets Manager — ``GALAXY_M2M_SECRET_NAME`` — at run time, never an env var).
The additive Cedar policy ``name/projectManagementRegisterHub`` grants this
client ``registerHub``.

add-appointment-flowback task 8.4 (design › Integration › deploy-time listener
registration): the SAME function serves a SECOND registration CR instance
(``{callback: "sqs:project-management-flowback", query:
"component=integration-hub"}`` — the flowback consumer's channel). The
Idempotency-Key is derived per callback (``_idempotency_key``): the hub's
idempotency gateway keys stored results by handler + principal + key hash, and
both registrations share the handler and the M2M principal, so the delivered
fixed key would replay the first registration's stored result for the second.
The delivered first registration keeps its fixed key bit-for-bit.

**Ensure-idempotent semantics (design › §6):** ``201`` → done; ``409
AlreadyRegistered`` → done (the consumer already has an active registration —
log and succeed, so a re-deploy or a CFN retry converges); any other error →
fail the deploy (CloudFormation rolls back). The hub verifies the
pre-provisioned queue's dead-letter policy (``maxReceiveCount`` = 5, T-17) and
never mutates a queue it does not own (the queue carries no ``owner=event-hub``
tag).

The POST carries a **fixed** ``Idempotency-Key``: the hub's idempotency gateway
replays the original result on a CFN retry with the same key, so the
registration converges instead of racing.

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

#: The fixed idempotency key for the delivered first registration (the hub's
#: POST /hub requires Idempotency-Key; a fixed natural key makes CFN retries
#: converge — the gateway replays the original result).
_IDEMPOTENCY_KEY = "galaxy-project-management-hub-registration"

#: Fallback registration parameters (the stack passes them as ResourceProperties;
#: these match the design › §6 constants).
_DEFAULT_CALLBACK = "sqs:project-management"
_DEFAULT_QUERY = "component=product-ordering"


def _idempotency_key(callback: str) -> str:
    """The registration POST's Idempotency-Key, scoped per registration.

    The hub's idempotency gateway keys stored results by
    ``{handler}#{principal}#{hash(key)}`` (py-common idempotency.py) — the
    SAME handler and the SAME M2M principal serve every project-management
    registration, so a SECOND registration CR (add-appointment-flowback
    task 8.4 — ``sqs:project-management-flowback``) carrying the delivered
    fixed key would REPLAY the first registration's stored result instead of
    registering. The delivered first registration keeps its fixed key
    bit-for-bit (no behavior change on re-deploy: a fresh key would also
    converge via 409 AlreadyRegistered); any other callback derives a
    per-callback key so each registration converges on its own.
    """
    if callback == _DEFAULT_CALLBACK:
        return _IDEMPOTENCY_KEY
    return f"{_IDEMPOTENCY_KEY}#{callback}"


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


def _register(token: str, callback: str, query: str) -> str:
    """POST the hub registration; return the outcome (``created``/``already``).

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
            "Idempotency-Key": _idempotency_key(callback),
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
            logger.info("hub registration already active (409 AlreadyRegistered)")
            return "already"
        raise RuntimeError(f"hub registration rejected (HTTP 409, reason={reason!r})")
    raise RuntimeError(f"hub registration failed (HTTP {status})")


def lambda_handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    """Provider ``onEvent`` handler. Returns ``{ PhysicalResourceId, Data? }``."""
    request_type = event.get("RequestType", "")
    physical_id = event.get("PhysicalResourceId") or ""

    if request_type == "Delete":
        # No-op: the queue is owned by this stack (removed with it); the
        # teardown runbook covers the registration cleanup.
        return {"PhysicalResourceId": physical_id or "hub-registration"}

    resource_properties = event.get("ResourceProperties") or {}
    callback = str(resource_properties.get("Callback") or _DEFAULT_CALLBACK)
    query = str(resource_properties.get("Query") or _DEFAULT_QUERY)

    try:
        token = _m2m_token()
        outcome = _register(token, callback, query)
    except Exception:
        # Log the full exception (type + message + traceback) to CloudWatch,
        # which is access-controlled; the Provider framework still gets only
        # the generic message in the CFN Reason, so no internal detail (and
        # never a secret) is echoed to CloudFormation events.
        logger.exception("hub registration failed")
        raise RuntimeError("Hub registration failed (see CloudWatch Logs)") from None

    logger.info("hub registration outcome: %s", outcome)
    return {
        "PhysicalResourceId": physical_id or "hub-registration",
        "Data": {"status": "registered", "outcome": outcome},
    }

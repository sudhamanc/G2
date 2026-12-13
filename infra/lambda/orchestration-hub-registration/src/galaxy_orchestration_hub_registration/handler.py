"""CloudFormation custom-resource handler for the orchestration deploy-time
hub listener registrations (add-orchestration task 7.2; design › Integration
— Hub listener registration + queue layout (Q6)).

This is the ``onEvent`` handler of a CDK ``custom-resources.Provider``. On
**Create/Update** it registers the orchestration consumers as THREE TMF688
listeners with **distinct** callbacks/consumer_ids (design › Integration Q6 —
the m-1253 decision m-1259: the hub derives the bus-rule AND delivery-queue
name from the consumer_id and enforces one active registration per consumer,
migration 0008, so each event family needs its own consumer_id; the ONE
coordinator Lambda consumes all three queues):

1. ``sqs:orchestration-so`` (``component=service-ordering``) — the plan-build
   trigger (``ServiceOrderCreateEvent``) + cancellation
   (``CancelServiceOrderCreateEvent``);
2. ``sqs:orchestration-po`` (``component=product-ordering``) — the revision
   branch (``ProductOrderCreateEvent`` referencing an original);
3. ``sqs:orchestration-self`` (``component=orchestration``) — orchestration's
   OWN item events (``PlanItemStateChangeEvent`` / ``PlanItemFalloutEvent`` —
   the coordinator's plan-advance branch; events are triggers, never data
   sources).

After registering, the handler **retires the legacy single-consumer
registration** (``orchestration`` — superseded by the three above, board
m-1253) when the ``LegacyConsumerIds`` resource property names it: list the
active subscriptions, find the legacy consumer's, DELETE it (the hub removes
its bus rule — ADR-0014). Idempotent: once retired the list finds nothing.
Without this the stale bus rule would keep targeting the replaced queue.

Each registration is a ``POST {GALAXY_HUB_API_URL}/tmf-api/event/v4/hub`` with
``{callback, query}``, authenticated with the component's OWN dedicated M2M
token (client-credentials grant at ``GALAXY_AUTH_TOKEN_ENDPOINT``; the client
secret is read from Secrets Manager — ``GALAXY_M2M_SECRET_NAME`` — at run
time, never an env var). The additive Cedar policy
``name/orchestrationRegisterHub`` (Galaxy-dev-Orchestration) grants this
client ``registerHub``.

**Ensure-idempotent semantics (design › Migration Plan):** per registration,
``201`` → done; ``409 AlreadyRegistered`` → done (that consumer already has an
active registration — with distinct consumer_ids a 409 can only mean a genuine
duplicate of THAT registration; log and succeed, so a re-deploy or a CFN retry
converges); any other error → fail the deploy (CloudFormation rolls back).
Each POST carries a **content-derived** ``Idempotency-Key`` (a hash of
``callback|query``): the hub's idempotency gateway replays the stored result
per key, so a fixed index key would replay the OLD registration's result when
the registration content changes (the m-1253 fix re-deploy), while a
content-derived key keeps CFN retries converging (same content → same key →
replay) and registers changed content fresh.

The hub verifies each pre-provisioned queue's dead-letter policy
(``maxReceiveCount`` = 5, the producer-trust invariant m-0919/m-1119) and
never mutates a queue it does not own (the queues carry no ``owner=event-hub``
tag).

On **Delete** this is a no-op: the queue is owned by this stack and is removed
with it; the teardown runbook (docs/runbooks/deploy-dev.md) covers the
registration cleanup.

**Secret hygiene:** the client secret and the exchanged token are never logged,
cached or echoed — the token-exchange request body carries the secret, so its
error path is raised with a generic message only.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

logger = logging.getLogger()
# The Lambda Python runtime pre-configures the root logger (it already has a
# handler), which makes ``basicConfig`` a no-op — it does NOT set the level then,
# so the registration outcomes (INFO) — the deploy-time evidence of what
# registered and what the legacy cleanup retired — would be swallowed at the
# default WARNING. Set the level explicitly (works whether or not the runtime
# added a handler), then let basicConfig add a handler only if none exists.
logger.setLevel(logging.INFO)
logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")

__all__ = ["lambda_handler"]

#: The hub API base path (the delivered event-hub API_BASE).
_HUB_API_BASE = "/tmf-api/event/v4"

#: The three deploy-time registrations (design › Integration Q6 — the m-1253
#: decision m-1259): DISTINCT callbacks/consumer_ids — the hub derives the
#: bus-rule AND delivery-queue name ``galaxy-eventhub-<consumerId>`` from the
#: callback and enforces one active registration per consumer (migration
#: 0008), so each event family gets its own consumer_id.
_DEFAULT_REGISTRATIONS: tuple[tuple[str, str], ...] = (
    ("sqs:orchestration-so", "component=service-ordering"),
    ("sqs:orchestration-po", "component=product-ordering"),
    ("sqs:orchestration-self", "component=orchestration"),
)

#: The idempotency-key prefix (the key is content-derived — see
#: ``_idempotency_key``).
_IDEMPOTENCY_KEY_PREFIX = "galaxy-orchestration-hub-registration"


def _idempotency_key(callback: str, query: str) -> str:
    """The content-derived idempotency key for one registration.

    A hash of ``callback|query`` — the hub's idempotency gateway replays the
    stored response per key (24 h), so a FIXED index key would replay the old
    registration's result when the registration content changes (the m-1253
    fix re-deploy), silently skipping the new consumer. Content-derived keys
    keep CFN retries converging (same content → same key → replay) while
    changed content registers fresh.
    """
    digest = hashlib.sha256(f"{callback}|{query}".encode()).hexdigest()
    return f"{_IDEMPOTENCY_KEY_PREFIX}-{digest[:16]}"


def _get_secrets() -> Any:
    """The Secrets Manager client (lazy import; tests never need the runtime)."""
    import boto3

    return boto3.client("secretsmanager")


def _http_request(
    method: str, url: str, headers: dict[str, str], body: bytes | None = None
) -> tuple[int, str]:
    """``method`` ``url`` with ``headers`` (+ optional ``body``); return
    ``(status, body_text)``.

    Network/HTTP-protocol errors raise ``urllib.error.URLError`` (the caller
    turns them into a generic deploy failure). HTTP error statuses are NOT
    raised here — the caller inspects them (409 AlreadyRegistered is success
    for registration; 404 is success for the legacy unregister).
    """
    request = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return response.status, response.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", errors="replace")


def _http_post(url: str, headers: dict[str, str], body: bytes) -> tuple[int, str]:
    """POST ``body`` to ``url`` (the registration/token-exchange seam)."""
    return _http_request("POST", url, headers, body)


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


def _legacy_consumer_ids_from_event(event: dict[str, Any]) -> list[str]:
    """The legacy consumer ids to retire: ResourceProperties
    ``LegacyConsumerIds`` (a JSON array of strings) when present, else none.
    """
    resource_properties = event.get("ResourceProperties") or {}
    raw = resource_properties.get("LegacyConsumerIds")
    if not raw:
        return []
    try:
        parsed = json.loads(str(raw))
    except ValueError:
        raise RuntimeError("LegacyConsumerIds property is not valid JSON") from None
    if not isinstance(parsed, list) or any(
        not isinstance(item, str) for item in parsed
    ):
        raise RuntimeError("LegacyConsumerIds must be a JSON array of strings")
    return [str(item) for item in parsed]


def _retire_legacy_consumers(token: str, consumer_ids: list[str]) -> dict[str, str]:
    """Retire the legacy single-consumer registrations (board m-1253).

    For each legacy consumer id: list the ACTIVE hub subscriptions, find the
    one whose ``consumerId`` matches, and DELETE it (the hub removes its bus
    rule — ADR-0014 — so the stale rule does not keep targeting the replaced
    queue). Idempotent: once retired the list finds nothing (``none``); a
    DELETE that races a concurrent retire returns 404 (``already-gone``).
    Any other error fails the deploy (CloudFormation rolls back; the retry
    converges).
    """
    hub_base = os.environ["GALAXY_HUB_API_URL"].rstrip("/") + _HUB_API_BASE
    outcomes: dict[str, str] = {}
    for consumer_id in consumer_ids:
        status, text = _http_request(
            "GET",
            f"{hub_base}/hub?state=active&limit=100",
            {"Authorization": f"Bearer {token}"},
        )
        if status != 200:
            raise RuntimeError(
                f"legacy consumer list failed (HTTP {status}) for {consumer_id}"
            )
        try:
            items = json.loads(text)
        except ValueError:
            raise RuntimeError("legacy consumer list returned invalid JSON") from None
        if not isinstance(items, list):
            raise RuntimeError(  # noqa: TRY004 - a malformed hub response is a deploy failure (the handler's RuntimeError error contract), not a caller type error
                "legacy consumer list is not a JSON array"
            )
        subscription_ids = [
            str(item.get("id"))
            for item in items
            if isinstance(item, dict) and item.get("consumerId") == consumer_id
        ]
        if not subscription_ids:
            outcomes[consumer_id] = "none"
            continue
        for subscription_id in subscription_ids:
            status, _ = _http_request(
                "DELETE",
                f"{hub_base}/hub/{subscription_id}",
                {"Authorization": f"Bearer {token}"},
            )
            if status == 204:
                outcomes[consumer_id] = "unregistered"
            elif status == 404:
                # Already retired (a concurrent retire) — success.
                outcomes[consumer_id] = "already-gone"
            else:
                raise RuntimeError(
                    f"legacy consumer unregister failed (HTTP {status}) "
                    f"for {consumer_id}"
                )
    return outcomes


def lambda_handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    """Provider ``onEvent`` handler. Returns ``{ PhysicalResourceId, Data? }``."""
    request_type = event.get("RequestType", "")
    physical_id = event.get("PhysicalResourceId") or ""

    if request_type == "Delete":
        # No-op: the queue is owned by this stack (removed with it); the
        # teardown runbook covers the registration cleanup.
        return {"PhysicalResourceId": physical_id or "hub-registration"}

    registrations = _registrations_from_event(event)
    legacy_consumer_ids = _legacy_consumer_ids_from_event(event)

    try:
        token = _m2m_token()
        outcomes = [
            _register(token, callback, query, _idempotency_key(callback, query))
            for callback, query in registrations
        ]
        legacy_outcomes = _retire_legacy_consumers(token, legacy_consumer_ids)
    except Exception:
        # Log the full exception (type + message + traceback) to CloudWatch,
        # which is access-controlled; the Provider framework still gets only
        # the generic message in the CFN Reason, so no internal detail (and
        # never a secret) is echoed to CloudFormation events.
        logger.exception("hub registration failed")
        raise RuntimeError("Hub registration failed (see CloudWatch Logs)") from None

    logger.info("hub registration outcomes: %s", outcomes)
    if legacy_outcomes:
        logger.info("legacy consumer cleanup outcomes: %s", legacy_outcomes)
    return {
        "PhysicalResourceId": physical_id or "hub-registration",
        "Data": {
            "status": "registered",
            "outcomes": outcomes,
            "registrations": len(registrations),
            "legacyCleanup": legacy_outcomes,
        },
    }

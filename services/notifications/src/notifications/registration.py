"""The ``notifications-listener-registration`` deploy-time CR function
(task 6.4 — the orchestration m-1253/m-1259 pattern) + the runtime
listener reconcile (D3).

**Deploy-time (the CR ``onEvent``):** the three **component-scoped** hub
registrations — the hub query grammar is single-valued per key (verified
against ``services/event-hub/src/event_hub/provisioning.py`` ``QUERY_KEYS``),
so per-event-type registration would mean one registration + queue per type;
the component scope is the delivered orchestration precedent and covers
every current and near-term event type with three queues:

- ``notifications-po``   → ``component=product-ordering``
- ``notifications-orch`` → ``component=orchestration``
- ``notifications-pm``   → ``component=project-management``

Each registration is a ``POST {GALAXY_HUB_API_URL}/tmf-api/event/v4/hub``
with ``{callback: sqs:<consumerId>, query}``, authenticated with the
component's OWN M2M token; a deterministic **content-derived**
``Idempotency-Key`` per registration (a hash of ``callback|query`` — the
hub's gateway replays the stored result per key, so CFN retries converge
while changed content registers fresh). Ensure-idempotent: ``201`` → done;
``409 AlreadyRegistered`` → done (log + success); any other error → fail the
deploy. ``retire-superseded``: the ``LegacyConsumerIds`` resource property
names legacy registrations to retire at deploy (idempotent — once retired
the list finds nothing).

**Runtime reconcile (D3):** :func:`reconcile_components_for_event_types` —
for each covered component referenced by the enabled rules, ``GET
/hub?state=active`` → if absent, ``POST /hub`` with the component query
(201 → done; 409 → done). A failed reconcile is logged + metric'd and
retried on the next rule write — it **never blocks or rolls back** the rule
commit (the caller wraps it fail-open).

**Recorded limitation:** an event type from a component NOT in the three
registrations needs a deploy (a new queue + ESM cannot be created at
runtime). The at-risk rule is seeded enabled on
``PlanItemAtRiskRaisedEvent`` (covered by the orchestration registration);
``add-four-date-model`` remains the event's producer and must emit it from
a covered component (or a new registration — flagged on the board).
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

from notifications import m2m

__all__ = [
    "COMPONENT_QUERIES",
    "REGISTRATIONS",
    "lambda_handler",
    "reconcile_components_for_event_types",
]

logger = logging.getLogger()
# The Lambda Python runtime pre-configures the root logger (it already has a
# handler), which makes ``basicConfig`` a no-op — it does NOT set the level
# then, so the registration outcomes (INFO) would be swallowed at the default
# WARNING (the orchestration registration handler's lesson).
logger.setLevel(logging.INFO)
logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")

#: The hub API base path (the delivered event-hub API_BASE).
_HUB_API_BASE = "/tmf-api/event/v4"

#: The three component-scoped registrations (consumerId → the single-valued
#: component query).
REGISTRATIONS: tuple[tuple[str, str], ...] = (
    ("notifications-po", "component=product-ordering"),
    ("notifications-orch", "component=orchestration"),
    ("notifications-pm", "component=project-management"),
)

#: The covered components (the reconcile's universe).
COMPONENT_QUERIES: dict[str, str] = {
    "product-ordering": "component=product-ordering",
    "orchestration": "component=orchestration",
    "project-management": "component=project-management",
}

#: The event types each covered component produces (the reconcile maps an
#: enabled rule's event types to components).
_COMPONENT_EVENT_TYPES: dict[str, tuple[str, ...]] = {
    "product-ordering": (
        "ProductOrderCreateEvent",
        "ProductOrderStateChangeEvent",
    ),
    "orchestration": (
        "PlanJeopardyRaisedEvent",
        "PlanMilestoneReachedEvent",
        "PlanItemAtRiskRaisedEvent",
    ),
    "project-management": (
        "MilestoneStateChangeEvent",
        "ProjectTaskStateChangeEvent",
    ),
}

#: The idempotency-key prefix (the key is content-derived).
_IDEMPOTENCY_KEY_PREFIX = "galaxy-notifications-hub-registration"


def _idempotency_key(callback: str, query: str) -> str:
    """The deterministic content-derived key for one registration (a hash of
    ``callback|query`` — CFN retries converge; changed content registers
    fresh — the m-1253 lesson)."""
    digest = hashlib.sha256(f"{callback}|{query}".encode()).hexdigest()
    return f"{_IDEMPOTENCY_KEY_PREFIX}-{digest[:16]}"


def _http_request(
    method: str, url: str, headers: dict[str, str], body: bytes | None = None
) -> tuple[int, str]:
    request = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return response.status, response.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", errors="replace")


def _hub_url() -> str:
    return os.environ["GALAXY_HUB_API_URL"].rstrip("/") + _HUB_API_BASE + "/hub"


def _register(token: str, callback: str, query: str) -> str:
    """POST one hub registration; return the outcome (``created``/``already``).

    Raises ``RuntimeError`` on any error other than 409 AlreadyRegistered
    (the Provider framework fails the deploy)."""
    body = json.dumps({"callback": callback, "query": query}).encode("utf-8")
    status, text = _http_request(
        "POST",
        _hub_url(),
        {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {token}",
            "Idempotency-Key": _idempotency_key(callback, query),
        },
        body,
    )
    if status == 201:
        return "created"
    if status == 409:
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


def _active_consumer_ids(token: str) -> set[str]:
    """The active registrations' consumer ids (the reconcile's read)."""
    status, text = _http_request(
        "GET",
        _hub_url() + "?state=active&limit=100",
        {"Authorization": f"Bearer {token}"},
    )
    if status != 200:
        raise RuntimeError(f"hub subscription list failed (HTTP {status})")
    try:
        items = json.loads(text)
    except ValueError:
        raise RuntimeError("hub subscription list returned invalid JSON") from None
    if not isinstance(items, list):
        raise RuntimeError("hub subscription list is not a JSON array")  # noqa: TRY004 — a malformed hub response is a deploy failure (the handler's RuntimeError error contract), not a caller type error
    return {
        str(item.get("consumerId"))
        for item in items
        if isinstance(item, dict) and item.get("consumerId")
    }


def _retire_legacy(token: str, consumer_ids: list[str]) -> dict[str, str]:
    """Retire the legacy registrations (idempotent — once retired the list
    finds nothing)."""
    outcomes: dict[str, str] = {}
    active = _active_consumer_ids(token)
    hub_base = _hub_url()
    for consumer_id in consumer_ids:
        if consumer_id not in active:
            outcomes[consumer_id] = "none"
            continue
        # Find the subscription ids of the legacy consumer and DELETE them.
        status, text = _http_request(
            "GET",
            hub_base + "?state=active&limit=100",
            {"Authorization": f"Bearer {token}"},
        )
        if status != 200:
            raise RuntimeError(f"legacy consumer list failed (HTTP {status})")
        items = json.loads(text)
        subscription_ids = [
            str(item.get("id"))
            for item in items
            if isinstance(item, dict) and item.get("consumerId") == consumer_id
        ]
        for subscription_id in subscription_ids:
            status, _ = _http_request(
                "DELETE",
                f"{hub_base}/{urllib.parse.quote(subscription_id, safe='')}",
                {"Authorization": f"Bearer {token}"},
            )
            if status == 204:
                outcomes[consumer_id] = "unregistered"
            elif status == 404:
                outcomes[consumer_id] = "already-gone"
            else:
                raise RuntimeError(
                    f"legacy consumer unregister failed (HTTP {status}) for {consumer_id}"
                )
    return outcomes


def lambda_handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    """The Provider ``onEvent`` handler. Returns ``{PhysicalResourceId, Data?}``."""
    request_type = event.get("RequestType", "")
    physical_id = event.get("PhysicalResourceId") or ""
    if request_type == "Delete":
        # No-op: the queues are owned by this stack (removed with it); the
        # teardown runbook covers the registration cleanup.
        return {"PhysicalResourceId": physical_id or "notifications-hub-registration"}

    resource_properties = event.get("ResourceProperties") or {}
    legacy_raw = resource_properties.get("LegacyConsumerIds")
    legacy_ids: list[str] = []
    if legacy_raw:
        try:
            parsed = json.loads(str(legacy_raw))
        except ValueError:
            raise RuntimeError("LegacyConsumerIds property is not valid JSON") from None
        if not isinstance(parsed, list) or any(
            not isinstance(item, str) for item in parsed
        ):
            raise RuntimeError("LegacyConsumerIds must be a JSON array of strings")
        legacy_ids = [str(item) for item in parsed]

    try:
        token = m2m.m2m_token_provider()()
        outcomes = [
            _register(token, f"sqs:{consumer_id}", query)
            for consumer_id, query in REGISTRATIONS
        ]
        legacy_outcomes = _retire_legacy(token, legacy_ids) if legacy_ids else {}
    except Exception:
        # Log the full exception to CloudWatch (access-controlled); the
        # Provider framework gets only the generic message in the CFN Reason.
        logger.exception("hub registration failed")
        raise RuntimeError("Hub registration failed (see CloudWatch Logs)") from None

    logger.info("hub registration outcomes: %s", outcomes)
    return {
        "PhysicalResourceId": physical_id or "notifications-hub-registration",
        "Data": {
            "status": "registered",
            "outcomes": outcomes,
            "registrations": len(REGISTRATIONS),
            "legacyCleanup": legacy_outcomes,
        },
    }


# --------------------------------------------------------------------------
# The runtime reconcile (D3 — called fail-open from the rule-write path)
# --------------------------------------------------------------------------


def reconcile_components_for_event_types(event_types: set[str]) -> dict[str, str]:
    """Ensure a registration exists for every covered component referenced
    by the given enabled-rule event types. Returns ``{consumerId: outcome}``
    (``present``/``created``/``already``).

    Raises on a hub failure — the caller (the rule-write path) wraps it
    fail-open: a failed reconcile is logged + metric'd and retried on the
    next rule write; it never blocks or rolls back the commit.
    """
    needed = sorted(
        component
        for component, types in _COMPONENT_EVENT_TYPES.items()
        if event_types & set(types)
    )
    if not needed:
        return {}
    token = m2m.m2m_token_provider()()
    active = _active_consumer_ids(token)
    outcomes: dict[str, str] = {}
    for component in needed:
        consumer_id = next(
            cid for cid, query in REGISTRATIONS if query == COMPONENT_QUERIES[component]
        )
        if consumer_id in active:
            outcomes[consumer_id] = "present"
            continue
        outcomes[consumer_id] = _register(
            token, f"sqs:{consumer_id}", COMPONENT_QUERIES[component]
        )
    return outcomes

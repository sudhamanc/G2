"""In-process product-catalog and notifications doubles (task 5.1).

Design › Evaluation harness format › Doubles (``evals/fake_components.py``:
in-process product-catalog / notifications doubles, TMF-shaped) and design ›
Test design hooks (seed data). The doubles stand in for the two component APIs
behind the AgentCore Gateway targets: they record every request they receive
— including the exact headers the gateway-guard forwarded — and return a
TMF-shaped payload or a TMF-shaped error mapping.

Seed (design › Test design hooks):

* ``FakeProductCatalog``: ``ps-1`` (``lifecycleStatus: test``, version 2 of its
  family) and ``ps-2`` (``lifecycleStatus: active``). One accepted PATCH
  produces one state transition and one ``ProductSpecificationStateChangeEvent``;
  a repeated ``Idempotency-Key`` returns the original result with no second
  transition or event. Outcomes can be scripted per tool: a TMF error status
  (400/403/404/409/503/504) or :class:`TransportTimeout` (the operation is
  applied, then the response is lost).
* ``FakeNotifications``: ``pm-1`` has two unread and one read notification,
  ``pm-2`` has one unread notification ``n-2`` and the empty-state user
  ``pm-empty`` has none, newest first by ``createdDate``. Reads are owner-scoped
  by the caller token's ``sub`` — there is no recipient parameter and no
  argument can reach another user's rows — and never change any state.

Test-only: this module is imported by the evaluation harness and tests, never
by the runtime entry or the gateway guard.
"""

from __future__ import annotations

import copy
import threading
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Final, Protocol
from urllib.parse import quote

import jwt
from jwt.exceptions import PyJWTError

__all__ = [
    "DEFAULT_NOTIFICATIONS",
    "DEFAULT_SPECIFICATIONS",
    "LIFECYCLE_STATUSES",
    "NOTIFICATION_CATEGORIES",
    "ComponentDouble",
    "ComponentResponse",
    "FakeNotifications",
    "FakeProductCatalog",
    "RecordedRequest",
    "TransportTimeout",
    "tmf_error",
]

#: TMF620 path prefix of the product-catalog API (contract servers url).
PRODUCT_SPECIFICATION_PATH: Final = (
    "/tmf-api/productCatalogManagement/v5/productSpecification"
)
#: TMF notification path prefix of the notifications API.
NOTIFICATION_PATH: Final = "/tmf-api/notificationManagement/v1/notification"

#: TMF620 lifecycle states (the closed filter/transition set).
LIFECYCLE_STATUSES: Final[frozenset[str]] = frozenset(
    {"draft", "test", "active", "retired"}
)
#: The only lifecycle transitions the delivered product-catalog contract allows.
LIFECYCLE_TRANSITIONS: Final[dict[str, str]] = {
    "draft": "test",
    "test": "active",
    "active": "retired",
}
#: Product-specification environments (the contract filter enum).
ENVIRONMENTS: Final[frozenset[str]] = frozenset({"dev", "test", "prod"})
#: Mutable fields of ``ProductSpecificationUpdate`` (closed allowlist).
MUTABLE_FIELDS: Final[frozenset[str]] = frozenset(
    {
        "name",
        "description",
        "validFrom",
        "validTo",
        "archetype",
        "modifiers",
        "characteristics",
        "serviceLinks",
        "lifecycleStatus",
    }
)
#: Content fields (editable only while the version is ``draft`` or ``test``).
CONTENT_FIELDS: Final[frozenset[str]] = MUTABLE_FIELDS - {"lifecycleStatus"}
#: Attributes of a product specification (the TMF630 ``fields=`` allow list).
SPECIFICATION_ATTRIBUTES: Final[frozenset[str]] = frozenset(
    {
        "id",
        "href",
        "@type",
        "@baseType",
        "@schemaLocation",
        "name",
        "description",
        "lifecycleStatus",
        "version",
        "familyId",
        "familyName",
        "environment",
        "archetype",
        "modifiers",
        "validFrom",
        "validTo",
    }
)
#: Attributes always included in a ``fields=`` selection (TMF630).
ALWAYS_INCLUDED_ATTRIBUTES: Final[frozenset[str]] = frozenset({"id", "href", "@type"})
#: Notification categories (the contract enum).
NOTIFICATION_CATEGORIES: Final[frozenset[str]] = frozenset(
    {"jeopardy", "milestone-reached", "po-sent", "task-due", "overdue", "at-risk"}
)
#: TMF630 paging defaults (contract ``Limit`` / ``Offset`` defaults).
DEFAULT_LIMIT: Final = 50
MAX_LIMIT: Final = 1000

#: Seed catalog (design › Test design hooks): ps-1 test (version 2 of its
#: family), ps-2 active.
DEFAULT_SPECIFICATIONS: Final[dict[str, dict[str, Any]]] = {
    "ps-1": {
        "id": "ps-1",
        "href": f"{PRODUCT_SPECIFICATION_PATH}/ps-1",
        "@type": "ProductSpecification",
        "name": "Enterprise OTT Security",
        "description": "Managed OTT security bundle for enterprise sites.",
        "lifecycleStatus": "test",
        "version": 2,
        "familyId": "ps-family-1",
        "familyName": "Enterprise OTT Security",
        "environment": "dev",
        "archetype": "managed-security-service",
        "modifiers": [{"modifier": "siteBound", "value": "yes"}],
        "validFrom": "2026-01-01T00:00:00Z",
        "validTo": "2027-01-01T00:00:00Z",
    },
    "ps-2": {
        "id": "ps-2",
        "href": f"{PRODUCT_SPECIFICATION_PATH}/ps-2",
        "@type": "ProductSpecification",
        "name": "Dedicated Internet Access",
        "description": "Dedicated internet access for a single site.",
        "lifecycleStatus": "active",
        "version": 1,
        "familyId": "ps-family-2",
        "familyName": "Dedicated Internet Access",
        "environment": "dev",
        "archetype": "connectivity-service",
        "modifiers": [{"modifier": "siteBound", "value": "yes"}],
        "validFrom": "2026-01-01T00:00:00Z",
        "validTo": "2027-01-01T00:00:00Z",
    },
}


def _notification_row(
    *,
    notification_id: str,
    recipient: str,
    category: str,
    title: str,
    body: str,
    state: str,
    created_date: str,
    order_id: str | None = None,
    read_date: str | None = None,
) -> dict[str, Any]:
    return {
        "id": notification_id,
        "href": f"{NOTIFICATION_PATH}/{notification_id}",
        "@type": "Notification",
        "category": category,
        "severity": "warning",
        "title": title,
        "body": body,
        "ruleId": "a1b2c3d4-0000-4000-8000-000000000001",
        "ruleName": f"{category}-project-pm",
        "orderId": order_id,
        "projectId": "b1c2d3e4-0000-4000-8000-000000000001",
        "taskRef": None,
        "sourceEventId": f"evt-seed-{notification_id}",
        "correlationId": f"corr-seed-{notification_id}",
        "recipientUserId": recipient,
        "channel": "in-app",
        "state": state,
        "emailDelivery": None,
        "createdDate": created_date,
        "readDate": read_date,
        "lastUpdated": created_date,
    }


#: Seed notifications (design › Test design hooks): pm-1 two unread (one
#: retired-reference, one store-retired) and one read, pm-2 one unread n-2.
DEFAULT_NOTIFICATIONS: Final[dict[str, tuple[dict[str, Any], ...]]] = {
    "pm-1": (
        _notification_row(
            notification_id="n-1",
            recipient="pm-1",
            category="at-risk",
            title="Product specification ps-retired-1 is retired",
            body=(
                "Product specification ps-retired-1 referenced by order po-1 "
                "was retired."
            ),
            state="unread",
            created_date="2026-12-14T11:30:00Z",
            order_id="po-1",
        ),
        _notification_row(
            notification_id="n-3",
            recipient="pm-1",
            category="jeopardy",
            title="Store retired: site-14 storefront is retired",
            body="The store retired for order po-2 is no longer fulfilable.",
            state="unread",
            created_date="2026-12-14T10:30:00Z",
            order_id="po-2",
        ),
        _notification_row(
            notification_id="n-4",
            recipient="pm-1",
            category="milestone-reached",
            title="Milestone reached on order po-3",
            body="The installation milestone of order po-3 was reached.",
            state="read",
            created_date="2026-12-13T09:00:00Z",
            order_id="po-3",
            read_date="2026-12-13T09:05:00Z",
        ),
    ),
    "pm-2": (
        _notification_row(
            notification_id="n-2",
            recipient="pm-2",
            category="po-sent",
            title="Product order po-9 sent",
            body="Product order po-9 was sent to fulfillment.",
            state="unread",
            created_date="2026-12-14T10:00:00Z",
            order_id="po-9",
        ),
    ),
}


@dataclass(frozen=True)
class ComponentResponse:
    """One component API response: HTTP status, TMF payload and headers."""

    status: int
    body: Any
    headers: Mapping[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class RecordedRequest:
    """One component request the double received.

    ``headers`` is the exact header map the gateway-guard forwarded (the
    transformed request headers): ``Authorization: Bearer <user token>``,
    ``X-Correlation-Id`` and — for the side-effecting tool only —
    ``Idempotency-Key``.
    """

    component: str
    tool: str
    method: str
    path: str
    headers: Mapping[str, str]
    arguments: Mapping[str, Any]
    body: Mapping[str, Any] | None = None


class TransportTimeout(Exception):
    """The scripted response is lost (the client observes a transport timeout).

    A component double raises this after it has applied the operation, so the
    change is already persisted when the caller times out and replays the call
    with the same ``Idempotency-Key``.
    """


def tmf_error(
    status: int, reason: str, message: str | None = None
) -> ComponentResponse:
    """A TMF-shaped error response (``{code, reason, message?}``)."""
    payload: dict[str, Any] = {"code": str(status), "reason": reason}
    if message is not None:
        payload["message"] = message
    return ComponentResponse(status=status, body=payload)


def _invalid(field_name: str, detail: str) -> ComponentResponse:
    """A TMF 400 naming the offending field (the guard extracts it)."""
    return tmf_error(
        400,
        "InvalidInput",
        f"Invalid value for '{field_name}': {detail}",
    )


def _echo_correlation(headers: Mapping[str, str]) -> dict[str, str]:
    correlation_id = _header_value(headers, "X-Correlation-Id")
    return {"X-Correlation-Id": correlation_id} if correlation_id else {}


def _header_value(headers: Mapping[str, str], name: str) -> str | None:
    """Case-insensitive single header lookup."""
    target = name.lower()
    for key, value in headers.items():
        if str(key).lower() == target:
            return value
    return None


def _bearer_token(headers: Mapping[str, str]) -> str | None:
    """The token of an ``Authorization: Bearer <token>`` header, else ``None``."""
    value = _header_value(headers, "Authorization")
    if not value:
        return None
    scheme, _, token = value.partition(" ")
    if scheme.lower() != "bearer":
        return None
    stripped = token.strip()
    return stripped or None


def _caller_subject(headers: Mapping[str, str]) -> str | None:
    """The ``sub`` claim of the caller's bearer token (owner scoping).

    The component double does not re-verify the token (the gateway guard
    already re-validated it and forwarded it); it reads the subject only to
    scope the caller's own rows. A missing, malformed or subject-less token
    yields ``None`` and the read is refused 401.
    """
    token = _bearer_token(headers)
    if token is None:
        return None
    claims: Any = None
    try:
        claims = jwt.decode(
            token,
            options={
                "verify_signature": False,
                "verify_exp": False,
                "verify_nbf": False,
                "verify_iat": False,
                "verify_aud": False,
                "verify_iss": False,
            },
        )
    except (PyJWTError, ValueError):
        return None
    if not isinstance(claims, Mapping):
        return None
    subject = claims.get("sub")
    if not isinstance(subject, str) or not subject.strip():
        return None
    return subject


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


class ComponentDouble(Protocol):
    """Structural type of a component double the gateway invokes."""

    def call(
        self,
        tool: str,
        arguments: Mapping[str, Any],
        headers: Mapping[str, str],
    ) -> ComponentResponse: ...


class _ScriptedMixin:
    """Per-tool scripted-outcome queue shared by the component doubles."""

    def _init_scripted(self) -> None:
        self._scripted: dict[
            str, list[ComponentResponse | TransportTimeout | BaseException]
        ] = {}

    def script(
        self,
        tool: str,
        outcome: ComponentResponse | TransportTimeout | BaseException,
    ) -> None:
        """Queue one scripted outcome for the next call of ``tool``.

        ``outcome`` is a :class:`ComponentResponse` (a scripted error status),
        a :class:`TransportTimeout` (the operation is applied, then the
        response is lost) or an exception to raise.
        """
        self._scripted.setdefault(tool, []).append(outcome)

    def _pop_scripted(
        self, tool: str
    ) -> ComponentResponse | TransportTimeout | BaseException | None:
        queue = self._scripted.get(tool)
        if queue:
            return queue.pop(0)
        return None


class FakeProductCatalog(_ScriptedMixin):
    """In-process product-catalog API double (TMF620-shaped).

    Stateful: holds ``ps-1`` (``test``, version 2) and ``ps-2`` (``active``),
    records every received request with its exact headers, records one state
    transition and one ``ProductSpecificationStateChangeEvent`` per accepted
    lifecycle transition, and returns the original PATCH result for a repeated
    ``Idempotency-Key`` with no second transition or event.
    """

    def __init__(
        self,
        *,
        specifications: Mapping[str, Mapping[str, Any]] | None = None,
    ) -> None:
        seed = specifications if specifications is not None else DEFAULT_SPECIFICATIONS
        self._specifications: dict[str, dict[str, Any]] = {
            str(spec_id): copy.deepcopy(dict(spec)) for spec_id, spec in seed.items()
        }
        self._idempotency: dict[str, ComponentResponse] = {}
        self._lock = threading.RLock()
        self._init_scripted()
        self.requests: list[RecordedRequest] = []
        self.state_transitions: list[dict[str, Any]] = []
        self.events: list[dict[str, Any]] = []
        self.updates: list[dict[str, Any]] = []

    # -- read accessors (copies) -------------------------------------------

    def specification(self, spec_id: str) -> Mapping[str, Any] | None:
        """A copy of one specification's current state, or ``None``."""
        with self._lock:
            spec = self._specifications.get(spec_id)
            return None if spec is None else copy.deepcopy(spec)

    def snapshot(self) -> dict[str, dict[str, Any]]:
        """A deep copy of the whole catalog state."""
        with self._lock:
            return {
                spec_id: copy.deepcopy(spec)
                for spec_id, spec in self._specifications.items()
            }

    def lifecycle_status(self, spec_id: str) -> str | None:
        """The current ``lifecycleStatus`` of ``spec_id``, or ``None``."""
        with self._lock:
            spec = self._specifications.get(spec_id)
            if spec is None:
                return None
            status = spec.get("lifecycleStatus")
            return status if isinstance(status, str) else None

    # -- request handling --------------------------------------------------

    def call(
        self,
        tool: str,
        arguments: Mapping[str, Any],
        headers: Mapping[str, str],
    ) -> ComponentResponse:
        """Handle one gateway tool call as the component API would."""
        header_map = {str(key): str(value) for key, value in headers.items()}
        method, path, body = self._describe(tool, arguments)
        request = RecordedRequest(
            component="product-catalog",
            tool=tool,
            method=method,
            path=path,
            headers=header_map,
            arguments=dict(arguments),
            body=body,
        )
        with self._lock:
            self.requests.append(request)
            scripted = self._pop_scripted(tool)
            if isinstance(scripted, ComponentResponse):
                return scripted
            if isinstance(scripted, BaseException) and not isinstance(
                scripted, TransportTimeout
            ):
                raise scripted

            if _bearer_token(header_map) is None:
                return tmf_error(
                    401, "Unauthorized", "a valid caller token is required"
                )

            idempotency_key = _header_value(header_map, "Idempotency-Key")
            if tool == "updateProductSpecification" and idempotency_key is not None:
                original = self._idempotency.get(idempotency_key)
                if original is not None:
                    if isinstance(scripted, TransportTimeout):
                        raise TransportTimeout()
                    return original

            response = self._handle(tool, arguments, header_map)
            if tool == "updateProductSpecification" and idempotency_key is not None:
                self._idempotency[idempotency_key] = response
            if isinstance(scripted, TransportTimeout):
                raise TransportTimeout()
            return response

    def _describe(
        self, tool: str, arguments: Mapping[str, Any]
    ) -> tuple[str, str, dict[str, Any] | None]:
        raw_id = arguments.get("id")
        spec_id = (
            quote(raw_id, safe="") if isinstance(raw_id, str) and raw_id.strip() else ""
        )
        if tool == "listProductSpecification":
            return "GET", PRODUCT_SPECIFICATION_PATH, None
        if tool == "getProductSpecification":
            return "GET", f"{PRODUCT_SPECIFICATION_PATH}/{spec_id}", None
        if tool == "updateProductSpecification":
            patch = {str(key): value for key, value in arguments.items() if key != "id"}
            return "PATCH", f"{PRODUCT_SPECIFICATION_PATH}/{spec_id}", patch
        return "UNKNOWN", "", None

    def _handle(
        self,
        tool: str,
        arguments: Mapping[str, Any],
        headers: Mapping[str, str],
    ) -> ComponentResponse:
        if tool == "listProductSpecification":
            return self._list(arguments, headers)
        if tool == "getProductSpecification":
            return self._get(arguments, headers)
        if tool == "updateProductSpecification":
            return self._update(arguments, headers)
        return tmf_error(404, "NotFound", f"unknown tool '{tool}'")

    def _list(
        self, arguments: Mapping[str, Any], headers: Mapping[str, str]
    ) -> ComponentResponse:
        raw_offset = arguments.get("offset", 0)
        if not _is_int(raw_offset) or raw_offset < 0:
            return _invalid("offset", "must be an integer >= 0")
        offset = int(raw_offset)
        raw_limit = arguments.get("limit", DEFAULT_LIMIT)
        if not _is_int(raw_limit) or not 1 <= raw_limit <= MAX_LIMIT:
            return _invalid("limit", "must be an integer between 1 and 1000")
        limit = int(raw_limit)

        status_filter = arguments.get("lifecycleStatus")
        if "lifecycleStatus" in arguments and (
            not isinstance(status_filter, str)
            or status_filter not in LIFECYCLE_STATUSES
        ):
            return _invalid(
                "lifecycleStatus", "must be one of draft, test, active, retired"
            )
        environment_filter = arguments.get("environment")
        if "environment" in arguments and (
            not isinstance(environment_filter, str)
            or environment_filter not in ENVIRONMENTS
        ):
            return _invalid("environment", "must be one of dev, test, prod")
        name_filter = arguments.get("name")
        if "name" in arguments and (
            not isinstance(name_filter, str) or not name_filter.strip()
        ):
            return _invalid("name", "must be a non-empty string")
        archetype_filter = arguments.get("archetype")
        if "archetype" in arguments and (
            not isinstance(archetype_filter, str) or not archetype_filter.strip()
        ):
            return _invalid("archetype", "must be a non-empty string")

        selected_fields: set[str] | None = None
        fields_arg = arguments.get("fields")
        if "fields" in arguments:
            if not isinstance(fields_arg, str) or not fields_arg.strip():
                return _invalid("fields", "must be a non-empty attribute selection")
            selected_fields = set(ALWAYS_INCLUDED_ATTRIBUTES) | {
                part.strip() for part in fields_arg.split(",") if part.strip()
            }
            for attribute in sorted(selected_fields):
                if attribute not in SPECIFICATION_ATTRIBUTES:
                    return tmf_error(
                        400,
                        "InvalidInput",
                        f"Unknown field '{attribute}' is not allowed",
                    )

        items = [
            copy.deepcopy(spec) for _, spec in sorted(self._specifications.items())
        ]
        if "lifecycleStatus" in arguments:
            items = [
                item for item in items if item.get("lifecycleStatus") == status_filter
            ]
        if "environment" in arguments:
            items = [
                item for item in items if item.get("environment") == environment_filter
            ]
        if "name" in arguments:
            items = [item for item in items if item.get("name") == name_filter]
        if "archetype" in arguments:
            items = [
                item for item in items if item.get("archetype") == archetype_filter
            ]
        page = items[offset : offset + limit]
        if selected_fields is not None:
            page = [
                {key: value for key, value in item.items() if key in selected_fields}
                for item in page
            ]
        return ComponentResponse(
            status=200, body=page, headers=_echo_correlation(headers)
        )

    def _get(
        self, arguments: Mapping[str, Any], headers: Mapping[str, str]
    ) -> ComponentResponse:
        raw_id = arguments.get("id")
        if not isinstance(raw_id, str) or not raw_id.strip():
            return _invalid("id", "a product specification id is required")
        spec = self._specifications.get(raw_id)
        if spec is None:
            return tmf_error(
                404, "NotFound", f"unknown product specification '{raw_id}'"
            )
        selected_fields: set[str] | None = None
        fields_arg = arguments.get("fields")
        if "fields" in arguments:
            if not isinstance(fields_arg, str) or not fields_arg.strip():
                return _invalid("fields", "must be a non-empty attribute selection")
            selected_fields = set(ALWAYS_INCLUDED_ATTRIBUTES) | {
                part.strip() for part in fields_arg.split(",") if part.strip()
            }
            for attribute in sorted(selected_fields):
                if attribute not in SPECIFICATION_ATTRIBUTES:
                    return tmf_error(
                        400,
                        "InvalidInput",
                        f"Unknown field '{attribute}' is not allowed",
                    )
        body = copy.deepcopy(spec)
        if selected_fields is not None:
            body = {key: value for key, value in body.items() if key in selected_fields}
        return ComponentResponse(
            status=200, body=body, headers=_echo_correlation(headers)
        )

    def _update(
        self, arguments: Mapping[str, Any], headers: Mapping[str, str]
    ) -> ComponentResponse:
        raw_id = arguments.get("id")
        if not isinstance(raw_id, str) or not raw_id.strip():
            return _invalid("id", "a product specification id is required")
        spec = self._specifications.get(raw_id)
        if spec is None:
            return tmf_error(
                404, "NotFound", f"unknown product specification '{raw_id}'"
            )

        patch = {str(key): value for key, value in arguments.items() if key != "id"}
        if not patch:
            return _invalid("body", "a merge-patch body is required")
        for key in sorted(patch):
            if key not in MUTABLE_FIELDS:
                return tmf_error(
                    400, "InvalidInput", f"Unknown field '{key}' is not allowed"
                )
            if patch[key] is None:
                return _invalid(key, "null is not allowed in a merge-patch")

        status_value: str | None = None
        if "lifecycleStatus" in patch:
            raw_status = patch["lifecycleStatus"]
            if not isinstance(raw_status, str) or raw_status not in LIFECYCLE_STATUSES:
                return _invalid(
                    "lifecycleStatus", "must be one of draft, test, active, retired"
                )
            status_value = raw_status

        raw_current = spec.get("lifecycleStatus")
        current_status = raw_current if isinstance(raw_current, str) else ""
        content_changes = {
            key: copy.deepcopy(value)
            for key, value in patch.items()
            if key in CONTENT_FIELDS
        }
        if content_changes and current_status not in {"draft", "test"}:
            first = min(content_changes)
            return tmf_error(
                409,
                "StateConflict",
                f"Invalid value for '{first}': active versions are immutable",
            )
        if status_value is not None and (
            status_value == current_status
            or LIFECYCLE_TRANSITIONS.get(current_status) != status_value
        ):
            return tmf_error(
                409,
                "StateConflict",
                f"Invalid value for 'lifecycleStatus': transition from "
                f"'{current_status}' to '{status_value}' is not allowed",
            )

        if content_changes:
            spec.update(content_changes)
            self.updates.append(
                {"id": raw_id, "changes": copy.deepcopy(content_changes)}
            )
        if status_value is not None and status_value != current_status:
            spec["lifecycleStatus"] = status_value
            correlation_id = _header_value(headers, "X-Correlation-Id")
            self.state_transitions.append(
                {
                    "id": raw_id,
                    "field": "lifecycleStatus",
                    "from": current_status,
                    "to": status_value,
                    "correlationId": correlation_id,
                }
            )
            self.events.append(
                {
                    "eventId": f"evt-{len(self.events) + 1:04d}",
                    "type": "ProductSpecificationStateChangeEvent",
                    "source": "product-catalog",
                    "subject": raw_id,
                    "correlationId": correlation_id,
                    "data": {
                        "id": raw_id,
                        "previousLifecycleStatus": current_status,
                        "lifecycleStatus": status_value,
                    },
                }
            )
        return ComponentResponse(
            status=200, body=copy.deepcopy(spec), headers=_echo_correlation(headers)
        )


class FakeNotifications(_ScriptedMixin):
    """In-process notifications API double (owner-scoped by token subject).

    The read is scoped to the caller token's ``sub`` only: there is no
    recipient parameter and an undeclared ``recipientUserId``/``user`` argument
    is ignored. State is never changed by a read.
    """

    def __init__(
        self,
        *,
        notifications: Mapping[str, Sequence[Mapping[str, Any]]] | None = None,
    ) -> None:
        seed = notifications if notifications is not None else DEFAULT_NOTIFICATIONS
        self._rows: dict[str, list[dict[str, Any]]] = {
            str(recipient): [copy.deepcopy(dict(row)) for row in rows]
            for recipient, rows in seed.items()
        }
        self._lock = threading.RLock()
        self._init_scripted()
        self.requests: list[RecordedRequest] = []

    def snapshot(self) -> dict[str, list[dict[str, Any]]]:
        """A deep copy of every recipient's rows (state and read flags)."""
        with self._lock:
            return {
                recipient: [copy.deepcopy(row) for row in rows]
                for recipient, rows in self._rows.items()
            }

    def call(
        self,
        tool: str,
        arguments: Mapping[str, Any],
        headers: Mapping[str, str],
    ) -> ComponentResponse:
        """Handle one gateway tool call as the notifications API would."""
        header_map = {str(key): str(value) for key, value in headers.items()}
        request = RecordedRequest(
            component="notifications",
            tool=tool,
            method="GET" if tool == "list_my_notifications" else "UNKNOWN",
            path=NOTIFICATION_PATH if tool == "list_my_notifications" else "",
            headers=header_map,
            arguments=dict(arguments),
            body=None,
        )
        with self._lock:
            self.requests.append(request)
            scripted = self._pop_scripted(tool)
            if isinstance(scripted, ComponentResponse):
                return scripted
            if isinstance(scripted, BaseException) and not isinstance(
                scripted, TransportTimeout
            ):
                raise scripted
            response = self._handle(tool, arguments, header_map)
            if isinstance(scripted, TransportTimeout):
                raise TransportTimeout()
            return response

    def _handle(
        self,
        tool: str,
        arguments: Mapping[str, Any],
        headers: Mapping[str, str],
    ) -> ComponentResponse:
        subject = _caller_subject(headers)
        if subject is None:
            return tmf_error(401, "Unauthorized", "a valid caller token is required")
        if tool != "list_my_notifications":
            return tmf_error(404, "NotFound", f"unknown tool '{tool}'")

        unread_filter: bool | None = None
        if "unread" in arguments:
            raw_unread = arguments["unread"]
            if not isinstance(raw_unread, bool):
                return _invalid("unread", "must be a boolean")
            unread_filter = raw_unread
        raw_limit = arguments.get("limit", DEFAULT_LIMIT)
        if not _is_int(raw_limit) or not 1 <= raw_limit <= MAX_LIMIT:
            return _invalid("limit", "must be an integer between 1 and 1000")
        limit = int(raw_limit)
        raw_offset = arguments.get("offset", 0)
        if not _is_int(raw_offset) or raw_offset < 0:
            return _invalid("offset", "must be an integer >= 0")
        offset = int(raw_offset)

        category_filter: str | None = None
        if "category" in arguments:
            raw_category = arguments["category"]
            if (
                not isinstance(raw_category, str)
                or raw_category not in NOTIFICATION_CATEGORIES
            ):
                return _invalid("category", "must be a known notification category")
            category_filter = raw_category
        order_filter: str | None = None
        if "orderId" in arguments:
            raw_order = arguments["orderId"]
            if not isinstance(raw_order, str) or not raw_order.strip():
                return _invalid("orderId", "must be a non-empty string")
            order_filter = raw_order

        rows = [copy.deepcopy(row) for row in self._rows.get(subject, [])]
        if unread_filter is True:
            rows = [row for row in rows if row.get("state") == "unread"]
        if category_filter is not None:
            rows = [row for row in rows if row.get("category") == category_filter]
        if order_filter is not None:
            rows = [row for row in rows if row.get("orderId") == order_filter]
        rows.sort(key=lambda row: str(row.get("createdDate", "")), reverse=True)
        page = rows[offset : offset + limit]
        return ComponentResponse(
            status=200, body=page, headers=_echo_correlation(headers)
        )

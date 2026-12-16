"""Events: transactional outbox, CloudEvents 1.0 envelope, Publisher protocol.

The library owns the envelope, the transactional write and a ``Publisher``
protocol; the bus (EventBridge), hub/listener, sweeper and DLQ redrive belong
to ``add-event-hub`` (change 4). Envelope contract (fixed here, formalized as
AsyncAPI channels in change 4):

- CloudEvents 1.0; ``type = galaxy.<component>.<TmfEventType>``;
  ``source = urn:galaxy:<component>``; ``subject`` = affected resource id;
  extensions ``correlationid`` and ``orderid`` (``orderid`` omitted when None);
- payload carries ``eventId``, ``eventTime``, ``eventType``, ``correlationId``;
- envelope ``id`` == payload ``eventId`` (one id, so consumers dedupe on it).

The outbox row is inserted **inside the caller's transaction** (same
connection), so the state change and the event row commit atomically or not at
all. ``assert_no_secrets`` runs **before** any row is written (fail-closed).
"""

from __future__ import annotations

import json
import os
import re
import urllib.error
import urllib.request
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Protocol, runtime_checkable

from cloudevents.v1.sdk.event import v1 as _ce_v1

from galaxy_common.db import Executor, insert_into
from galaxy_common.secrets import assert_no_secrets

__all__ = [
    "OUTBOX_DDL",
    "EventSpec",
    "HubPublishError",
    "HubPublisher",
    "OutboxRow",
    "OutboxWriter",
    "Publisher",
    "build_envelope",
    "envelope_identifier_values",
    "tmf_event_payload",
]

#: Table names are interpolated into SQL (identifiers cannot be parameterized),
#: so they are validated against this regex and are never user input (T-3).
_TABLE_NAME_RE = re.compile(r"^[a-z_][a-z0-9_]*$")

#: The outbox DDL, one statement per migration file (DSQL rule 9), applied by
#: ``galaxy_common.db.migrate``. jsonb payload is never indexed; ``published_at``
#: stays NULL until the change-4 sweeper/publisher marks it.
OUTBOX_DDL: tuple[str, ...] = (
    """CREATE TABLE IF NOT EXISTS outbox (
    id           uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    aggregate_id text NOT NULL,
    event_type   text NOT NULL,
    payload      jsonb NOT NULL,
    created_at   timestamptz NOT NULL DEFAULT now(),
    published_at timestamptz
);""",
    "CREATE INDEX ASYNC outbox_published_at_idx ON outbox (published_at);",
)


@dataclass(frozen=True)
class EventSpec:
    """What to publish: the component, TMF event type, subject and body."""

    component: str  # e.g. "product-ordering"
    event_type: str  # TMF event name, e.g. "ProductOrderStateChangeEvent"
    subject: str  # affected resource id
    event: dict[str, Any]  # TMF event payload body: {"<resourceName>": {...}}
    order_id: str | None = None


def tmf_event_payload(spec: EventSpec, *, correlation_id: str) -> dict[str, Any]:
    """Build the TMF event payload (``eventId``/``eventTime``/``eventType``/
    ``correlationId``/``event``). ``uuid4`` and ``now()`` are generated here,
    inside the request path."""
    return {
        "eventId": str(uuid.uuid4()),
        "eventTime": datetime.now(UTC).isoformat(),
        "eventType": spec.event_type,
        "correlationId": correlation_id,
        "event": spec.event,
    }


def build_envelope(
    spec: EventSpec,
    *,
    correlation_id: str,
    extensions: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Build the CloudEvents 1.0 JSON envelope (via the cloudevents SDK).

    ``id`` == payload ``eventId`` (one id, so consumers dedupe on it). The
    ``orderid`` extension is omitted when ``spec.order_id`` is None.

    ``extensions`` (add-appointment-flowback, D3) carries component-defined
    envelope extensions — the hub's ``systemid`` / ``externalid`` — merged
    **under** the platform-controlled keys (``correlationid`` / ``orderid``
    always win; a caller can never override them). The event-hub publish
    boundary validates the required extensions and passes the rest through
    verbatim (whole-envelope ``PutEvents``).
    """
    payload = tmf_event_payload(spec, correlation_id=correlation_id)
    # The cloudevents SDK ships py.typed but its Event API is only partially
    # annotated; the constructor call and the marshaller return are bridged here.
    event = _ce_v1.Event()  # type: ignore[no-untyped-call]
    event.SetEventID(str(payload["eventId"]))
    event.SetSource(f"urn:galaxy:{spec.component}")
    event.SetEventType(f"galaxy.{spec.component}.{spec.event_type}")
    event.SetSubject(spec.subject)
    event.SetContentType("application/json")
    extensions_map: dict[str, str] = {"correlationid": correlation_id}
    if spec.order_id is not None:
        extensions_map["orderid"] = spec.order_id
    for key, value in (extensions or {}).items():
        extensions_map.setdefault(key, value)
    event.SetExtensions(extensions_map)
    event.SetData(payload)
    marshalled: str = event.MarshalJSON(None)
    envelope: dict[str, Any] = json.loads(marshalled)
    return envelope


def envelope_identifier_values(envelope: dict[str, Any]) -> frozenset[str]:
    """The controlled catalog identifiers inside an event envelope.

    These values are platform-controlled naming (the event ``type``, the
    component ``source``, the resource ``subject`` and the TMF event-type
    name in ``data.eventType``) — they may legitimately be long
    base64-alphabet runs (a 40-character TMF event name, for example). They
    are the exact values the bare-40-char token pattern must NOT reject
    (board ruling m-0030/m-0031); every other secret pattern still applies
    to the full envelope.
    """
    values: set[str] = set()
    for key in ("type", "source", "subject"):
        value = envelope.get(key)
        if isinstance(value, str) and value:
            values.add(value)
    data = envelope.get("data")
    if isinstance(data, dict):
        event_type = data.get("eventType")
        if isinstance(event_type, str) and event_type:
            values.add(event_type)
    return frozenset(values)


@dataclass(frozen=True)
class OutboxRow:
    """A written outbox row: its id (== envelope ``eventId``) and envelope."""

    id: str
    envelope: dict[str, Any]


class Publisher(Protocol):
    """Publishes an envelope to the bus (EventBridge impl arrives in change 4)."""

    def publish(self, envelope: dict[str, Any]) -> None: ...


@runtime_checkable
class HttpTransport(Protocol):
    """The HTTP surface :class:`HubPublisher` uses (injectable for tests)."""

    def post(
        self, *, url: str, body: str, headers: dict[str, str]
    ) -> tuple[int, str]: ...


class _UrllibTransport:
    """The default transport: ``urllib.request`` (no new dependency)."""

    def __init__(self, timeout_s: float = 10.0) -> None:
        self._timeout_s = timeout_s

    def post(self, *, url: str, body: str, headers: dict[str, str]) -> tuple[int, str]:
        request = urllib.request.Request(
            url, data=body.encode("utf-8"), headers=headers, method="POST"
        )
        try:
            with urllib.request.urlopen(request, timeout=self._timeout_s) as response:
                return int(response.status), response.read().decode("utf-8")
        except urllib.error.HTTPError as exc:
            # The hub's error body is a TMF Error — read it (the message is
            # surfaced to the publisher; it never carries exception text).
            raw = exc.read().decode("utf-8", errors="replace")
            return int(exc.code), raw


class HubPublishError(Exception):
    """The hub rejected or failed a publish; carries the hub's message.

    On ``400 InvalidEnvelope`` the message is the hub's rejection (it names
    the missing/inconsistent field) — the outbox row stays unpublished and
    the sweeper retries; a permanently malformed row is quarantined after 5
    attempts (threat-model TM-06).
    """

    def __init__(self, status: int, message: str) -> None:
        self.status = status
        self.hub_message = message
        super().__init__(f"hub publish failed (HTTP {status}): {message}")


def _hub_error_message(status: int, raw: str) -> str:
    """Extract the hub's TMF ``Error.message`` from a failure response."""
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return raw[:200] if raw else f"HTTP {status}"
    if isinstance(parsed, dict):
        message = parsed.get("message")
        if isinstance(message, str) and message:
            return message[:500]
        reason = parsed.get("reason")
        if isinstance(reason, str) and reason:
            return reason[:500]
    return f"HTTP {status}"


class HubPublisher:
    """The :class:`Publisher` implementation backed by the hub publish API.

    ``POST {GALAXY_HUB_PUBLISH_URL}`` with the envelope as the body and a
    bearer token from the injected token provider (the demo publisher
    supplies the M2M client-credentials fetch; components inject whatever
    token source they use). The hub validates the envelope at the boundary
    (ADR-0001) and only then performs ``PutEvents``; a ``400 InvalidEnvelope``
    raises :class:`HubPublishError` with the hub's message.
    """

    def __init__(
        self,
        *,
        token_provider: Callable[[], str],
        url: str | None = None,
        transport: HttpTransport | None = None,
    ) -> None:
        self._token_provider = token_provider
        self._url = (
            url if url is not None else os.environ.get("GALAXY_HUB_PUBLISH_URL", "")
        )
        self._transport: HttpTransport = (
            transport if transport is not None else _UrllibTransport()
        )

    def publish(self, envelope: dict[str, Any]) -> None:
        if not self._url:
            raise HubPublishError(0, "GALAXY_HUB_PUBLISH_URL is not configured")
        token = self._token_provider()
        status, raw = self._transport.post(
            url=self._url,
            body=json.dumps(envelope),
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {token}",
            },
        )
        if 200 <= status < 300:
            return
        raise HubPublishError(status, _hub_error_message(status, raw))


class OutboxWriter:
    """Inserts outbox rows inside the caller's transaction (same connection).

    The state change and the event row commit atomically or not at all. The
    payload guard runs **before** any row is written (fail-closed): a payload
    that looks like it carries a secret raises ``SecretLeakError`` and is never
    stored nor published.
    """

    def __init__(self, table: str = "outbox") -> None:
        if not _TABLE_NAME_RE.match(table):
            raise ValueError(f"invalid outbox table name: {table!r}")
        self._table = table

    def write(
        self,
        conn: Executor,
        spec: EventSpec,
        *,
        correlation_id: str,
        extensions: dict[str, str] | None = None,
    ) -> OutboxRow:
        """Build, guard and insert the outbox row; return the row + envelope.

        The row ``id`` is the envelope ``eventId`` (one source of truth for the
        id, so the future sweeper and consumers dedupe on the same value).
        ``extensions`` (add-appointment-flowback, D3) carries component-defined
        envelope extensions (the hub's ``systemid`` / ``externalid``) — merged
        under the platform-controlled keys by :func:`build_envelope`.
        """
        envelope = build_envelope(
            spec, correlation_id=correlation_id, extensions=extensions
        )
        # Fail-closed: guard the FULL envelope — not just the ``data`` payload —
        # before any row is written (T-4 / I-4 / SEC-01). The caller-derived
        # ``orderid`` extension and every other envelope field are stored and
        # published verbatim, so a secret-shaped value placed only in an
        # extension must also be rejected. The controlled catalog identifiers
        # (type/source/subject/eventType) are exempt from the bare-40-char
        # token pattern only (board ruling m-0030/m-0031); all other patterns
        # still apply.
        assert_no_secrets(
            envelope,
            context="event envelope",
            skip_bare_token_for=envelope_identifier_values(envelope),
        )
        row_id = str(envelope["id"])
        # Identifiers cannot be parameterized; the table name is validated in
        # __init__ and is never user input (T-3). Values are parameterized.
        # The statement is composed through the validated helper (ADR-0033);
        # the generated text is byte-identical to the legacy f-string form
        # (pinned by a golden in test_common_events.py).
        conn.execute(
            insert_into(self._table, ("id", "aggregate_id", "event_type", "payload")),
            (row_id, spec.subject, spec.event_type, json.dumps(envelope)),
        )
        return OutboxRow(id=row_id, envelope=envelope)

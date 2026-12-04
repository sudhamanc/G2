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
import re
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Protocol

from cloudevents.v1.sdk.event import v1 as _ce_v1

from galaxy_common.db import Executor
from galaxy_common.secrets import assert_no_secrets

__all__ = [
    "OUTBOX_DDL",
    "EventSpec",
    "OutboxRow",
    "OutboxWriter",
    "Publisher",
    "build_envelope",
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


def build_envelope(spec: EventSpec, *, correlation_id: str) -> dict[str, Any]:
    """Build the CloudEvents 1.0 JSON envelope (via the cloudevents SDK).

    ``id`` == payload ``eventId`` (one id, so consumers dedupe on it). The
    ``orderid`` extension is omitted when ``spec.order_id`` is None.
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
    extensions: dict[str, str] = {"correlationid": correlation_id}
    if spec.order_id is not None:
        extensions["orderid"] = spec.order_id
    event.SetExtensions(extensions)
    event.SetData(payload)
    marshalled: str = event.MarshalJSON(None)
    envelope: dict[str, Any] = json.loads(marshalled)
    return envelope


@dataclass(frozen=True)
class OutboxRow:
    """A written outbox row: its id (== envelope ``eventId``) and envelope."""

    id: str
    envelope: dict[str, Any]


class Publisher(Protocol):
    """Publishes an envelope to the bus (EventBridge impl arrives in change 4)."""

    def publish(self, envelope: dict[str, Any]) -> None: ...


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
        self, conn: Executor, spec: EventSpec, *, correlation_id: str
    ) -> OutboxRow:
        """Build, guard and insert the outbox row; return the row + envelope.

        The row ``id`` is the envelope ``eventId`` (one source of truth for the
        id, so the future sweeper and consumers dedupe on the same value).
        """
        envelope = build_envelope(spec, correlation_id=correlation_id)
        # Fail-closed: guard the FULL envelope — not just the ``data`` payload —
        # before any row is written (T-4 / I-4 / SEC-01). The caller-derived
        # ``orderid`` extension and every other envelope field are stored and
        # published verbatim, so a secret-shaped value placed only in an
        # extension must also be rejected.
        assert_no_secrets(envelope, context="event envelope")
        row_id = str(envelope["id"])
        # Identifiers cannot be parameterized; the table name is validated in
        # __init__ and is never user input (T-3). Values are parameterized.
        conn.execute(
            f"INSERT INTO {self._table} (id, aggregate_id, event_type, payload) "
            "VALUES (%s, %s, %s, %s)",
            (row_id, spec.subject, spec.event_type, json.dumps(envelope)),
        )
        return OutboxRow(id=row_id, envelope=envelope)

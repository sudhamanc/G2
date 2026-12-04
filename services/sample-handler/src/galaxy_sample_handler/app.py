"""Sample handler — executable documentation of the galaxy_common conventions.

**Test-only scaffolding, not a deployed feature.** It demonstrates, end to end,
the conventions every component inherits: correlation-aware logging, TMF-shaped
errors, the transactional outbox, and idempotent duplicate handling. All
external edges (DSQL, DynamoDB, the publisher) are faked/moto'd in its tests,
so they run anywhere with no AWS.

The command: ``POST /sample-orders`` with body ``{"externalId", "name"}``.
One ``db.transaction()`` inserts the ``sample_order`` (state ``accepted``) and
writes its outbox row atomically; after commit the envelope is published.
"""

from __future__ import annotations

import os
import uuid
from typing import Any

from galaxy_common import (
    EventSpec,
    IdempotencySpec,
    OutboxRow,
    OutboxWriter,
    Publisher,
    TmfApiError,
    TmfErrorKind,
    TmfRequest,
    TmfResource,
    TmfResponse,
    db,
    get_correlation,
    tmf_handler,
)
from galaxy_common.testing import InMemoryPublisher  # test-only (TM-05)
from pydantic import BaseModel, ValidationError

__all__ = [
    "SampleOrderRequest",
    "build_handler",
    "create_sample_order",
    "handler",
]


class SampleOrderRequest(BaseModel):
    """The sample command's own input model (invalid body → 400)."""

    externalId: str
    name: str


# Injectable edges (tests replace these; no AWS needed).
_provider: db.ConnectionProvider | None = None
_publisher: Publisher = InMemoryPublisher()


def create_sample_order(request: TmfRequest) -> TmfResponse:
    """The thin business function the handler factory wraps.

    Failing branches (design: Handlers table):
    - ``SAMPLE_FORCE_BOOM=true`` env or a ``boom`` flag in the body → an unmapped
      exception → contained 500;
    - invalid body → 400 ``InvalidInput``;
    - duplicate ``externalId`` under a different key → the unique-index backstop
      (psycopg ``UniqueViolation``) → mapped to 409 ``AlreadyProcessed``.
    """
    # (c) forced-boom test hook — an unmapped exception, contained as a 500.
    if os.environ.get("SAMPLE_FORCE_BOOM") == "true" or (request.json or {}).get(
        "boom"
    ):
        raise RuntimeError("SAMPLE_FORCE_BOOM triggered")

    # (a) validate the body with this handler's own Pydantic model.
    try:
        body = SampleOrderRequest.model_validate(request.json)
    except ValidationError as exc:
        raise TmfApiError(TmfErrorKind.VALIDATION, reason="InvalidInput") from exc

    correlation = get_correlation()
    correlation_id = correlation.correlation_id if correlation else str(uuid.uuid4())
    new_id = str(uuid.uuid4())

    def work(conn: db.Executor) -> OutboxRow:
        # State change + outbox row in ONE transaction (atomic commit).
        conn.execute(
            "INSERT INTO sample_order (id, external_id, name, state) VALUES (%s, %s, %s, %s)",
            (new_id, body.externalId, body.name, "accepted"),
        )
        writer = OutboxWriter()
        return writer.write(
            conn,
            EventSpec(
                component="sample",
                event_type="SampleOrderCreateEvent",
                subject=new_id,
                order_id=body.externalId,
                event={
                    "sampleOrder": {
                        "id": new_id,
                        "externalId": body.externalId,
                        "state": "accepted",
                    }
                },
            ),
            correlation_id=correlation_id,
        )

    row = db.transaction(work, provider=_provider)
    _publisher.publish(row.envelope)

    # model_validate keeps this mypy-strict-clean: the TMF ``@type`` alias is
    # supplied as a dict key (the ``type=`` kwarg form is a pydantic/mypy quirk).
    resource = TmfResource.model_validate(
        {"id": new_id, "href": f"/sample-orders/{new_id}", "@type": "SampleOrder"}
    )
    return TmfResponse(201, resource)


def build_handler() -> Any:
    """Build the idempotent ``POST /sample-orders`` handler.

    The natural key is ``externalId``; the ``Idempotency-Key`` header takes
    precedence when present.

    ``exempt=True``: this is the convention demo (test-only, not a deployed
    protected endpoint), so it carries the explicit public-handler marker
    required by ``tmf_handler``'s required-by-default auth (TM-02). A real
    component handler passes ``auth=AuthConfig(...)`` instead.
    """
    return tmf_handler(
        create_sample_order,
        idempotency=IdempotencySpec(
            natural_key=lambda r: (r.json or {}).get("externalId")
        ),
        handler_name="sample-orders",
        exempt=True,
    )


# The Lambda entrypoint. Requires IDEMPOTENCY_TABLE_NAME in the environment
# (set by the test conftest / a real deployment).
handler = build_handler()

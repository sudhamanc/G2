"""Hub-boundary publish: envelope validation rules 0–6 + ``publish_envelope()``.

The single write path to the bus (ADR-0001), shared by the HTTP publish
handler and the outbox sweeper. Validation runs **before** ``PutEvents``; a
violation is a TMF-shaped ``400 InvalidEnvelope`` whose message names the
missing/inconsistent field, and the event is never put (design › Publish
path).

Validation rules (each violation names its field):

0. **Size bounds** (TM-05): the raw request body ≤ 250 KB (under the
   PutEvents 256 KB entry limit); ``subject`` ≤ 512 characters.
1. JSON object; ``specversion == "1.0"``; ``id`` is a UUID; ``source``
   matches ``^urn:galaxy:[a-z0-9-]+$``; ``type`` matches
   ``^galaxy\\.[a-z0-9-]+\\.[A-Za-z][A-Za-z0-9]*Event$``; ``subject``
   non-empty; ``datacontenttype == "application/json"``; ``data`` present.
2. ``data`` carries ``eventId`` (UUID), ``eventTime`` (date-time),
   ``eventType``, ``correlationId``, ``event`` (object).
3. Extension ``correlationid`` present and non-empty — required on **every**
   envelope.
4. Extension ``orderid`` present and non-empty — required **only on
   order-scoped events**: the TMF event name (last segment of ``type``)
   contains ``Order`` (board ruling m-0025). Non-order events omit it and
   are accepted.
5. Consistency: the component in ``type`` equals the component in ``source``;
   ``data.eventId == id``; ``data.correlationId == correlationid``.
6. **Boundary secrets guard** (TM-03): ``galaxy_common.secrets.
   assert_no_secrets(envelope)`` on the full envelope before ``PutEvents`` —
   the publisher-side guard in ``OutboxWriter.write`` does not protect a
   direct ``POST /publish`` caller. The rejection message never echoes the
   offending value.

**Caller↔component binding (D10 / TM-01).** Before validation, the handler
extracts the claimed component from ``source`` (best-effort) and calls
``authorize(action="publishEvent", resource="EventEnvelope",
extra_context={"sourceComponent": …})``; the Cedar policy denies any client
not bound to that component → 403. An absent/invalid source fails closed →
403 (the Cedar condition cannot match). Ordering: parse → extract →
authorize → validate → ``PutEvents``.
"""

from __future__ import annotations

import json
import re
import uuid
from datetime import datetime
from typing import Any, NoReturn

from botocore.exceptions import ClientError
from galaxy_common import (
    IdempotencySpec,
    TmfApiError,
    TmfErrorKind,
    TmfRequest,
    TmfResponse,
    tmf_handler,
)
from galaxy_common.events import envelope_identifier_values
from galaxy_common.policy import authorize
from galaxy_common.secrets import SecretLeakError, assert_no_secrets

from event_hub import config, deps

__all__ = [
    "MAX_BODY_BYTES",
    "MAX_SUBJECT_LENGTH",
    "extract_source_component",
    "handler",
    "publish_business",
    "publish_envelope",
    "validate_envelope",
]

#: Rule 0 (TM-05): the raw request body bound — under the PutEvents 256 KB
#: entry limit, leaving room for the EventBridge wrapper.
MAX_BODY_BYTES = 250 * 1024

#: Rule 0 (TM-05): the ``subject`` bound (contract: maxLength 512).
MAX_SUBJECT_LENGTH = 512

#: The envelope field patterns (identical to both contracts).
SOURCE_RE = re.compile(r"^urn:galaxy:[a-z0-9-]+$")
TYPE_RE = re.compile(r"^galaxy\.[a-z0-9-]+\.[A-Za-z][A-Za-z0-9]*Event$")

#: boto3 PutEvents parameter-validation rejection codes. The EventBridge
#: service model declares no modeled errors for PutEvents (verified against
#: the bundled botocore data at build time — the codes are runtime codes);
#: the design pins these two. A client error must not surface as a contained
#: 500 (TM-05); throttle/timeout codes keep the delivered 503 mapping.
_PUTEVENTS_REJECTION_CODES = frozenset(
    {"InvalidParameterException", "ValidationException"}
)


def _reject(message: str) -> NoReturn:
    """Raise the hub-boundary rejection naming the offending field."""
    raise TmfApiError(
        TmfErrorKind.VALIDATION, reason="InvalidEnvelope", message=message
    )


def _is_uuid(value: Any) -> bool:
    if not isinstance(value, str):
        return False
    try:
        uuid.UUID(value)
    except ValueError:
        return False
    return True


def _nonempty_str(value: Any) -> bool:
    return isinstance(value, str) and value != ""


def extract_source_component(envelope: dict[str, Any]) -> str | None:
    """Best-effort extraction of the claimed component from ``source``.

    Returns the component part of ``urn:galaxy:<component>`` when ``source``
    matches the envelope pattern; ``None`` when absent or malformed (the D10
    decision then fails closed — the Cedar condition cannot match).
    """
    source = envelope.get("source")
    if isinstance(source, str) and SOURCE_RE.match(source):
        return source.rsplit(":", 1)[-1]
    return None


def validate_envelope(envelope: dict[str, Any], *, raw_body: str | None = None) -> None:
    """Run validation rules 0–6; raise ``TmfApiError`` naming the field.

    ``raw_body`` is the serialized request body when available (rule 0's
    size bound); the sweeper path (no HTTP body) passes ``None``.
    """
    # Rule 0 — size bounds (TM-05).
    if raw_body is not None and len(raw_body.encode("utf-8")) > MAX_BODY_BYTES:
        _reject("envelope exceeds maximum size")

    # Rule 1 — CloudEvents shape.
    if envelope.get("specversion") != "1.0":
        _reject("invalid field: specversion (expected 1.0)")
    if not _is_uuid(envelope.get("id")):
        _reject("invalid field: id (expected UUID)")
    source = envelope.get("source")
    if not (isinstance(source, str) and SOURCE_RE.match(source)):
        _reject("invalid field: source (expected urn:galaxy:<component>)")
    event_type = envelope.get("type")
    if not (isinstance(event_type, str) and TYPE_RE.match(event_type)):
        _reject("invalid field: type (expected galaxy.<component>.<TmfEventType>)")
    subject = envelope.get("subject")
    if not _nonempty_str(subject):
        _reject("missing required field: subject")
    if len(str(subject)) > MAX_SUBJECT_LENGTH:  # rule 0, subject bound
        _reject("envelope exceeds maximum size: subject")
    if envelope.get("datacontenttype") != "application/json":
        _reject("invalid field: datacontenttype (expected application/json)")
    data = envelope.get("data")
    if not isinstance(data, dict):
        _reject("missing required field: data")

    # Rule 2 — the TMF event payload inside ``data``.
    if not _is_uuid(data.get("eventId")):
        _reject("missing required field: data.eventId (expected UUID)")
    event_time = data.get("eventTime")
    if not (isinstance(event_time, str) and _parses_datetime(event_time)):
        _reject("invalid field: data.eventTime (expected date-time)")
    if not _nonempty_str(data.get("eventType")):
        _reject("missing required field: data.eventType")
    if not _nonempty_str(data.get("correlationId")):
        _reject("missing required field: data.correlationId")
    if not isinstance(data.get("event"), dict):
        _reject("missing required field: data.event (expected object)")

    # Rule 3 — correlationid required on every envelope.
    if not _nonempty_str(envelope.get("correlationid")):
        _reject("missing required extension: correlationid")

    # Rule 4 — orderid required only on order-scoped events (type-name
    # heuristic, board ruling m-0025): the TMF event name (last segment of
    # ``type``) contains ``Order``.
    tmf_event_name = str(event_type).rsplit(".", 1)[-1]
    if "Order" in tmf_event_name and not _nonempty_str(envelope.get("orderid")):
        _reject("missing required extension: orderid (order-scoped event)")

    # Rule 5 — consistency.
    type_component = str(event_type).split(".")[1]
    source_component = str(source).rsplit(":", 1)[-1]
    if type_component != source_component:
        _reject("inconsistent field: type/source component mismatch")
    if data.get("eventId") != envelope.get("id"):
        _reject("inconsistent field: data.eventId (must equal id)")
    if data.get("correlationId") != envelope.get("correlationid"):
        _reject("inconsistent field: data.correlationId (must equal correlationid)")

    # Rule 6 — boundary secrets guard (TM-03). The delivered SecretLeakError
    # message never echoes the offending value; the rejection below is the
    # fixed message from the design (no value, no payload detail). The
    # controlled catalog identifiers (type/source/subject/eventType) are
    # exempt from the bare-40-char token pattern only (board ruling
    # m-0030/m-0031); every other pattern still applies.
    try:
        assert_no_secrets(
            envelope,
            context="event envelope",
            skip_bare_token_for=envelope_identifier_values(envelope),
        )
    except SecretLeakError:
        # Fixed message from the design — never the offending value.
        _reject("secret-shaped value detected in event envelope")


def _parses_datetime(value: str) -> bool:
    try:
        datetime.fromisoformat(value)
    except ValueError:
        return False
    return True


def publish_envelope(envelope: dict[str, Any], *, events: Any, bus_name: str) -> None:
    """``PutEvents`` the envelope on the bus (the shared write path).

    Mapping (design › Publish path): ``EventBusName`` = the bus; ``Source`` =
    ``envelope.source``; ``DetailType`` = ``envelope.type``; ``Detail`` = the
    **whole envelope** (JSON — extensions and ``data`` ride inside, which is
    what makes ``detail.orderid`` rule matching possible); ``Resources`` =
    ``[envelope.subject]``.

    PutEvents parameter-validation rejections (``InvalidParameterException``
    / ``ValidationException``) map to ``400 InvalidEnvelope`` (``envelope
    rejected by the bus: <code>``); throttle/timeout codes propagate for the
    delivered ``map_exception`` 503 mapping; a failed entry (internal error)
    is a ``503``.
    """
    entry = {
        "EventBusName": bus_name,
        "Source": envelope["source"],
        "DetailType": envelope["type"],
        "Detail": json.dumps(envelope),
        "Resources": [envelope["subject"]],
    }
    try:
        response = events.put_events(entries=[entry])
    except ClientError as exc:
        code = str(exc.response.get("Error", {}).get("Code", ""))
        if code in _PUTEVENTS_REJECTION_CODES:
            raise TmfApiError(
                TmfErrorKind.VALIDATION,
                reason="InvalidEnvelope",
                message=f"envelope rejected by the bus: {code}",
            ) from exc
        raise
    failed = int(response.get("FailedEntryCount", 0) or 0)
    if failed > 0:
        # The entry was accepted syntactically but the bus could not store it
        # (internal failure) — a downstream failure, not a client error.
        raise TmfApiError(TmfErrorKind.DOWNSTREAM_UNAVAILABLE)


def _natural_key(request: TmfRequest) -> str | None:
    """The envelope ``id`` is the publish command's natural key (§8.2)."""
    body = request.json
    if isinstance(body, dict):
        candidate = body.get("id")
        if isinstance(candidate, str) and candidate:
            return candidate
    return None


def publish_business(request: TmfRequest) -> TmfResponse:
    """The publish operation: parse → extract → authorize → validate → put.

    The D10 ordering (design › Publish path): the claimed component is
    extracted **before** validation and passed into the Cedar decision
    context; an absent/invalid source fails closed with 403 (the condition
    cannot match), so an unbound client never reaches validation or
    ``PutEvents``.
    """
    envelope = request.json
    if envelope is None:
        raise TmfApiError(TmfErrorKind.VALIDATION, reason="InvalidInput")

    claimed_component = extract_source_component(envelope)
    if claimed_component is None:
        # Fail closed (TM-01): no bindable component → the Cedar condition
        # cannot match → 403, without a policy call that could not allow.
        raise TmfApiError(TmfErrorKind.AUTHORIZATION)

    authorize(
        action="publishEvent",
        resource="EventEnvelope",
        extra_context={"sourceComponent": claimed_component},
        vp_client=deps.get_vp_client(),
        provider=deps.get_provider(),
    )

    validate_envelope(envelope, raw_body=request.raw_body)
    publish_envelope(
        envelope, events=deps.get_events(), bus_name=config.event_bus_name()
    )
    return TmfResponse(202, {"eventId": envelope["id"], "status": "accepted"})


handler = tmf_handler(
    publish_business,
    idempotency=IdempotencySpec(natural_key=_natural_key, required=False),
    handler_name="publish",
    auth=config.auth_config(),
)

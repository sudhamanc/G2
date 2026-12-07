"""The sync-run handlers (design §4/§6/§7 — task 4.4).

- ``triggerSyncRun`` — the ``triggerReferenceSync`` Cedar gate (**admin
  only**; deny → 403 + audit, **no sync run started**), ``Idempotency-Key``
  **required**, runs the sync routine **synchronously** and returns the
  sync-run record (a failed source returns the **failed record with 200** —
  the failure is recorded in the ledger, not raised as an API error).
- ``listSyncRun`` / ``getSyncRun`` — authentication-only operational records
  with ``trigger``/``status`` filters.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from galaxy_common import (
    IdempotencySpec,
    TmfApiError,
    TmfErrorKind,
    TmfRequest,
    TmfResponse,
    db,
    tmf_handler,
)
from galaxy_common.policy import authorize
from pydantic import BaseModel, ConfigDict, ValidationError

from party_account import deps, domain, reads, repository, sync
from party_account.config import EXTENSION_BASE_PATH, auth_config

__all__ = [
    "SyncRunTrigger",
    "create_sync_run_handler",
    "get_sync_run_handler",
    "list_sync_run_handler",
    "trigger_reference_sync",
    "trigger_sync_run",
]

_TRIGGER_ACTION = "triggerReferenceSync"
_PARTY_REFERENCE_SYNC = "PartyReferenceSync"

#: The ``fields=`` allow-list (contract › SyncRun — every attribute, including
#: the ``counts`` members).
_SYNC_RUN_FIELDS = frozenset(
    {
        "id",
        "href",
        "@type",
        "@baseType",
        "@schemaLocation",
        "trigger",
        "scope",
        "status",
        "reason",
        "counts",
        "correlationId",
        "startedAt",
        "finishedAt",
        "customersUpserted",
        "partyRolesUpserted",
        "accountsUpserted",
        "eventsPublished",
    }
)

#: The contract filter enums.
_TRIGGERS = ("scheduled", "onDemand")
_STATUSES = ("running", "completed", "failed")


class SyncRunTrigger(BaseModel):
    """The payload to trigger an on-demand reference sync (closed — contract ›
    SyncRunTrigger; an unknown key is a 400)."""

    model_config = ConfigDict(extra="forbid")

    scope: str = "all"


def _validation_error(exc: ValidationError) -> TmfApiError:
    errors = exc.errors()
    first: Any = errors[0] if errors else {}
    location = ".".join(str(part) for part in first.get("loc", ()))
    return domain.invalid_input(
        f"{location or 'body'}: {first.get('msg', 'invalid request')}"
    )


def _sync_run_resource(row: dict[str, Any]) -> dict[str, Any]:
    """The ``SyncRun`` resource (contract › SyncRun).

    Optional attributes the record does not carry (``reason`` on a completed
    run, ``correlationId``, ``finishedAt`` on a running one, ``counts`` on a
    run that produced none) are **omitted**, never emitted as ``null``
    (test-1 — the contract declares them non-nullable; the ``counts`` members
    are non-nullable integers, so a run without counts omits the object)."""
    run_id = str(row["id"])
    counts = {
        key: value
        for key, value in (row.get("counts") or {}).items()
        if value is not None
    }
    resource: dict[str, Any] = {
        "id": run_id,
        "href": f"{EXTENSION_BASE_PATH}/syncRun/{run_id}",
        "@type": "SyncRun",
        "trigger": row["sync_trigger"],
        "scope": row["scope"],
        "status": row["status"],
        "reason": row.get("reason"),
        "counts": counts or None,
        "correlationId": row.get("correlation_id"),
        "startedAt": _iso(row["started_at"]),
        "finishedAt": _iso(row.get("finished_at")),
    }
    return domain.without_none(resource)


def _iso(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)


def trigger_reference_sync(request: TmfRequest) -> TmfResponse:
    """The on-demand sync core (run the sync — **no Cedar gate**).

    The sync REST entry wraps this in the ``triggerReferenceSync`` decision
    (:func:`trigger_sync_run`); the async channel calls this directly — the
    queue is the authorization boundary (design §5, TM-PA-02: the async entry
    bypasses ``triggerReferenceSync``). Runs the sync routine **synchronously**
    (design D3).
    """
    if request.json is None:
        body = SyncRunTrigger()
    else:
        try:
            body = SyncRunTrigger.model_validate(request.json)
        except ValidationError as exc:
            raise _validation_error(exc) from exc

    from galaxy_common.observability import get_correlation

    correlation = get_correlation()
    correlation_id = correlation.correlation_id if correlation else None

    # The sync runs synchronously within the request (design D3): a failed
    # source returns the failed record with 200 — the ledger records it.
    result = sync.run_sync(
        deps.get_provider(),
        deps.get_source_client(),
        scope=body.scope,
        trigger="onDemand",
        correlation_id=correlation_id,
    )
    row = db.transaction(
        lambda conn: repository.get_sync_run_by_id(conn, result.run_id),
        provider=deps.get_provider(),
    )
    if row is None:  # defensive — the run record was just written
        raise TmfApiError(TmfErrorKind.NOT_FOUND)
    return TmfResponse(200, _sync_run_resource(row))


def trigger_sync_run(request: TmfRequest) -> TmfResponse:
    """``POST /galaxy/party-account/v1/syncRun`` — the sync REST entry: the
    ``triggerReferenceSync`` Cedar gate (**admin only**; deny → 403 + audit,
    **no sync run started**) then the shared sync core. The async channel
    calls the core directly (the queue is the authorization boundary — design
    §5, TM-PA-02)."""
    # The role gate: admin only (deny → 403 + audit, no sync run started).
    authorize(
        action=_TRIGGER_ACTION,
        resource=_PARTY_REFERENCE_SYNC,
        vp_client=deps.get_vp_client(),
        provider=deps.get_provider(),
    )
    return trigger_reference_sync(request)


def list_sync_runs(request: TmfRequest) -> TmfResponse:
    """``GET /galaxy/party-account/v1/syncRun``."""
    offset, limit = reads.parse_paging(request)
    fields = reads.parse_fields(request, _SYNC_RUN_FIELDS)
    trigger = request.query.get("trigger")
    status = request.query.get("status")
    if trigger is not None and trigger not in _TRIGGERS:
        raise domain.invalid_input("trigger filter must be 'scheduled' or 'onDemand'")
    if status is not None and status not in _STATUSES:
        raise domain.invalid_input(
            "status filter must be 'running', 'completed' or 'failed'"
        )
    total, rows = db.transaction(
        lambda conn: repository.list_sync_runs(
            conn,
            offset=offset,
            limit=limit,
            sync_trigger=trigger,
            status=status,
        ),
        provider=deps.get_provider(),
    )
    items = reads.apply_fields([_sync_run_resource(row) for row in rows], fields)
    return TmfResponse(200, items, headers=reads.page_headers(total, len(items)))


def get_sync_run(request: TmfRequest) -> TmfResponse:
    """``GET /galaxy/party-account/v1/syncRun/{id}``."""
    fields = reads.parse_fields(request, _SYNC_RUN_FIELDS)
    run_id = reads.path_id(request, "syncRun")
    if run_id is None:
        raise TmfApiError(TmfErrorKind.NOT_FOUND)
    row = db.transaction(
        lambda conn: repository.get_sync_run_by_id(conn, run_id),
        provider=deps.get_provider(),
    )
    if row is None:
        raise TmfApiError(
            TmfErrorKind.NOT_FOUND, message=f"No sync run with id '{run_id}'"
        )
    return TmfResponse(200, reads.apply_fields_one(_sync_run_resource(row), fields))


# --------------------------------------------------------------------------
# tmf_handler wiring
# --------------------------------------------------------------------------

create_sync_run_handler = tmf_handler(
    trigger_sync_run,
    idempotency=IdempotencySpec(required=True),
    handler_name="syncRun.trigger",
    auth=auth_config(),
)

list_sync_run_handler = tmf_handler(
    list_sync_runs, handler_name="syncRun.list", auth=auth_config()
)

get_sync_run_handler = tmf_handler(
    get_sync_run, handler_name="syncRun.get", auth=auth_config()
)

"""The TMF701 read surface — served from the plan tables and the
order-status roll-up only, never by querying durable executions (D10).

``GET /processFlow`` (+ ``/{id}`` with the embedded ``job[]`` graph and
``/{id}/job``), ``GET /job`` (+ ``/{id}``), ``GET /falloutTask`` (+ ``/{id}``)
and ``GET /orderStatus/{orderId}``: TMF630 paging (``offset``/``limit``,
``X-Total-Count``/``X-Result-Count``), ``fields=`` allow-lists as
post-query projection, UUID-validated ``{id}``.

**Every read is gated by ``viewOrchestrationData``** (D14, m-1129 /
TM-ORCH-01 — fail closed: VP unavailable → 503, never access; unauthorized →
403 TMF-shaped, no data). The gate runs **before** any query, so a denied
caller never reaches the projections.

**No durable-execution API is reachable from this module** (D10 / AGENTS.md
§2.2 rule 7): the only seam the reads touch is the DSQL provider — the plan
tables ARE the event-fed projections. ``tests/test_reads.py`` proves it (an
AST scan of this module plus a run with no Lambda seam wired).
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

from galaxy_common import (
    TmfApiError,
    TmfErrorKind,
    TmfRequest,
    TmfResponse,
    db,
    tmf_handler,
)
from galaxy_common.audit import (
    ACTOR_TYPES,
    ORCHESTRATION_ACTIONS,
    ORCHESTRATION_ENTITY_TYPES,
)
from galaxy_common.policy import authorize
from galaxy_common.scheduling import (
    CLASSIFIED_FINAL_PLAN_ITEM_STATES,
    PlanItemDerived,
    PlanItemFacts,
    derive_plan_item,
)
from galaxy_common.scheduling_config import get_scheduling_defaults
from orchestration import config, deps, domain, repository

__all__ = [
    "apply_fields",
    "apply_fields_one",
    "audit_to_resource",
    "fallout_to_resource",
    "job_to_resource",
    "list_audit_record_handler",
    "list_fallout_task_handler",
    "list_job_handler",
    "list_process_flow_handler",
    "list_process_flow_job_handler",
    "order_status_to_resource",
    "parse_fields",
    "parse_paging",
    "plan_to_resource",
    "retrieve_fallout_task_handler",
    "retrieve_job_handler",
    "retrieve_order_status_handler",
    "retrieve_process_flow_handler",
]

#: The Cedar read action gating every read (D14, m-1129 / TM-ORCH-01).
_VIEW_ACTION = "viewOrchestrationData"

#: Contract paging bounds: offset minimum 0; limit minimum 1, maximum 100
#: (contract › Limit), default 50.
_OFFSET_MIN = 0
_LIMIT_MIN = 1
_LIMIT_MAX = 100
_LIMIT_DEFAULT = 50

#: The contract's ``maxLength`` on the free-text filters (orderId,
#: serviceOrderId, siteId).
_MAX_FILTER_LEN = 128

#: TMF630 identity + the schema's ``required`` attributes always present
#: under ``fields=`` selection (the projection can never produce a
#: schema-violating body — the m-0900 lesson).
_PLAN_IDENTITY_FIELDS = ("id", "href", "@type", "state")
_JOB_IDENTITY_FIELDS = ("id", "href", "@type", "state", "processFlowId")
_FALLOUT_IDENTITY_FIELDS = ("id", "href", "@type", "state", "planId", "itemId")

#: The ``fields=`` allow-lists — every attribute of each contract schema
#: (contract › ProcessFlow / Job / FalloutTask). An unknown attribute is
#: rejected with a TMF 400; the selection is a **post-query projection** and
#: never reaches the SQL text (TM-ORCH-09).
_PLAN_FIELDS = frozenset(
    {
        "id",
        "href",
        "@type",
        "@baseType",
        "@schemaLocation",
        "state",
        "processFlowSpecification",
        "processFlowDate",
        "relatedEntity",
        "relatedParty",
        "characteristic",
        "channel",
        # Galaxy extensions
        "serviceOrderId",
        "productOrderId",
        "generation",
        "jeopardy",
        "cancellationRef",
        "lastAppliedRevisionRef",
        "acceptanceDate",
        "leadTimeDays",
        "job",
    }
)
_JOB_FIELDS = frozenset(
    {
        "id",
        "href",
        "@type",
        "@baseType",
        "@schemaLocation",
        "state",
        "processFlowId",
        "serviceOrderItemId",
        "patternId",
        "patternVersion",
        "stepId",
        "stepName",
        "siteId",
        "dependsOn",
        "ponr",
        "pastPONR",
        "attempt",
        "executionGeneration",
        "executionName",
        "externalRefs",
        "productOrderItemId",
        "jeopardy",
        "jeopardySources",
        "dueDate",
        "requestedDate",
        "committedDate",
        "forecastDate",
        "actualDate",
        "slaBasisDate",
        "slaBasisSource",
        "derivedStatus",
        "atRisk",
        "overdue",
        "lastError",
        "completionMethod",
        "startedAt",
        "completedAt",
        "stateChangedAt",
        # add-capability-registry (design §6): resolved capability routing and
        # the completion data recorded by the manual-task completion command.
        "capability",
        "adapterKind",
        "adapterId",
        "routingRuleId",
        "systemId",
        "operation",
        "manualTaskId",
        "completionData",
    }
)
_FALLOUT_FIELDS = frozenset(
    {
        "id",
        "href",
        "@type",
        "state",
        "planId",
        "itemId",
        "productOrderId",
        "serviceOrderId",
        "failureReason",
        "failureCode",
        "attempts",
        "payload",
        "lastAction",
        "resolvedAt",
        "createdAt",
        "updatedAt",
    }
)

#: The fallout task state enum (contract › listFalloutTask).
_FALLOUT_STATES = frozenset({"open", "resolved", "cancelled"})

# --------------------------------------------------------------------------
# Audit-history read surface (add-entity-audit-trail)
# --------------------------------------------------------------------------
# The filter enums mirror the component's DDL CHECK vocabularies exactly (the
# shared ``galaxy_common.audit`` constants — cross-checked against the DDL in
# py-common's test_audit.py and the contract enums in the contract tests).
_AUDIT_ENTITY_TYPES: frozenset[str] = ORCHESTRATION_ENTITY_TYPES
_AUDIT_ACTIONS: frozenset[str] = ORCHESTRATION_ACTIONS
_AUDIT_ACTOR_TYPES: frozenset[str] = ACTOR_TYPES

#: The ``fields=`` allow-list — every attribute of the contract's
#: ``AuditRecord`` schema. An unknown attribute is a TMF 400; the selection is
#: a **post-query projection** and never reaches the SQL text (TM-ORCH-09).
_AUDIT_FIELDS = frozenset(
    {
        "id",
        "href",
        "@type",
        "@baseType",
        "@schemaLocation",
        "entityType",
        "entityId",
        "orderId",
        "action",
        "actorId",
        "actorType",
        "correlationId",
        "oldValues",
        "newValues",
        "context",
        "recordedAt",
    }
)

#: TMF630 identity + the schema's ``required`` attributes always present under
#: ``fields=`` selection (the projection can never produce a schema-violating
#: body — the m-0900 lesson).
_AUDIT_IDENTITY_FIELDS = (
    "id",
    "href",
    "@type",
    "entityType",
    "entityId",
    "action",
    "actorId",
    "actorType",
    "correlationId",
    "recordedAt",
)

#: The Cedar resource the audit read is gated on. ``viewOrchestrationData`` is
#: the delivered plan-read action (D14/m-1129); its ``appliesTo.resourceTypes``
#: is ``ProcessFlow | PlanItem | FalloutTask | OrderStatus`` (no audit type —
#: task 7.1 registers none for orchestration), so the read rides the plan
#: resource ``ProcessFlow`` — the same permit-covered resource the delivered
#: ``list_process_flow`` read is gated on (design › Handlers; fail closed).
_AUDIT_VIEW_RESOURCE = "ProcessFlow"


# --------------------------------------------------------------------------
# Request helpers (TMF630 conventions)
# --------------------------------------------------------------------------


def _authorize_view(resource: str, resource_id: str | None = None) -> None:
    """One fail-closed Cedar decision per read (D14, m-1129 / TM-ORCH-01):
    ``viewOrchestrationData`` — **not** customerProjectManager; VP unavailable
    → 503, never access."""
    authorize(
        action=_VIEW_ACTION,
        resource=resource,
        resource_id=resource_id,
        vp_client=deps.get_vp_client(),
        provider=deps.get_provider(),
    )


def path_id(request: TmfRequest, resource_name: str) -> str | None:
    """The ``{id}`` path segment following ``resource_name`` (None if absent)."""
    segments = [segment for segment in request.path.split("/") if segment]
    for index, segment in enumerate(segments):
        if segment == resource_name and index + 1 < len(segments):
            return segments[index + 1]
    return None


def uuid_or_404(value: str | None) -> str:
    """Parse a uuid path id; a malformed or absent id is a TMF-shaped 404
    (no such resource — the id is never echoed raw beyond the TMF message)."""
    if value is None:
        raise TmfApiError(TmfErrorKind.NOT_FOUND)
    try:
        uuid.UUID(value)
    except ValueError as exc:
        raise TmfApiError(TmfErrorKind.NOT_FOUND) from exc
    return value


def parse_paging(request: TmfRequest) -> tuple[int, int]:
    """``(offset, limit)`` from the query, validated against the contract
    (offset ≥ 0; limit 1..100, default 50). A schema-violating value is
    **rejected** with a TMF 400 — there is no silent clamping; an **empty**
    value is a schema violation, not a silent coercion to the default."""
    offset_raw = request.query.get("offset")
    if offset_raw is None:
        offset = 0
    else:
        try:
            offset = int(offset_raw)
        except ValueError:
            raise TmfApiError(TmfErrorKind.VALIDATION, reason="InvalidInput") from None
    limit_raw = request.query.get("limit")
    if limit_raw is None:
        limit = _LIMIT_DEFAULT
    else:
        try:
            limit = int(limit_raw)
        except ValueError:
            raise TmfApiError(TmfErrorKind.VALIDATION, reason="InvalidInput") from None
    if offset < _OFFSET_MIN:
        raise TmfApiError(TmfErrorKind.VALIDATION, reason="InvalidInput")
    if limit < _LIMIT_MIN or limit > _LIMIT_MAX:
        raise TmfApiError(TmfErrorKind.VALIDATION, reason="InvalidInput")
    return offset, limit


def page_headers(total: int, returned: int) -> dict[str, str]:
    """The TMF630 paging response headers."""
    return {"X-Total-Count": str(total), "X-Result-Count": str(returned)}


def parse_fields(request: TmfRequest, allowed: frozenset[str]) -> set[str] | None:
    """The ``fields=`` selection, validated against the allow-list.

    Returns None when absent. An unknown attribute is rejected with a TMF 400
    naming it. The selection is a **post-query projection** — it never reaches
    the SQL text (TM-ORCH-09)."""
    fields_raw = request.query.get("fields")
    if not fields_raw:
        return None
    selected = {field.strip() for field in fields_raw.split(",") if field.strip()}
    unknown = sorted(selected - allowed)
    if unknown:
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message=f"Unknown fields attribute '{unknown[0]}'",
        )
    return selected


def apply_fields(
    items: list[dict[str, Any]],
    fields: set[str] | None,
    identity: tuple[str, ...],
) -> list[dict[str, Any]]:
    """``fields=`` attribute selection over a collection (post-query). The
    identity fields (the schema's ``required`` attributes) are always kept."""
    if fields is None:
        return items
    keep = set(identity) | fields
    return [{k: v for k, v in item.items() if k in keep} for item in items]


def apply_fields_one(
    item: dict[str, Any], fields: set[str] | None, identity: tuple[str, ...]
) -> dict[str, Any]:
    """``fields=`` attribute selection over a single resource."""
    return apply_fields([item], fields, identity)[0]


def _enum_filter(request: TmfRequest, name: str, allowed: frozenset[str]) -> str | None:
    """An enum query filter, validated against the contract enum (an invalid
    or empty value is a schema violation → 400)."""
    if name not in request.query:
        return None
    value = request.query[name]
    if value not in allowed:
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message=f"{name} filter must be one of the {name} values",
        )
    return value


def _text_filter(request: TmfRequest, name: str) -> str | None:
    """A free-text query filter, bounded by the contract's ``maxLength``
    (an over-length value is a schema violation → 400). The value is a bound
    parameter — never interpolated into the SQL text (TM-ORCH-09)."""
    if name not in request.query:
        return None
    value = request.query[name]
    if len(value) > _MAX_FILTER_LEN:
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message=f"{name} exceeds the {_MAX_FILTER_LEN} character bound",
        )
    return value


def _datetime_filter(request: TmfRequest, name: str) -> datetime | None:
    """An RFC 3339 date-time query filter (``createdFrom``/``createdTo`` —
    the inclusive bounds of ``recordedAt``). A malformed value is a schema
    violation → 400 (design › Error model). The value is a bound parameter."""
    if name not in request.query:
        return None
    value = request.query[name]
    try:
        # Python 3.11+ ``fromisoformat`` parses the RFC 3339 ``Z`` suffix
        # directly (no manual replacement needed).
        parsed = datetime.fromisoformat(value)
    except ValueError:
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message=f"{name} must be an RFC 3339 date-time",
        ) from None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed


def _iso(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)


def _now() -> datetime:
    """The read-time clock seam (tests freeze it; production uses UTC now)."""
    return datetime.now(UTC)


def _parse_datetime(value: Any) -> datetime | None:
    """Parse a stored ISO instant (or pass through a datetime) as tz-aware UTC."""
    if value is None:
        return None
    if isinstance(value, datetime):
        parsed = value if value.tzinfo is not None else value.replace(tzinfo=UTC)
        return parsed.astimezone(UTC)
    try:
        parsed = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _jeopardy_sources(
    item: dict[str, Any],
    *,
    derived: PlanItemDerived,
    plan_state: str | None,
) -> list[str]:
    """The reason sources currently true on the item (ADR-0043, task 3.5).

    The time-derived sources (``stepTimer`` and ``slippage``) clear at read
    time when the SLA basis date has arrived (Overdue) or the item is in a
    final state; ``hold`` reflects the plan's state (not a completed item) and
    ``fallout`` the item's state, so a single-resource read is exact at
    request time (D7). The order is the contract enum order: stepTimer,
    slippage, hold, fallout.
    """
    state = item.get("state")
    final = state in CLASSIFIED_FINAL_PLAN_ITEM_STATES
    # A pre-four-date (legacy) row carries only the effective ``jeopardy``
    # flag: the delivered flag was raised by the step timer / sweeper
    # threshold, so it maps to the ``stepTimer`` source until the sweeper
    # backfills the source columns.
    legacy_jeopardy = (
        bool(item.get("jeopardy"))
        and not item.get("step_timer_jeopardy")
        and not item.get("slippage_jeopardy")
        and not item.get("hold_jeopardy")
        and not item.get("fallout_jeopardy")
    )
    step_timer = bool(item.get("step_timer_jeopardy")) or legacy_jeopardy
    sources: list[str] = []
    if not final and not derived.overdue and step_timer:
        sources.append("stepTimer")
    if (
        not final
        and not derived.overdue
        and derived.sla_basis_date is not None
        and derived.effective_forecast_date is not None
        and derived.effective_forecast_date > derived.sla_basis_date
    ):
        sources.append("slippage")
    if not final and plan_state == "hold":
        sources.append("hold")
    if state == "fallout":
        sources.append("fallout")
    return sources


# --------------------------------------------------------------------------
# Resource mapping (the plan tables ARE the projections — D10)
# --------------------------------------------------------------------------


def job_to_resource(
    item: dict[str, Any],
    *,
    plan: dict[str, Any] | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Map an item row to the contract's ``Job`` shape (Galaxy-extension
    resource under the TMF701 base path — D11).

    The derived values (SLA basis + source, effective forecast, At-Risk,
    Overdue, derived status) are recomputed at read time from the stored facts
    with ``galaxy_common.scheduling`` and the live at-risk window from the
    scheduling-defaults reader; the read writes nothing (task 3.5 / D7).
    """
    clock = _now() if now is None else now
    defaults = get_scheduling_defaults()
    plan_row = plan or {}
    acceptance_date = _parse_datetime(plan_row.get("acceptance_date"))
    snapshot_lead_time = plan_row.get("lead_time_days")
    lead_time_days = (
        int(snapshot_lead_time)
        if isinstance(snapshot_lead_time, int)
        else defaults.default_lead_time_days
    )
    committed_date = _parse_datetime(item.get("committed_date"))
    forecast_date = _parse_datetime(item.get("forecast_date"))
    actual_date = _parse_datetime(item.get("actual_date"))
    derived = derive_plan_item(
        facts=PlanItemFacts(
            state=item.get("state"),
            acceptance_date=acceptance_date,
            lead_time_days=lead_time_days,
            committed_date=committed_date,
            forecast_date=forecast_date,
            actual_date=actual_date,
        ),
        now=clock,
        at_risk_window_days=defaults.at_risk_window_days,
    )
    requested_date = _parse_datetime(item.get("requested_date"))
    if requested_date is None:
        requested_date = _parse_datetime(item.get("due_date"))
    sources = _jeopardy_sources(item, derived=derived, plan_state=plan_row.get("state"))
    derived_status = (
        derived.derived_status.value if derived.derived_status is not None else None
    )
    basis_source = (
        derived.sla_basis_source.value if derived.sla_basis_source is not None else None
    )
    body: dict[str, Any] = {
        "id": item["id"],
        "href": f"{config.API_BASE_PATH}/job/{item['id']}",
        "@type": "Job",
        "state": item["state"],
        "processFlowId": item["plan_id"],
        "serviceOrderItemId": item["service_order_item_id"],
        "patternId": item["pattern_id"],
        "patternVersion": item["pattern_version"],
        "stepId": item["step_id"],
        "dependsOn": list(item.get("depends_on") or []),
        "ponr": bool(item["ponr"]),
        "pastPONR": bool(item["past_ponr"]),
        "attempt": item["attempt"],
        "executionGeneration": item["execution_generation"],
        "jeopardy": bool(sources),
        "jeopardySources": sources,
        "requestedDate": _iso(requested_date),
        "committedDate": _iso(committed_date),
        "forecastDate": _iso(derived.effective_forecast_date),
        "actualDate": _iso(actual_date),
        "slaBasisDate": _iso(derived.sla_basis_date),
        "slaBasisSource": basis_source,
        "derivedStatus": derived_status,
        "atRisk": derived.at_risk,
        "overdue": derived.overdue,
    }
    if item.get("product_order_item_id") is not None:
        body["productOrderItemId"] = item["product_order_item_id"]
    if item.get("step_name") is not None:
        body["stepName"] = item["step_name"]
    if item.get("site_id") is not None:
        body["siteId"] = item["site_id"]
    if item.get("execution_name") is not None:
        body["executionName"] = item["execution_name"]
    external_refs = item.get("external_refs") or {}
    if external_refs:
        body["externalRefs"] = external_refs
    # dueDate is retained as the requested-date alias for existing readers.
    requested_iso = _iso(requested_date)
    if requested_iso is not None:
        body["dueDate"] = requested_iso
    if item.get("last_error") is not None:
        body["lastError"] = item["last_error"]
    state_changed_at = _iso(item.get("state_changed_at"))
    if state_changed_at is not None:
        body["stateChangedAt"] = state_changed_at
    # add-capability-registry (design §6): the pinned capability routing and
    # the manual-task pointer, each mapped only when the item row carries it
    # (absent for fixed-system items and for manual items without adapter ids).
    capability = item.get("capability_name")
    if capability is not None:
        body["capability"] = capability
    adapter_kind = item.get("adapter_kind")
    if adapter_kind is not None:
        body["adapterKind"] = adapter_kind
    adapter_id = item.get("adapter_id")
    if adapter_id is not None:
        body["adapterId"] = adapter_id
    routing_rule_id = item.get("routing_rule_id")
    if routing_rule_id is not None:
        body["routingRuleId"] = routing_rule_id
    system_id = item.get("resolved_system_id")
    if system_id is not None:
        body["systemId"] = system_id
    operation = item.get("resolved_operation")
    if operation is not None:
        body["operation"] = operation
    manual_task_id = item.get("manual_task_id")
    if manual_task_id is not None:
        body["manualTaskId"] = manual_task_id
    # Business-confidential: returned only by these authorized job/processFlow
    # reads (the `viewOrchestrationData` gate ran before the query) and never
    # logged (threat-model I-2/I-3).
    completion_data = item.get("completion_data")
    if completion_data is not None:
        body["completionData"] = completion_data
    return body


def plan_to_resource(
    plan: dict[str, Any],
    *,
    jobs: list[dict[str, Any]] | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Map a plan row to the contract's ``ProcessFlow`` shape (TMF701 v4 +
    Galaxy extensions — D11). ``jobs`` embeds the dependency graph (the
    retrieve view — spec scenario "Read plan by id returns the graph"); each
    embedded job recomputes its derived values at read time from the plan's
    snapshot."""
    plan_id = plan["id"]
    body: dict[str, Any] = {
        "id": plan_id,
        "href": f"{config.API_BASE_PATH}/processFlow/{plan_id}",
        "@type": "ProcessFlow",
        "state": plan["state"],
        "serviceOrderId": plan["service_order_id"],
        "productOrderId": plan["product_order_id"],
        "generation": plan["generation"],
        "jeopardy": bool(plan["jeopardy"]),
    }
    process_flow_date = _iso(plan.get("created_at"))
    if process_flow_date is not None:
        body["processFlowDate"] = process_flow_date
    if plan.get("cancellation_ref") is not None:
        body["cancellationRef"] = plan["cancellation_ref"]
    if plan.get("last_applied_revision_ref") is not None:
        body["lastAppliedRevisionRef"] = plan["last_applied_revision_ref"]
    acceptance_date = _iso(plan.get("acceptance_date"))
    if acceptance_date is not None:
        body["acceptanceDate"] = acceptance_date
    lead_time_days = plan.get("lead_time_days")
    if lead_time_days is not None:
        body["leadTimeDays"] = lead_time_days
    if jobs is not None:
        if jobs:
            clock = _now() if now is None else now
            body["job"] = [job_to_resource(job, plan=plan, now=clock) for job in jobs]
        else:
            body["job"] = []
    return body


def fallout_to_resource(task: dict[str, Any]) -> dict[str, Any]:
    """Map a fallout-task row to the contract's ``FalloutTask`` shape."""
    body: dict[str, Any] = {
        "id": task["id"],
        "href": f"{config.API_BASE_PATH}/falloutTask/{task['id']}",
        "@type": "FalloutTask",
        "state": task["state"],
        "planId": task["plan_id"],
        "itemId": task["item_id"],
        "productOrderId": task["product_order_id"],
        "serviceOrderId": task["service_order_id"],
        "failureReason": task["failure_reason"],
        "attempts": task["attempts"],
        "payload": task.get("payload") or {},
        "createdAt": task["created_at"],
        "updatedAt": task["updated_at"],
    }
    if task.get("failure_code") is not None:
        body["failureCode"] = task["failure_code"]
    if task.get("last_action") is not None:
        body["lastAction"] = task["last_action"]
    resolved_at = _iso(task.get("resolved_at"))
    if resolved_at is not None:
        body["resolvedAt"] = resolved_at
    return body


def order_status_to_resource(row: dict[str, Any]) -> dict[str, Any]:
    """Map an ``orchestration_order_status`` row to the contract's
    ``OrderStatus`` shape (the roll-up projection — D10)."""
    body: dict[str, Any] = {
        "productOrderId": row["product_order_id"],
        "serviceOrderId": row["service_order_id"],
        "planId": row["plan_id"],
        "state": row["state"],
        "jeopardy": bool(row["jeopardy"]),
        "itemsTotal": row["items_total"],
        "itemsCompleted": row["items_completed"],
        "itemsRunning": row["items_running"],
        "itemsPending": row["items_pending"],
        "itemsFailed": row["items_failed"],
        "updatedAt": row["updated_at"],
    }
    if row.get("last_signal") is not None:
        body["lastSignal"] = row["last_signal"]
    last_reported_at = _iso(row.get("last_reported_at"))
    if last_reported_at is not None:
        body["lastReportedAt"] = last_reported_at
    return body


def audit_to_resource(row: dict[str, Any]) -> dict[str, Any]:
    """Map an ``orchestration_audit_record`` row to the contract's
    ``AuditRecord`` shape (add-entity-audit-trail — the read-only, Galaxy-
    internal TMF630-style resource). ``orderId`` is present only when the
    entry carries one; the value maps are always present (default ``{}``).

    ``href`` (RC-AUD-4, documented convention): the entry's canonical
    resource path ``/auditRecord/{id}``. The contract deliberately declares
    NO retrieve operation — the collection is the routed surface and a GET on
    the subpath answers 404 — so ``href`` names the entry's identity rather
    than a routable link (the contract examples pin this shape; pointing it
    at the collection URI instead is a contract-side decision, left to the
    contract owner)."""
    body: dict[str, Any] = {
        "id": row["id"],
        "href": f"{config.API_BASE_PATH}/auditRecord/{row['id']}",
        "@type": "AuditRecord",
        "entityType": row["entity_type"],
        "entityId": row["entity_id"],
        "action": row["action"],
        "actorId": row["actor_id"],
        "actorType": row["actor_type"],
        "correlationId": row["correlation_id"],
        "oldValues": row["old_values"],
        "newValues": row["new_values"],
        "context": row["context"],
        "recordedAt": row["recorded_at"],
    }
    if row.get("order_id") is not None:
        body["orderId"] = row["order_id"]
    return body


# --------------------------------------------------------------------------
# Read handlers (gated by viewOrchestrationData — D14, m-1129)
# --------------------------------------------------------------------------


def list_process_flows(request: TmfRequest) -> TmfResponse:
    """``GET /processFlow`` — paginated, filterable collection (orderId /
    serviceOrderId / state)."""
    _authorize_view("ProcessFlow")
    offset, limit = parse_paging(request)
    state = _enum_filter(request, "state", domain.PLAN_STATES)
    product_order_id = _text_filter(request, "orderId")
    service_order_id = _text_filter(request, "serviceOrderId")
    fields = parse_fields(request, _PLAN_FIELDS)
    total, plans = db.transaction(
        lambda conn: repository.list_plans(
            conn,
            product_order_id=product_order_id,
            service_order_id=service_order_id,
            state=state,
            offset=offset,
            limit=limit,
        ),
        provider=deps.get_provider(),
    )
    items = apply_fields(
        [plan_to_resource(plan) for plan in plans], fields, _PLAN_IDENTITY_FIELDS
    )
    return TmfResponse(200, items, headers=page_headers(total, len(items)))


def retrieve_process_flow(request: TmfRequest) -> TmfResponse:
    """``GET /processFlow/{id}`` — the plan **with its embedded ``job[]``
    graph** (item states, dependencies, PONR positions, jeopardy flags,
    pattern versions). Unknown id → TMF-shaped 404 naming the id."""
    _authorize_view("ProcessFlow")
    plan_id = uuid_or_404(path_id(request, "processFlow"))
    fields = parse_fields(request, _PLAN_FIELDS)

    def work(conn: Any) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        plan = repository.load_plan(conn, plan_id)
        if plan is None:
            raise TmfApiError(
                TmfErrorKind.NOT_FOUND,
                message=f"No processFlow with id {plan_id}.",
            )
        items = repository.load_items_for_plan(conn, plan_id)
        return plan, items

    plan, items = db.transaction(work, provider=deps.get_provider())
    body = plan_to_resource(plan, jobs=items, now=_now())
    return TmfResponse(200, apply_fields_one(body, fields, _PLAN_IDENTITY_FIELDS))


def list_process_flow_jobs(request: TmfRequest) -> TmfResponse:
    """``GET /processFlow/{id}/job`` — the plan's items, paginated,
    filterable by state and siteId. Unknown plan → TMF-shaped 404."""
    _authorize_view("PlanItem")
    plan_id = uuid_or_404(path_id(request, "processFlow"))
    offset, limit = parse_paging(request)
    state = _enum_filter(request, "state", domain.ITEM_STATES)
    site_id = _text_filter(request, "siteId")
    fields = parse_fields(request, _JOB_FIELDS)

    def work(
        conn: Any,
    ) -> tuple[dict[str, Any], int, list[dict[str, Any]]]:
        plan = repository.load_plan(conn, plan_id)
        if plan is None:
            raise TmfApiError(
                TmfErrorKind.NOT_FOUND,
                message=f"No processFlow with id {plan_id}.",
            )
        total, items = repository.list_items(
            conn,
            plan_id=plan_id,
            state=state,
            site_id=site_id,
            offset=offset,
            limit=limit,
        )
        return plan, total, items

    plan, total, items = db.transaction(work, provider=deps.get_provider())
    now = _now()
    bodies = apply_fields(
        [job_to_resource(item, plan=plan, now=now) for item in items],
        fields,
        _JOB_IDENTITY_FIELDS,
    )
    return TmfResponse(200, bodies, headers=page_headers(total, len(bodies)))


def list_jobs(request: TmfRequest) -> TmfResponse:
    """``GET /job`` — cross-plan item retrieval, filterable by planId /
    orderId / state / siteId."""
    _authorize_view("PlanItem")
    offset, limit = parse_paging(request)
    plan_id: str | None = None
    if "planId" in request.query:
        raw = request.query["planId"]
        try:
            uuid.UUID(raw)
        except ValueError as exc:
            raise TmfApiError(
                TmfErrorKind.VALIDATION,
                reason="InvalidInput",
                message="planId filter must be a UUID",
            ) from exc
        plan_id = raw
    product_order_id = _text_filter(request, "orderId")
    state = _enum_filter(request, "state", domain.ITEM_STATES)
    site_id = _text_filter(request, "siteId")
    fields = parse_fields(request, _JOB_FIELDS)

    def work(
        conn: Any,
    ) -> tuple[int, list[dict[str, Any]], dict[str, dict[str, Any]]]:
        total, items = repository.list_items(
            conn,
            plan_id=plan_id,
            product_order_id=product_order_id,
            state=state,
            site_id=site_id,
            offset=offset,
            limit=limit,
        )
        # Recompute the derived values from each item's plan snapshot: one
        # plan load per distinct plan on the page (bounded by the page limit).
        plans: dict[str, dict[str, Any]] = {}
        for item_plan_id in sorted({str(item["plan_id"]) for item in items}):
            plan = repository.load_plan(conn, item_plan_id)
            if plan is not None:
                plans[item_plan_id] = plan
        return total, items, plans

    total, items, plans = db.transaction(work, provider=deps.get_provider())
    now = _now()
    bodies = apply_fields(
        [
            job_to_resource(
                item,
                plan=plans.get(str(item["plan_id"])),
                now=now,
            )
            for item in items
        ],
        fields,
        _JOB_IDENTITY_FIELDS,
    )
    return TmfResponse(200, bodies, headers=page_headers(total, len(bodies)))


def retrieve_job(request: TmfRequest) -> TmfResponse:
    """``GET /job/{id}`` — one plan item. Unknown id → TMF-shaped 404."""
    _authorize_view("PlanItem")
    item_id = uuid_or_404(path_id(request, "job"))
    fields = parse_fields(request, _JOB_FIELDS)

    def work(conn: Any) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
        item = repository.load_item(conn, item_id)
        if item is None:
            return None, None
        return item, repository.load_plan(conn, str(item["plan_id"]))

    item, plan = db.transaction(work, provider=deps.get_provider())
    if item is None:
        raise TmfApiError(TmfErrorKind.NOT_FOUND, message=f"No job with id {item_id}.")
    return TmfResponse(
        200,
        apply_fields_one(
            job_to_resource(item, plan=plan, now=_now()),
            fields,
            _JOB_IDENTITY_FIELDS,
        ),
    )


def list_fallout_tasks(request: TmfRequest) -> TmfResponse:
    """``GET /falloutTask`` — the operator fallout queue, filterable by
    orderId and state."""
    _authorize_view("FalloutTask")
    offset, limit = parse_paging(request)
    product_order_id = _text_filter(request, "orderId")
    state = _enum_filter(request, "state", _FALLOUT_STATES)
    fields = parse_fields(request, _FALLOUT_FIELDS)
    total, tasks = db.transaction(
        lambda conn: repository.list_fallout_tasks(
            conn,
            product_order_id=product_order_id,
            state=state,
            offset=offset,
            limit=limit,
        ),
        provider=deps.get_provider(),
    )
    bodies = apply_fields(
        [fallout_to_resource(task) for task in tasks],
        fields,
        _FALLOUT_IDENTITY_FIELDS,
    )
    return TmfResponse(200, bodies, headers=page_headers(total, len(bodies)))


def retrieve_fallout_task(request: TmfRequest) -> TmfResponse:
    """``GET /falloutTask/{id}`` — one fallout task. Unknown id → TMF-shaped
    404."""
    _authorize_view("FalloutTask")
    task_id = uuid_or_404(path_id(request, "falloutTask"))
    fields = parse_fields(request, _FALLOUT_FIELDS)
    task = db.transaction(
        lambda conn: repository.load_fallout_task(conn, task_id),
        provider=deps.get_provider(),
    )
    if task is None:
        raise TmfApiError(
            TmfErrorKind.NOT_FOUND, message=f"No fallout task with id {task_id}."
        )
    return TmfResponse(
        200,
        apply_fields_one(fallout_to_resource(task), fields, _FALLOUT_IDENTITY_FIELDS),
    )


def retrieve_order_status(request: TmfRequest) -> TmfResponse:
    """``GET /orderStatus/{orderId}`` — the order-level roll-up projection,
    served from event-fed projections only (D10). Unknown order → 404."""
    _authorize_view("OrderStatus")
    order_id = path_id(request, "orderStatus")
    if order_id is None or len(order_id) > _MAX_FILTER_LEN:
        raise TmfApiError(TmfErrorKind.VALIDATION, reason="InvalidInput")
    row = db.transaction(
        lambda conn: repository.load_order_status(conn, order_id),
        provider=deps.get_provider(),
    )
    if row is None:
        raise TmfApiError(
            TmfErrorKind.NOT_FOUND,
            message=f"No order status for product order '{order_id}'.",
        )
    return TmfResponse(200, order_status_to_resource(row))


def _audit_entity_exists(conn: Any, entity_id: str) -> bool:
    """The orchestration entity-existence check (design › Handlers): the
    ``entityId`` resolves to a known plan (``processFlow``), plan item
    (``job``) or manual task (``manualTask``) row. A non-uuid id can never
    match (the ids are uuids) → False (the caller answers 404). Runs **after**
    authorization, so it leaks nothing to a caller without the read gate."""
    try:
        uuid.UUID(entity_id)
    except ValueError:
        return False
    return (
        repository.load_plan(conn, entity_id) is not None
        or repository.load_item(conn, entity_id) is not None
        or repository.load_manual_task(conn, entity_id) is not None
    )


def list_audit_records(request: TmfRequest) -> TmfResponse:
    """``GET /auditRecord`` — the read-only audit trail of plans and plan
    items (add-entity-audit-trail), ``recorded_at`` descending, filterable by
    ``entityId`` / ``entityType`` / ``action`` / ``actorId`` / ``actorType`` /
    ``orderId`` / ``createdFrom`` / ``createdTo``, TMF630 paging and ``fields=``
    selection.

    Validation order (design › Handlers): ``fields=`` allow-list + filter
    validation (400) → authorize (403/503, the delivered ``viewOrchestrationData``
    gate, fail closed) → entity existence (404) → query (200). A denied caller
    never reaches the query — **zero entries disclosed** (threat-model I-2)."""
    # 1. fields= allow-list + filter validation (400) — before any decision.
    fields = parse_fields(request, _AUDIT_FIELDS)
    entity_id = _text_filter(request, "entityId")
    entity_type = _enum_filter(request, "entityType", _AUDIT_ENTITY_TYPES)
    action = _enum_filter(request, "action", _AUDIT_ACTIONS)
    actor_id = _text_filter(request, "actorId")
    actor_type = _enum_filter(request, "actorType", _AUDIT_ACTOR_TYPES)
    order_id = _text_filter(request, "orderId")
    created_from = _datetime_filter(request, "createdFrom")
    created_to = _datetime_filter(request, "createdTo")
    offset, limit = parse_paging(request)
    # 2. authorize (403/503) — the delivered plan-read gate, fail closed.
    _authorize_view(_AUDIT_VIEW_RESOURCE)
    # 3. entity existence (404) — after authorization (leaks nothing).
    if entity_id is not None:
        exists = db.transaction(
            lambda conn: _audit_entity_exists(conn, entity_id),
            provider=deps.get_provider(),
        )
        if not exists:
            raise TmfApiError(
                TmfErrorKind.NOT_FOUND,
                message=f"No plan, plan item or manual task with id {entity_id}.",
            )
    # 4. query (200).
    total, rows = db.transaction(
        lambda conn: repository.list_audit_records(
            conn,
            entity_id=entity_id,
            entity_type=entity_type,
            action=action,
            actor_id=actor_id,
            actor_type=actor_type,
            order_id=order_id,
            created_from=created_from,
            created_to=created_to,
            offset=offset,
            limit=limit,
        ),
        provider=deps.get_provider(),
    )
    bodies = apply_fields(
        [audit_to_resource(row) for row in rows], fields, _AUDIT_IDENTITY_FIELDS
    )
    return TmfResponse(200, bodies, headers=page_headers(total, len(bodies)))


# --------------------------------------------------------------------------
# tmf_handler wiring (auth required-by-default; reads are never idempotency-
# wrapped — ICA-13)
# --------------------------------------------------------------------------

list_process_flow_handler = tmf_handler(
    list_process_flows,
    handler_name="processFlow.list",
    auth=config.auth_config(),
)

retrieve_process_flow_handler = tmf_handler(
    retrieve_process_flow,
    handler_name="processFlow.retrieve",
    auth=config.auth_config(),
)

list_process_flow_job_handler = tmf_handler(
    list_process_flow_jobs,
    handler_name="processFlow.job.list",
    auth=config.auth_config(),
)

list_job_handler = tmf_handler(
    list_jobs,
    handler_name="job.list",
    auth=config.auth_config(),
)

retrieve_job_handler = tmf_handler(
    retrieve_job,
    handler_name="job.retrieve",
    auth=config.auth_config(),
)

list_fallout_task_handler = tmf_handler(
    list_fallout_tasks,
    handler_name="falloutTask.list",
    auth=config.auth_config(),
)

retrieve_fallout_task_handler = tmf_handler(
    retrieve_fallout_task,
    handler_name="falloutTask.retrieve",
    auth=config.auth_config(),
)

retrieve_order_status_handler = tmf_handler(
    retrieve_order_status,
    handler_name="orderStatus.retrieve",
    auth=config.auth_config(),
)

list_audit_record_handler = tmf_handler(
    list_audit_records,
    handler_name="auditRecord.list",
    auth=config.auth_config(),
)

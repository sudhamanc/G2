"""The project-management Lambda entry point — a single path-dispatching
router (design §4 — task 4.1).

The project-management stack (``infra/lib/project-management-stack.ts``) wires
the contracted routes of ``galaxy-dev-project-management`` (the base path
``/tmf-api/projectManagement/v5``) to **one** Lambda whose entry point is
``project_management.router.handler``. This module dispatches by base path
then resource + method, to the per-route ``tmf_handler`` handlers; each
per-route handler then does its own full ``tmf_handler`` processing
(correlation, parsing, authentication, authorization, idempotency).

| Route                                                     | Handler               |
|-----------------------------------------------------------|-----------------------|
| ``GET /customerProject``                                  | ``listCustomerProject`` |
| ``POST /customerProject``                                 | ``createCustomerProject`` |
| ``GET /customerProject/{id}``                             | ``getCustomerProject`` |
| ``PATCH /customerProject/{id}``                           | ``patchCustomerProject`` |
| ``GET /customerProject/{id}/jeopardySummary``             | ``getJeopardySummary`` |
| ``GET /customerProject/{id}/releaseView``                 | ``getProjectReleaseView`` |
| ``GET /projectSite``                                      | ``listProjectSite`` |
| ``GET /projectSite/{id}``                                 | ``getProjectSite`` |
| ``GET /milestone``                                        | ``listMilestone`` |
| ``GET /milestone/{id}``                                   | ``getMilestone`` |
| ``PUT /milestone/{id}/forecastOverride``                  | ``setMilestoneForecastOverride`` |
| ``DELETE /milestone/{id}/forecastOverride``               | ``clearMilestoneForecastOverride`` |
| ``PUT /siteService/{id}/forecastOverride``                | ``setSiteServiceForecastOverride`` |
| ``DELETE /siteService/{id}/forecastOverride``             | ``clearSiteServiceForecastOverride`` |
| ``GET /raItem``                                           | ``listRaItem`` |
| ``POST /raItem``                                          | ``createRaItem`` |
| ``GET /raItem/{id}``                                      | ``getRaItem`` |
| ``PATCH /raItem/{id}``                                    | ``patchRaItem`` |
| ``GET /projectTask``                                      | ``listProjectTask`` |
| ``POST /projectTask``                                     | ``createProjectTask`` |
| ``GET /projectTask/{id}``                                 | ``getProjectTask`` |
| ``PATCH /projectTask/{id}``                               | ``patchProjectTask`` |
| ``GET /appointment``                                      | ``listAppointment`` |
| ``POST /appointment``                                     | ``createAppointment`` |
| ``GET /appointment/{id}``                                 | ``getAppointment`` |
| ``PATCH /appointment/{id}``                               | ``patchAppointment`` |
| ``GET /statusReport``                                     | ``listStatusReport`` |
| ``POST /statusReport``                                    | ``generateStatusReport`` |
| ``GET /statusReport/{id}``                                | ``getStatusReport`` |
| ``POST /statusReport/{id}/export``                        | ``exportStatusReport`` |
| ``GET /groupQueue``                                       | ``listGroupQueue`` (additive, contract 1.6.0) |
| ``GET /assignmentTarget``                                 | ``listAssignmentTarget`` (additive, contract 1.6.0) |
| anything else                                             | TMF-shaped 404 |

The nine add-project-reporting-and-appointments operations (the ``appointment``
TMF646 resource, the jeopardy summary and the ``statusReport`` resource) are
dispatched like the #6 sixteen — every known route authenticates (the same
``AuthConfig``) and its per-route handler makes the Cedar decision (D7:
collection reads → one ``readProjectData`` collection decision then the PM
row-filter; direct-item ops → a per-item decision resolving the item's
project ``customer_external_id``; commands → ``manageProjectData``; report
generate/export → ``readProjectData``). Deny → 403 with **no item data**; VP
unavailable → 503 ``PolicyServiceUnavailable`` — fail closed (R2/R9).

**Correlation boundary (m-0139 lesson):** ``X-Correlation-Id`` is **not**
bounded or rejected here — the delivered ``resolve_correlation_id``
**substitutes** a fresh id for a malformed value (never echoes the raw one),
so the contract deliberately declares no ``maxLength`` on the header.

Authentication is **not** done here: it is required-by-default in every
per-route ``tmf_handler`` (TM-02), so a known route always authenticates
before any work; only a route that matches nothing is answered directly
(404 — it addresses no protected data).
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from typing import Any

from galaxy_common.observability import new_correlation_id, resolve_correlation_id
from galaxy_common.tmf import TmfApiError, TmfErrorKind, tmf_error_response

from project_management import (
    appointments,
    assignment,
    checklists,
    documents,
    hierarchy,
    notes,
    overrides,
    reads,
    reports,
    workspace,
    writes,
)

__all__ = ["handler"]

#: ``(event, context) -> proxy-response`` — the shape of every tmf_handler.
_Handler = Callable[[dict[str, Any], Any], dict[str, Any]]

#: The base-path segment this router serves.
_BASE_PATH = "projectManagement"

#: The API version segment (``v5``) — skipped when matching the resource
#: segments.
_VERSION_RE = re.compile(r"^v\d+$")


def _extract_path(event: Any) -> str:
    """The API Gateway v2 ``requestContext.http.path`` ("" when absent)."""
    if not isinstance(event, dict):
        return ""
    request_context = event.get("requestContext")
    http = request_context.get("http") if isinstance(request_context, dict) else None
    path = http.get("path") if isinstance(http, dict) else None
    return path if isinstance(path, str) else ""


def _extract_method(event: Any) -> str:
    """The API Gateway v2 ``requestContext.http.method`` ("" when absent)."""
    if not isinstance(event, dict):
        return ""
    request_context = event.get("requestContext")
    http = request_context.get("http") if isinstance(request_context, dict) else None
    method = http.get("method") if isinstance(http, dict) else None
    return str(method).upper() if isinstance(method, str) else ""


def _lowered_headers(event: Any) -> dict[str, str]:
    raw = event.get("headers") if isinstance(event, dict) else None
    if not isinstance(raw, dict):
        return {}
    return {str(key).lower(): str(value) for key, value in raw.items()}


def _match_handler(path: str, method: str) -> _Handler | None:
    """The per-route handler for ``(path, method)``, or None when no route."""
    segments = [segment for segment in path.split("/") if segment]
    if _BASE_PATH not in segments:
        return None
    index = segments.index(_BASE_PATH)
    rest = segments[index + 1 :]
    if rest and _VERSION_RE.match(rest[0]):
        rest = rest[1:]  # skip the API version segment (v5)
    if not rest:
        return None
    resource, *tail = rest

    if resource == "customerProject":
        if not tail and method == "GET":
            return reads.list_customer_project_handler
        if not tail and method == "POST":
            return writes.create_customer_project_handler
        if len(tail) == 1 and method == "GET":
            return reads.get_customer_project_handler
        if len(tail) == 1 and method == "PATCH":
            return writes.patch_customer_project_handler
        if len(tail) == 2 and tail[1] == "jeopardySummary" and method == "GET":
            return reads.get_jeopardy_summary_handler
        if len(tail) == 2 and tail[1] == "releaseView" and method == "GET":
            # add-project-hierarchy-model (task 2.3): the internal M2M
            # releaseView read (Cedar `readProjectReleaseView`, M2M-only).
            return reads.get_project_release_view_handler
        # add-pm-assignment-and-checklists (task 6.2): the ownership commands.
        if len(tail) == 2 and tail[1] == "claim" and method == "POST":
            return assignment.claim_customer_project_handler
        if len(tail) == 2 and tail[1] == "assign" and method == "POST":
            return assignment.assign_customer_project_handler
        if len(tail) == 2 and tail[1] == "transfer" and method == "POST":
            return assignment.transfer_customer_project_handler
        if len(tail) == 2 and tail[1] == "readyForExecution" and method == "POST":
            return assignment.mark_project_ready_for_execution_handler
        return None
    if resource == "unassignedQueue":
        # add-pm-assignment-and-checklists (task 6.2): the shared claim pool.
        if not tail and method == "GET":
            return assignment.list_unassigned_queue_handler
        return None
    if resource == "groupQueue":
        # assign-projects-through-user-groups (task 4.4): the group queue
        # read (contracts/openapi/project-management.yaml 1.6.0) — GET only.
        if not tail and method == "GET":
            return assignment.list_group_queue_handler
        return None
    if resource == "assignmentTarget":
        # assign-projects-through-user-groups (task 4.4): the eligible-target
        # read (contracts 1.6.0) — GET only.
        if not tail and method == "GET":
            return assignment.list_assignment_target_handler
        return None
    if resource == "projectAssignmentRule":
        # add-pm-assignment-and-checklists (task 6.3): the rule CRUD.
        if not tail:
            if method == "GET":
                return assignment.list_project_assignment_rule_handler
            if method == "POST":
                return assignment.create_project_assignment_rule_handler
            return None
        if len(tail) == 1:
            if method == "GET":
                return assignment.get_project_assignment_rule_handler
            if method == "PATCH":
                return assignment.patch_project_assignment_rule_handler
            if method == "DELETE":
                return assignment.delete_project_assignment_rule_handler
        return None
    if resource == "rolloutGroup":
        # add-project-hierarchy-model (task 2.1): the rollout-group reads and
        # commands (the literal command segments are matched on the 2-segment
        # tail; the parameterised ``{id}`` only on the 1-segment tail).
        if not tail:
            if method == "GET":
                return hierarchy.list_rollout_group_handler
            if method == "POST":
                return hierarchy.create_rollout_group_handler
            return None
        if len(tail) == 1:
            if method == "GET":
                return hierarchy.get_rollout_group_handler
            if method == "PATCH":
                return hierarchy.update_rollout_group_handler
            return None
        if len(tail) == 2 and method == "POST":
            if tail[1] == "assignManager":
                return hierarchy.assign_rollout_group_manager_handler
            if tail[1] == "assignSite":
                return hierarchy.assign_rollout_group_site_handler
            if tail[1] == "removeSite":
                return hierarchy.remove_rollout_group_site_handler
        return None
    if resource == "release":
        # add-project-hierarchy-model (task 2.2): the release reads and
        # commands (``POST /release/{id}/release`` shares the resource name as
        # a literal tail segment; it is matched on the 2-segment tail).
        if not tail:
            if method == "GET":
                return hierarchy.list_release_handler
            if method == "POST":
                return hierarchy.create_release_handler
            return None
        if len(tail) == 1 and method == "GET":
            return hierarchy.get_release_handler
        if len(tail) == 2 and method == "POST":
            if tail[1] == "addSite":
                return hierarchy.add_release_site_handler
            if tail[1] == "removeSite":
                return hierarchy.remove_release_site_handler
            if tail[1] == "release":
                return hierarchy.release_release_handler
        return None
    if resource == "order":
        # add-project-hierarchy-model (F-01/F-02): the internal order-scoped
        # release view (``getOrderProjectReleaseView``) resolving the
        # supplemented umbrella order's linked project through the order feed.
        if len(tail) == 2 and tail[1] == "releaseView" and method == "GET":
            return reads.get_order_project_release_view_handler
        return None
    if resource == "projectSite":
        if not tail and method == "GET":
            return reads.list_project_site_handler
        if len(tail) == 1 and method == "GET":
            return reads.get_project_site_handler
        return None
    if resource == "milestone":
        if not tail and method == "GET":
            return reads.list_milestone_handler
        if len(tail) == 1 and method == "GET":
            return reads.get_milestone_handler
        # add-four-date-model (task 4.7): the PM forecast override commands.
        if len(tail) == 2 and tail[1] == "forecastOverride":
            if method == "PUT":
                return overrides.set_milestone_forecast_override_handler
            if method == "DELETE":
                return overrides.clear_milestone_forecast_override_handler
        return None
    if resource == "siteService":
        # add-four-date-model (task 4.7): the forecast override command on a
        # site service (the ``project_order_item`` projection row uuid).
        if len(tail) == 2 and tail[1] == "forecastOverride":
            if method == "PUT":
                return overrides.set_site_service_forecast_override_handler
            if method == "DELETE":
                return overrides.clear_site_service_forecast_override_handler
        return None
    if resource == "raItem":
        if not tail and method == "GET":
            return reads.list_ra_item_handler
        if not tail and method == "POST":
            return writes.create_ra_item_handler
        if len(tail) == 1 and method == "GET":
            return reads.get_ra_item_handler
        if len(tail) == 1 and method == "PATCH":
            return writes.patch_ra_item_handler
        return None
    if resource == "projectTask":
        if not tail and method == "GET":
            return reads.list_project_task_handler
        if not tail and method == "POST":
            return writes.create_project_task_handler
        if len(tail) == 1 and method == "GET":
            return reads.get_project_task_handler
        if len(tail) == 1 and method == "PATCH":
            return writes.patch_project_task_handler
        # add-pm-assignment-and-checklists (task 6.5): the task actions.
        if len(tail) == 2 and tail[1] == "recall" and method == "POST":
            return workspace.recall_project_task_handler
        if len(tail) == 2 and tail[1] == "bypass" and method == "POST":
            return workspace.bypass_project_task_handler
        if len(tail) == 2 and tail[1] == "transfer" and method == "POST":
            return workspace.transfer_project_task_handler
        return None
    if resource == "projectChecklistTemplate":
        # add-pm-assignment-and-checklists (task 6.4): the template CRUD.
        if not tail:
            if method == "GET":
                return checklists.list_project_checklist_template_handler
            if method == "POST":
                return checklists.create_project_checklist_template_handler
            return None
        if len(tail) == 1:
            if method == "GET":
                return checklists.get_project_checklist_template_handler
            if method == "PATCH":
                return checklists.patch_project_checklist_template_handler
            if method == "DELETE":
                return checklists.delete_project_checklist_template_handler
        return None
    if resource == "projectChecklist":
        if not tail and method == "GET":
            return checklists.list_project_checklist_handler
        if len(tail) == 1 and method == "GET":
            return checklists.get_project_checklist_handler
        return None
    if resource == "projectChecklistItem":
        if not tail and method == "GET":
            return checklists.list_project_checklist_item_handler
        if len(tail) == 1 and method == "GET":
            return checklists.get_project_checklist_item_handler
        if len(tail) == 2 and tail[1] == "complete" and method == "POST":
            return checklists.complete_project_checklist_item_handler
        return None
    if resource == "projectAcceptance":
        # add-pm-assignment-and-checklists (task 6.4): the immutable acceptance
        # archive — reads + the always-409 patch/delete.
        if not tail and method == "GET":
            return checklists.list_project_acceptance_handler
        if len(tail) == 1:
            if method == "GET":
                return checklists.get_project_acceptance_handler
            if method == "PATCH":
                return checklists.patch_project_acceptance_handler
            if method == "DELETE":
                return checklists.delete_project_acceptance_handler
        return None
    if resource == "overdueTask":
        if not tail and method == "GET":
            return workspace.list_overdue_task_handler
        return None
    if resource == "myFollowUps":
        if not tail and method == "GET":
            return workspace.list_my_follow_ups_handler
        return None
    if resource == "appointment":
        if not tail and method == "GET":
            return reads.list_appointment_handler
        if not tail and method == "POST":
            return appointments.create_appointment_handler
        if len(tail) == 1 and method == "GET":
            return reads.get_appointment_handler
        if len(tail) == 1 and method == "PATCH":
            return appointments.patch_appointment_handler
        return None
    if resource == "statusReport":
        if not tail and method == "GET":
            return reads.list_status_report_handler
        if not tail and method == "POST":
            return reports.generate_status_report_handler
        if len(tail) == 1 and method == "GET":
            return reads.get_status_report_handler
        if len(tail) == 2 and tail[1] == "export" and method == "POST":
            return reports.export_status_report_handler
        return None
    if resource == "auditRecord":
        # The read-only audit-history collection (add-entity-audit-trail):
        # GET → the list handler; a write method is refused with a TMF-shaped
        # 405 (the operation is absent from the contracts — "no write
        # operation exists anywhere"; a refused operation writes nothing).
        if not tail:
            if method == "GET":
                return reads.list_audit_record_handler
            if method in ("POST", "PUT", "PATCH", "DELETE"):
                return _audit_record_write_refusal
        return None
    # add-project-documents-and-notes: the document resource. The literal
    # ``uploadIntent`` segment is matched BEFORE the parameterised ``{id}``
    # (design › Contracts — a literal can never shadow a parameter).
    if resource == "document":
        if tail == ["uploadIntent"] and method == "POST":
            return documents.create_document_upload_intent_handler
        if not tail:
            if method == "GET":
                return documents.list_document_handler
            if method == "POST":
                return documents.create_document_handler
            return None
        if len(tail) == 1 and method == "GET":
            return documents.get_document_handler
        if len(tail) == 2 and tail[1] == "versions" and method == "GET":
            return documents.list_document_version_handler
        if len(tail) == 3 and tail[1] == "versions" and method == "GET":
            return documents.get_document_version_handler
        if len(tail) == 2 and tail[1] == "content" and method == "POST":
            return documents.get_document_content_handler
        return None
    if resource == "documentType":
        if not tail and method == "GET":
            return documents.list_document_type_handler
        return None
    if resource == "documentUploadPolicy":
        if not tail and method == "GET":
            return documents.get_document_upload_policy_handler
        return None
    if resource == "documentRequirement":
        if not tail:
            if method == "GET":
                return documents.list_document_requirement_handler
            if method == "POST":
                return documents.create_document_requirement_handler
            return None
        if len(tail) == 1 and method == "DELETE":
            return documents.delete_document_requirement_handler
        return None
    if resource == "documentRequirementStatus":
        if not tail and method == "GET":
            return documents.get_document_requirement_status_handler
        return None
    if resource == "note":
        if not tail:
            if method == "GET":
                return notes.list_note_handler
            if method == "POST":
                return notes.create_note_handler
            return None
        if len(tail) == 1:
            if method == "GET":
                return notes.get_note_handler
            if method == "DELETE":
                return notes.delete_note_handler
        return None
    return None


def _audit_record_write_refusal(event: dict[str, Any], context: Any) -> dict[str, Any]:
    """The router-side TMF-shaped ``405`` for a write method on the read-only
    ``auditRecord`` collection (add-entity-audit-trail, design › Handlers /
    Error model).

    The API is an ANY-method proxy route, so ``POST``/``PUT``/``PATCH``/
    ``DELETE`` reach the handler and are refused here — **not** by the gateway
    default (a plain-body 405 could not satisfy the spec's "refused with a TMF
    ``Error`` body"). The operation is deliberately absent from the contracts
    (no write operation exists), so this is an explicit refusal, not a routed
    operation: it runs no handler, no auth, no idempotency and **writes
    nothing** (the entry set is unchanged — threat-model T-1 / V-1). The
    correlation id is echoed."""
    correlation_id = (
        resolve_correlation_id(_lowered_headers(event)) or new_correlation_id()
    )
    body = {
        "code": "405",
        "reason": "MethodNotAllowed",
        "message": (
            "The auditRecord collection is read-only; audit entries are "
            "append-only and written exclusively by the state-change "
            "transactions."
        ),
        "status": "405",
    }
    return {
        "statusCode": 405,
        "body": json.dumps(body),
        "headers": {
            "content-type": "application/json",
            "x-correlation-id": correlation_id,
        },
    }


def handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    """Lambda entry point: dispatch the request to its per-route handler.

    Each per-route handler is a full ``tmf_handler`` (authentication is
    required-by-default), so a known route always authenticates before any
    work. Only an unmatched route is answered here — a TMF-shaped 404 (it
    addresses no protected data).
    """
    path = _extract_path(event)
    method = _extract_method(event)

    route = _match_handler(path, method)
    if route is None:
        # The 404 still carries the request's correlation id (the factory
        # pattern): resolve it defensively (substitution, never echo).
        correlation_id = (
            resolve_correlation_id(_lowered_headers(event)) or new_correlation_id()
        )
        status, body = tmf_error_response(TmfApiError(TmfErrorKind.NOT_FOUND))
        return {
            "statusCode": status,
            "body": json.dumps(body),
            "headers": {
                "content-type": "application/json",
                "x-correlation-id": correlation_id,
            },
        }
    return route(event, context)

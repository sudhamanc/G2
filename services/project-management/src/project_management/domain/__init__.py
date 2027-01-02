"""Pure domain logic for project-management (design §1/§3 — task 3.1).

No I/O here — every function is a plain, unit-testable transformation:

- the **RAID/task state machines** (``raItem`` ``open → inProgress → closed``,
  ``projectTask`` ``open → inProgress → completed``; a forward skip is
  allowed — the spec's "risk raised and closed" patches ``open → closed``
  directly; terminal statuses reject **any** further transition with a 409
  ``StateConflict``, resource unchanged — T10);
- the **server-side ``transitions`` entry** ``{from, to, at, by}`` built from
  the authenticated principal, never accepted from the payload (T10);
- the **closed create/patch payload rules**: the patchable sets pinned per
  resource (``name/description/state`` for the project;
  ``title/description/owner/dueDate/status`` for RAID/task); a non-patchable
  key (``id``/``customerExternalId``/``externalId``/``source``/…) is a 400
  naming the key (T3);
- the **roll-up rules** (pure): the per-site status roll-up (cancelled items
  shown as cancelled and excluded from the active roll-up), the milestone
  achievement (all items in a final successful state — D7) and the milestone
  jeopardy roll-up (any item in jeopardy → milestone in jeopardy, the reason
  naming **only the item id** — T6);
- the **jeopardy forward-seam payload validation** (the pinned shape
  ``{orderId, orderItemId, jeopardy, reason, at}`` — malformed → permanent
  ack, T6);
- the **TMF error-mapping rules** (design §9) as factory functions.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from galaxy_common.tmf import TmfApiError, TmfErrorKind

__all__ = [
    "APPOINTMENT_FIELDS",
    "APPOINTMENT_REQUIRED",
    "ASSIGNMENT_TARGET_FIELDS",
    "ASSIGNMENT_TARGET_REQUIRED",
    "CUSTOMER_PROJECT_FIELDS",
    "CUSTOMER_PROJECT_PATCHABLE",
    "CUSTOMER_PROJECT_REQUIRED",
    "DOCUMENT_FIELDS",
    "DOCUMENT_REQUIRED",
    "DOCUMENT_REQUIREMENT_FIELDS",
    "DOCUMENT_REQUIREMENT_REQUIRED",
    "DOCUMENT_VERSION_FIELDS",
    "DOCUMENT_VERSION_REQUIRED",
    "GROUP_QUEUE_ENTRY_FIELDS",
    "GROUP_QUEUE_ENTRY_REQUIRED",
    "MILESTONE_FIELDS",
    "MILESTONE_REQUIRED",
    "NOTE_FIELDS",
    "NOTE_REQUIRED",
    "OVERDUE_TASK_FIELDS",
    "OVERDUE_TASK_REQUIRED",
    "PROJECT_ACCEPTANCE_FIELDS",
    "PROJECT_ACCEPTANCE_REQUIRED",
    "PROJECT_ASSIGNMENT_RULE_FIELDS",
    "PROJECT_ASSIGNMENT_RULE_REQUIRED",
    "PROJECT_CHECKLIST_FIELDS",
    "PROJECT_CHECKLIST_ITEM_FIELDS",
    "PROJECT_CHECKLIST_ITEM_REQUIRED",
    "PROJECT_CHECKLIST_REQUIRED",
    "PROJECT_CHECKLIST_TEMPLATE_FIELDS",
    "PROJECT_CHECKLIST_TEMPLATE_REQUIRED",
    "PROJECT_SITE_FIELDS",
    "PROJECT_SITE_REQUIRED",
    "PROJECT_TASK_FIELDS",
    "PROJECT_TASK_PATCHABLE",
    "PROJECT_TASK_REQUIRED",
    "RA_ITEM_FIELDS",
    "RA_ITEM_PATCHABLE",
    "RA_ITEM_REQUIRED",
    "RA_STATUSES",
    "RA_TYPES",
    "STATUS_REPORT_FIELDS",
    "STATUS_REPORT_REQUIRED",
    "TASK_STATUSES",
    "UNASSIGNED_QUEUE_ENTRY_FIELDS",
    "UNASSIGNED_QUEUE_ENTRY_REQUIRED",
    "JeopardySignal",
    "assignment_target_entry_to_resource",
    "file_too_large",
    "forbidden_note_delete",
    "forbidden_requirement_config",
    "group_queue_entry_to_resource",
    "is_permanent",
    "milestone_achievable",
    "milestone_jeopardy",
    "not_found",
    "policy_unavailable",
    "ra_allowed_transitions",
    "rollup_site_status",
    "scope_target_not_in_project",
    "secret_pattern_content",
    "state_conflict",
    "task_allowed_transitions",
    "transition_entry",
    "unknown_document_type",
    "unsupported_mime_type",
    "upload_not_found",
    "upstream_unavailable",
    "validate_jeopardy_payload",
    "validate_patch_keys",
    "validate_ra_transition",
    "validate_task_transition",
    "validate_transition",
]

#: The RAID item statuses (contract › RaItem.status) and the task statuses
#: (contract › ProjectTask.status).
RA_STATUSES: tuple[str, ...] = ("open", "inProgress", "closed")
TASK_STATUSES: tuple[str, ...] = ("open", "inProgress", "completed")

#: The RAID types (contract › RaItem.raType).
RA_TYPES: tuple[str, ...] = ("risk", "assumption", "issue", "dependency")

#: The terminal statuses (T10 — no further transition out of them).
_RA_TERMINAL = frozenset({"closed"})
_TASK_TERMINAL = frozenset({"completed"})

#: The allowed forward transitions (the linear chain plus the forward skip —
#: the spec's "risk raised and closed" patches ``open → closed`` directly).
_RA_TRANSITIONS: dict[str, frozenset[str]] = {
    "open": frozenset({"inProgress", "closed"}),
    "inProgress": frozenset({"closed"}),
    "closed": frozenset(),
}
_TASK_TRANSITIONS: dict[str, frozenset[str]] = {
    "open": frozenset({"inProgress", "completed"}),
    "inProgress": frozenset({"completed"}),
    "completed": frozenset(),
}

#: The patchable sets pinned per resource (T3 — every other key, notably the
#: non-patchable ``id`` / ``customerExternalId`` / ``externalId`` / ``source``
#: / ``raType`` / ``customerProjectId`` / ``siteId`` / ``transitions``, is a
#: 400 naming the key).
CUSTOMER_PROJECT_PATCHABLE = frozenset({"name", "description", "state"})
RA_ITEM_PATCHABLE = frozenset({"title", "description", "owner", "dueDate", "status"})
PROJECT_TASK_PATCHABLE = frozenset(
    {"title", "description", "owner", "dueDate", "status"}
)

#: The ``fields=`` allow-lists (contract › the five resource schemas — every
#: attribute; an unknown attribute is a 400).
CUSTOMER_PROJECT_FIELDS = frozenset(
    {
        "id",
        "href",
        "@type",
        "@baseType",
        "@schemaLocation",
        "externalId",
        "name",
        "description",
        "customerExternalId",
        "state",
        "source",
        # add-pm-assignment-and-checklists (M01; contract ›
        # CustomerProjectFields): the ownership + readiness attributes.
        "ownerUserId",
        # assign-projects-through-user-groups (task 4.1; contract ›
        # CustomerProjectFields 1.6.0): the group owner and the resolved owner
        # label (the label is a read-time directory value, never stored).
        "ownerGroupId",
        "ownerGroupName",
        "ownerDisplayName",
        "executionReadiness",
        "createdDate",
        "lastUpdated",
    }
)
PROJECT_SITE_FIELDS = frozenset(
    {
        "id",
        "href",
        "@type",
        "@baseType",
        "@schemaLocation",
        "customerProjectId",
        "siteCode",
        "siteName",
        "rolledUpStatus",
        "services",
        "lastUpdated",
    }
)
MILESTONE_FIELDS = frozenset(
    {
        "id",
        "href",
        "@type",
        "@baseType",
        "@schemaLocation",
        "customerProjectId",
        "orderId",
        "name",
        "dueDate",
        "state",
        "jeopardy",
        "jeopardyReason",
        "achievedDate",
        "createdDate",
        "lastUpdated",
    }
)
RA_ITEM_FIELDS = frozenset(
    {
        "id",
        "href",
        "@type",
        "@baseType",
        "@schemaLocation",
        "customerProjectId",
        "siteId",
        "raType",
        "title",
        "description",
        "owner",
        "status",
        "dueDate",
        "transitions",
        "createdDate",
        "lastUpdated",
    }
)
PROJECT_TASK_FIELDS = frozenset(
    {
        "id",
        "href",
        "@type",
        "@baseType",
        "@schemaLocation",
        "customerProjectId",
        "siteId",
        "title",
        "description",
        "owner",
        # assign-projects-through-user-groups (task 4.1; contract ›
        # ProjectTaskFields 1.6.0): the resolved owner display label.
        "ownerDisplayName",
        "status",
        "dueDate",
        "transitions",
        "createdDate",
        "lastUpdated",
    }
)

#: The contract ``required`` attributes (identity ``id``/``href``/``@type``
#: excluded) per resource — the product-ordering convention: identity +
#: required fields always survive the ``fields=`` projection, so a
#: ``fields=`` selection can never produce a response that violates the
#: schema's ``required`` list (PM-DEFECT-1).
CUSTOMER_PROJECT_REQUIRED = frozenset({"name", "customerExternalId", "state", "source"})
PROJECT_SITE_REQUIRED = frozenset(
    {"customerProjectId", "siteCode", "siteName", "rolledUpStatus"}
)
MILESTONE_REQUIRED = frozenset(
    {"customerProjectId", "orderId", "dueDate", "state", "jeopardy"}
)
RA_ITEM_REQUIRED = frozenset(
    {"customerProjectId", "raType", "title", "owner", "status"}
)
#: ``ProjectTask.owner`` is nullable and not in the contract's ``required``
#: list (a task on an unassigned project has no owner — m-2758).
PROJECT_TASK_REQUIRED = frozenset({"customerProjectId", "title", "status"})

#: add-project-reporting-and-appointments (design › §1): the ``appointment``
#: and ``statusReport`` ``fields=`` allow-lists (contract ›
#: AppointmentFields / StatusReportFields — every attribute; an unknown
#: attribute is a 400) and the contract ``required`` attributes (identity
#: excluded) of the two resources.
APPOINTMENT_FIELDS = frozenset(
    {
        "id",
        "href",
        "@type",
        "@baseType",
        "@schemaLocation",
        "customerProjectId",
        "siteId",
        "category",
        "description",
        "status",
        "validFor",
        "relatedParty",
        "relatedPlace",
        "relatedEntity",
        "transitions",
        "createdDate",
        "lastUpdated",
    }
)
APPOINTMENT_REQUIRED = frozenset({"customerProjectId", "status", "validFor"})

STATUS_REPORT_FIELDS = frozenset(
    {
        "id",
        "href",
        "@type",
        "@baseType",
        "@schemaLocation",
        "customerProjectId",
        "generatedAt",
        "snapshot",
    }
)
STATUS_REPORT_REQUIRED = frozenset({"customerProjectId", "generatedAt", "snapshot"})

#: add-project-documents-and-notes (contract › Document / DocumentVersion /
#: Note / DocumentRequirement): the ``fields=`` allow-lists (every attribute;
#: an unknown attribute is a 400) and the contract ``required`` attributes
#: (identity excluded) of the four resources.
DOCUMENT_FIELDS = frozenset(
    {
        "id",
        "href",
        "@type",
        "@baseType",
        "@schemaLocation",
        "name",
        "description",
        "documentType",
        "mimeType",
        "version",
        "relatedParty",
        "customerProjectId",
        "siteId",
        "orderId",
        "fileName",
        "sizeBytes",
        "createdDate",
        "lastUpdated",
    }
)
DOCUMENT_REQUIRED = frozenset(
    {
        "name",
        "documentType",
        "mimeType",
        "version",
        "relatedParty",
        "customerProjectId",
        "createdDate",
        "lastUpdated",
    }
)
DOCUMENT_VERSION_FIELDS = frozenset(
    {
        "id",
        "href",
        "@type",
        "@baseType",
        "@schemaLocation",
        "version",
        "fileName",
        "mimeType",
        "sizeBytes",
        "author",
        "createdDate",
        "current",
    }
)
DOCUMENT_VERSION_REQUIRED = frozenset(
    {"version", "fileName", "mimeType", "sizeBytes", "author", "createdDate", "current"}
)
NOTE_FIELDS = frozenset(
    {
        "id",
        "href",
        "@type",
        "@baseType",
        "@schemaLocation",
        "text",
        "author",
        "createdAt",
        "customerProjectId",
        "siteId",
        "orderId",
    }
)
NOTE_REQUIRED = frozenset({"text", "author", "createdAt", "customerProjectId"})
DOCUMENT_REQUIREMENT_FIELDS = frozenset(
    {
        "id",
        "href",
        "@type",
        "@baseType",
        "@schemaLocation",
        "productSpecificationRef",
        "documentType",
        "enabled",
        "createdDate",
    }
)
DOCUMENT_REQUIREMENT_REQUIRED = frozenset(
    {"productSpecificationRef", "documentType", "enabled", "createdDate"}
)

#: add-pm-assignment-and-checklists — the ``fields=`` allow-lists (contract ›
#: UnassignedQueueEntryFields / ProjectAssignmentRuleFields /
#: ProjectChecklistTemplateFields / ProjectChecklistFields /
#: ProjectChecklistItemFields / ProjectAcceptanceFields / OverdueTaskFields —
#: the schema's attribute enum; an unknown attribute is a 400) and the
#: contract ``required`` attributes (identity excluded) of the seven resources.
#: ``apply_fields`` always keeps identity + required so a selection can never
#: produce a schema-violating response.
UNASSIGNED_QUEUE_ENTRY_FIELDS = frozenset(
    {
        "id",
        "href",
        "@type",
        "name",
        "description",
        "customerExternalId",
        "state",
        "executionReadiness",
        "createdDate",
        "lastUpdated",
    }
)
UNASSIGNED_QUEUE_ENTRY_REQUIRED = frozenset(
    {"name", "customerExternalId", "state", "createdDate"}
)
PROJECT_ASSIGNMENT_RULE_FIELDS = frozenset(
    {
        "id",
        "href",
        "@type",
        "@baseType",
        "@schemaLocation",
        "priority",
        "customerExternalId",
        "targetUserId",
        # assign-projects-through-user-groups (task 4.1; contract ›
        # ProjectAssignmentRuleFields 1.6.0): the group target column.
        "targetGroupId",
        "active",
    }
)
#: ``targetUserId`` is nullable and no longer required (contract ›
#: ProjectAssignmentRule 1.6.0: exactly one of the two target columns is set).
PROJECT_ASSIGNMENT_RULE_REQUIRED = frozenset(
    {"priority", "customerExternalId", "active"}
)
PROJECT_CHECKLIST_TEMPLATE_FIELDS = frozenset(
    {
        "id",
        "href",
        "@type",
        "@baseType",
        "@schemaLocation",
        "kind",
        "name",
        "priority",
        "active",
        "items",
    }
)
PROJECT_CHECKLIST_TEMPLATE_REQUIRED = frozenset({"kind", "name", "active", "items"})
PROJECT_CHECKLIST_FIELDS = frozenset(
    {
        "id",
        "href",
        "@type",
        "@baseType",
        "@schemaLocation",
        "customerProjectId",
        "kind",
        "templateId",
        "createdDate",
    }
)
PROJECT_CHECKLIST_REQUIRED = frozenset({"customerProjectId", "kind", "createdDate"})
PROJECT_CHECKLIST_ITEM_FIELDS = frozenset(
    {
        "id",
        "href",
        "@type",
        "@baseType",
        "@schemaLocation",
        "projectChecklistId",
        "itemKey",
        "label",
        "mandatory",
        "state",
        "assignedToUserId",
        "completedByUserId",
        "completedAt",
    }
)
PROJECT_CHECKLIST_ITEM_REQUIRED = frozenset(
    {"projectChecklistId", "label", "mandatory", "state"}
)
PROJECT_ACCEPTANCE_FIELDS = frozenset(
    {
        "id",
        "href",
        "@type",
        "@baseType",
        "@schemaLocation",
        "customerProjectId",
        "acceptedByUserId",
        "acceptedAt",
        "evidenceReference",
    }
)
PROJECT_ACCEPTANCE_REQUIRED = frozenset(
    {"customerProjectId", "acceptedByUserId", "acceptedAt"}
)
OVERDUE_TASK_FIELDS = frozenset(
    {
        "id",
        "href",
        "@type",
        "title",
        "status",
        "owner",
        # assign-projects-through-user-groups (task 4.1; contract ›
        # OverdueTaskFields 1.6.0): the resolved owner display label.
        "ownerDisplayName",
        "customerProjectId",
        "customerExternalId",
        "dueDate",
        "daysPastDue",
    }
)
OVERDUE_TASK_REQUIRED = frozenset(
    {"title", "status", "customerProjectId", "dueDate", "daysPastDue"}
)

#: assign-projects-through-user-groups (task 4.1; contract ›
#: GroupQueueEntryFields / AssignmentTargetFields 1.6.0): the two new reads'
#: ``fields=`` allow-lists and contract ``required`` attributes (the REQUIRED
#: sets exclude the identity fields — ``apply_fields`` always keeps
#: ``id``/``href``/``@type``).
GROUP_QUEUE_ENTRY_FIELDS = frozenset(
    {
        "id",
        "href",
        "@type",
        "name",
        "description",
        "customerExternalId",
        "state",
        "executionReadiness",
        "ownerGroupId",
        "ownerGroupName",
        "ownerDisplayName",
        "createdDate",
        "lastUpdated",
    }
)
GROUP_QUEUE_ENTRY_REQUIRED = frozenset(
    {
        "name",
        "customerExternalId",
        "state",
        "ownerGroupId",
        "ownerGroupName",
        "createdDate",
    }
)
ASSIGNMENT_TARGET_FIELDS = frozenset({"id", "kind", "displayName", "userGroups"})
ASSIGNMENT_TARGET_REQUIRED = frozenset({"id", "kind", "displayName"})

#: The order states that are cancelled (excluded from the active roll-up —
#: the spec's cancellation scenario).
_CANCELLED_STATES = frozenset({"cancelled"})
#: The order states that are final failures (do not contribute to achievement).
_FAILED_STATES = frozenset({"failed", "rejected"})
#: The order states that are final successes (D7 — the achievement input).
_FINAL_SUCCESS_STATES = frozenset({"completed"})
#: The order states before execution starts.
_PRE_EXECUTION_STATES = frozenset({"pending", "held", "acknowledged"})


# --------------------------------------------------------------------------
# State machines (T10)
# --------------------------------------------------------------------------


def ra_allowed_transitions(status: str) -> frozenset[str]:
    """The statuses a ``raItem`` may move to from ``status`` (empty when the
    status is terminal or unknown)."""
    return _RA_TRANSITIONS.get(status, frozenset())


def task_allowed_transitions(status: str) -> frozenset[str]:
    """The statuses a ``projectTask`` may move to from ``status``."""
    return _TASK_TRANSITIONS.get(status, frozenset())


def validate_transition(
    *, current: str, target: str, machine: dict[str, frozenset[str]], resource: str
) -> None:
    """Raise a 409 ``StateConflict`` when ``current → target`` is not allowed
    (the resource is unchanged — T10). A same-status patch is a no-op (not a
    transition; the caller emits no event)."""
    if current == target:
        return
    allowed = machine.get(current, frozenset())
    if target not in allowed:
        raise state_conflict(
            f"{resource}: transition '{current}' → '{target}' is not allowed"
        )


def validate_ra_transition(*, current: str, target: str) -> None:
    """The ``raItem`` state-machine gate (T10)."""
    validate_transition(
        current=current, target=target, machine=_RA_TRANSITIONS, resource="raItem"
    )


def validate_task_transition(*, current: str, target: str) -> None:
    """The ``projectTask`` state-machine gate (T10)."""
    validate_transition(
        current=current,
        target=target,
        machine=_TASK_TRANSITIONS,
        resource="projectTask",
    )


def transition_entry(
    *, from_status: str | None, to_status: str, at: datetime, by: str
) -> dict[str, Any]:
    """The server-side ``transitions`` entry ``{from, to, at, by}`` (D9).

    ``by`` is the **authenticated principal** (the verified caller's subject)
    — never accepted from the payload (T10). The creation entry carries no
    ``from`` (the contract's ``RaTransition.from`` is optional)."""
    entry: dict[str, Any] = {"to": to_status, "at": at.isoformat(), "by": by}
    if from_status is not None:
        entry["from"] = from_status
    return entry


# --------------------------------------------------------------------------
# Closed payload rules (T3)
# --------------------------------------------------------------------------


def validate_patch_keys(body: dict[str, Any], patchable: frozenset[str]) -> None:
    """Reject a PATCH carrying a key outside the pinned patchable set with a
    400 naming the key (T3). The create/patch Pydantic models are closed
    (``extra='forbid'``); this names the offender deterministically (the
    Pydantic extra-input message does not)."""
    for key in body:
        if key not in patchable:
            raise invalid_input(f"field '{key}' is not patchable")


# --------------------------------------------------------------------------
# Roll-up rules (pure — design §3)
# --------------------------------------------------------------------------


def rollup_site_status(states: Sequence[str]) -> str:
    """The per-site rolled-up status from the item states of the orders
    covering the site.

    Cancelled items are shown as cancelled and **excluded from the active
    roll-up** (the spec's cancellation scenario): a site whose every item is
    cancelled rolls up to ``cancelled``. Otherwise: any final failure →
    ``failed``; all final successes → ``completed``; all pre-execution →
    ``pending``; anything else (execution under way) → ``inProgress``. An
    empty site rolls up to ``pending``.
    """
    if not states:
        return "pending"
    active = [state for state in states if state not in _CANCELLED_STATES]
    if not active:
        return "cancelled"
    if any(state in _FAILED_STATES for state in active):
        return "failed"
    if all(state in _FINAL_SUCCESS_STATES for state in active):
        return "completed"
    if all(state in _PRE_EXECUTION_STATES for state in active):
        return "pending"
    return "inProgress"


def milestone_achievable(states: Sequence[str]) -> bool:
    """True when every item of the milestone's order is in a final successful
    state (D7). A cancelled / failed order's items do not contribute to
    achievement — the milestone stays ``pending``."""
    return bool(states) and all(state in _FINAL_SUCCESS_STATES for state in states)


@dataclass(frozen=True)
class JeopardySignal:
    """The validated orchestration jeopardy signal (the pinned forward-seam
    shape — D5/T6)."""

    order_id: str
    order_item_id: str
    jeopardy: bool
    reason: str | None
    at: str | None


#: The stored jeopardy reason is capped and stripped of control characters
#: (S-1 — the raw external signal string is never stored verbatim; a future
#: surface that exposes item-level reasons inherits a bounded, safe value).
_JEOPARDY_REASON_MAX_LEN = 500


def _normalize_jeopardy_reason(reason: str) -> str:
    """Strip control characters and cap the length (S-1)."""
    cleaned = "".join(ch for ch in reason if ord(ch) >= 32 and ord(ch) != 127)
    return cleaned[:_JEOPARDY_REASON_MAX_LEN]


def validate_jeopardy_payload(payload: Any) -> JeopardySignal:
    """Validate the pinned payload shape ``{orderId, orderItemId, jeopardy,
    reason, at}`` **before applying** (T6 — a malformed signal is a permanent
    ack, never a partial write). The consumer branches on the payload, not the
    event name (design › Open Questions)."""
    if not isinstance(payload, dict):
        raise invalid_input("jeopardy signal payload must be a JSON object")
    order_id = payload.get("orderId")
    order_item_id = payload.get("orderItemId")
    jeopardy = payload.get("jeopardy")
    reason = payload.get("reason")
    at = payload.get("at")
    if not isinstance(order_id, str) or not order_id:
        raise invalid_input("jeopardy signal requires a non-empty orderId")
    if not isinstance(order_item_id, str) or not order_item_id:
        raise invalid_input("jeopardy signal requires a non-empty orderItemId")
    if not isinstance(jeopardy, bool):
        raise invalid_input("jeopardy signal requires a boolean jeopardy")
    if reason is not None and not isinstance(reason, str):
        raise invalid_input("jeopardy signal reason must be a string")
    if at is not None and not isinstance(at, str):
        raise invalid_input("jeopardy signal at must be a string")
    return JeopardySignal(
        order_id=order_id,
        order_item_id=order_item_id,
        jeopardy=jeopardy,
        reason=_normalize_jeopardy_reason(reason) if reason is not None else None,
        at=at,
    )


#: Separates the child order id from its item id in a mirrored umbrella item key
#: (``<childOrderId>::<itemId>``; add-project-hierarchy-model).
MIRROR_SEP = "::"


def milestone_jeopardy(
    items: Sequence[dict[str, Any]],
) -> tuple[bool, str | None]:
    """The milestone's jeopardy rolled up from its order items' rows (T6 —
    recompute from the projection, never trust a raw signal).

    Any underlying item in jeopardy → the milestone is in jeopardy with the
    reason naming **only the item id** (an umbrella order's mirrored item names
    the child item id, without the mirror prefix); all recovered / complete →
    jeopardy clears (``(False, None)``)."""
    for item in items:
        if item.get("jeopardy"):
            item_id = str(item.get("order_item_id", "")).rsplit(MIRROR_SEP, 1)[-1]
            return True, f"order item {item_id} in jeopardy"
    return False, None


# --------------------------------------------------------------------------
# Consumer error classification (design §3)
# --------------------------------------------------------------------------

#: The status classes that are **permanent** (retrying cannot help).
_PERMANENT_STATUSES = frozenset({400, 401, 403, 404, 409})


def is_permanent(exc: BaseException) -> bool:
    """True when the exception is a permanent (400-class) rejection; a
    ``TmfApiError`` whose status is 400/401/403/404/409 is permanent (log +
    ack), everything else — 503 dependency/policy/OCC, an unexpected 500, a
    connection error — is transient (batch item failure → redelivery → DLQ
    after 5)."""
    if isinstance(exc, TmfApiError):
        return exc.kind.value in _PERMANENT_STATUSES
    return False


# --------------------------------------------------------------------------
# Shared helpers
# --------------------------------------------------------------------------


def without_none(resource: dict[str, Any]) -> dict[str, Any]:
    """Drop ``None``-valued attributes from a TMF resource (the platform
    convention — the contracts declare optional attributes as non-nullable;
    an absent attribute is **omitted**, never emitted as ``null``)."""
    return {key: value for key, value in resource.items() if value is not None}


def iso(value: Any) -> str | None:
    """A timestamp (or any value) as an ISO string, ``None`` passthrough."""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)


# --------------------------------------------------------------------------
# assign-projects-through-user-groups (task 4.1): the GroupQueueEntry and
# AssignmentTargetEntry resource builders (contract › project-management.yaml
# 1.6.0). Pure mappings: the owner label is resolved by the caller from the
# identity directory and passed in (a missing directory row falls back to the
# identifier — RR-1).
# --------------------------------------------------------------------------


def group_queue_entry_to_resource(
    row: dict[str, Any],
    base_path: str,
    *,
    owner_group_name: str | None = None,
) -> dict[str, Any]:
    """The ``GroupQueueEntry`` resource (contract › GroupQueueEntry) — the
    summary-only entry of a user group's queue: project id, name, description,
    customer reference, state, readiness, the owning group's id and name (the
    label ``ownerDisplayName`` equals the group's name; a missing directory row
    falls back to the group id) and timestamps, with **no sites, tasks or
    other project detail**."""
    resource_id = str(row["id"])
    group_id = str(row["owner_group_id"])
    label = owner_group_name or group_id
    return without_none(
        {
            "id": resource_id,
            "href": f"{base_path}/customerProject/{resource_id}",
            "@type": "GroupQueueEntry",
            "name": row["name"],
            "description": row.get("description"),
            "customerExternalId": row["customer_external_id"],
            "state": row["state"],
            "executionReadiness": row.get("execution_readiness") or "pending",
            "ownerGroupId": group_id,
            "ownerGroupName": label,
            "ownerDisplayName": label,
            "createdDate": iso(row.get("created_at")),
            "lastUpdated": iso(row.get("updated_at")),
        }
    )


def assignment_target_entry_to_resource(
    *,
    target_id: str,
    kind: str,
    display_name: str,
    user_groups: Sequence[tuple[str, str]] = (),
) -> dict[str, Any]:
    """The ``AssignmentTargetEntry`` resource (contract › AssignmentTargetEntry).

    ``kind`` is ``person`` (``target_id`` = the user identifier sent as
    ``targetOwner``; ``user_groups`` = the ``(id, name)`` pairs of the groups
    the person belongs to, omitted when empty) or ``group`` (``target_id`` =
    the user group id sent as ``targetGroupId``; no ``userGroups``)."""
    resource: dict[str, Any] = {
        "id": target_id,
        "kind": kind,
        "displayName": display_name,
    }
    if user_groups:
        resource["userGroups"] = [
            {"id": group_id, "name": group_name} for group_id, group_name in user_groups
        ]
    return resource


# --------------------------------------------------------------------------
# TMF error-mapping rules (design §9)
# --------------------------------------------------------------------------


def invalid_input(message: str) -> TmfApiError:
    """400 ``InvalidInput`` — the message names the offending field/reference."""
    return TmfApiError(TmfErrorKind.VALIDATION, reason="InvalidInput", message=message)


def not_found(resource: str, identifier: str) -> TmfApiError:
    """404 ``NotFound`` — the message **names the id**; nothing invented."""
    return TmfApiError(
        TmfErrorKind.NOT_FOUND,
        message=f"No {resource} with id '{identifier}'",
    )


def forbidden(message: str = "Access denied by policy") -> TmfApiError:
    """403 ``Forbidden`` — a Cedar deny (the helper audits it); no item data."""
    return TmfApiError(TmfErrorKind.AUTHORIZATION, message=message)


def state_conflict(message: str) -> TmfApiError:
    """409 ``StateConflict`` — the state machine rejects the transition; the
    resource is unchanged (T10)."""
    return TmfApiError(
        TmfErrorKind.STATE_CONFLICT, reason="StateConflict", message=message
    )


def service_unavailable() -> TmfApiError:
    """503 ``ServiceUnavailable`` — OCC retries exhausted."""
    return TmfApiError(
        TmfErrorKind.DOWNSTREAM_UNAVAILABLE,
        reason="ServiceUnavailable",
        message="The service is temporarily unavailable; retry",
    )


# --------------------------------------------------------------------------
# add-project-documents-and-notes — the LLD error-model reasons (task 4.5).
#
# ``code`` stays the HTTP status string (the delivered convention); each reason
# names the offending field/limit in the message. The no-error-leak guarantee:
# messages never contain S3 keys beyond the caller's own uploadId context,
# presigned URLs, Cedar internals or stack traces.
# --------------------------------------------------------------------------


def file_too_large(max_bytes: int) -> TmfApiError:
    """400 ``FileTooLarge`` — the message names the configured limit (the
    oversized-file scenario)."""
    return TmfApiError(
        TmfErrorKind.VALIDATION,
        reason="FileTooLarge",
        message=f"file exceeds the configured maximum of {max_bytes} bytes",
    )


def unsupported_mime_type(mime_type: str) -> TmfApiError:
    """400 ``UnsupportedMimeType`` — the message names the disallowed type
    (the disallowed-type scenario)."""
    return TmfApiError(
        TmfErrorKind.VALIDATION,
        reason="UnsupportedMimeType",
        message=f"MIME type '{mime_type}' is not in the configured allow-list",
    )


def unknown_document_type(document_type: str) -> TmfApiError:
    """400 ``UnknownDocumentType`` — the message names the invalid type (the
    unknown/missing-type scenarios)."""
    return TmfApiError(
        TmfErrorKind.VALIDATION,
        reason="UnknownDocumentType",
        message=f"document type '{document_type}' is not in the configured vocabulary",
    )


def scope_target_not_in_project(target: str) -> TmfApiError:
    """400 ``ScopeTargetNotInProject`` — a ``siteId``/``orderId`` that does not
    belong to the named project (documents and notes; intent, confirm and the
    status query)."""
    return TmfApiError(
        TmfErrorKind.VALIDATION,
        reason="ScopeTargetNotInProject",
        message=f"'{target}' does not belong to the named customer project",
    )


def upload_not_found() -> TmfApiError:
    """400 ``UploadNotFound`` — a confirm references an unknown/expired
    ``uploadId`` (the staging object is gone); the message asks for a re-intent
    (protocol hygiene — the ``uploadId`` is client input, not a resource URL)."""
    return TmfApiError(
        TmfErrorKind.VALIDATION,
        reason="UploadNotFound",
        message="the staged upload was not found or has expired; re-request an "
        "upload intent",
    )


def secret_pattern_content(field: str | None = None) -> TmfApiError:
    """400 ``SecretPatternContent`` — user-controlled content (note ``text``;
    document ``name``/``description``/``fileName``) matched the platform
    outbox secret guard (``galaxy_common.secrets.assert_no_secrets``,
    fail-closed). The transaction rolls back: nothing is stored and no event
    is published (board m-2245 — decision (b); the guard itself is unchanged,
    only this status mapping is local to the handlers).

    The no-error-leak guarantee extends to this reason: the message names the
    offending **field only** — it never echoes the offending value and never
    discloses the guard's pattern match, so the error cannot be used to probe
    the secret-pattern list. ``field`` is ``None`` only for the (unreachable
    in practice) case where the guard fired on a system-generated envelope
    field rather than user content — then no user field can be named
    honestly."""
    if field is not None:
        message = (
            f"field '{field}' was rejected by the platform secret guard; "
            "the content was not stored and no event was published"
        )
    else:
        message = (
            "the request content was rejected by the platform secret guard; "
            "nothing was stored and no event was published"
        )
    return TmfApiError(
        TmfErrorKind.VALIDATION, reason="SecretPatternContent", message=message
    )


def upstream_unavailable() -> TmfApiError:
    """503 ``UpstreamUnavailable`` — the product-ordering read-forward failed
    or timed out in ``getDocumentRequirementStatus``. **Never** an empty or
    false-satisfied status (the fail-closed gate; #15 m-1526)."""
    return TmfApiError(
        TmfErrorKind.DOWNSTREAM_UNAVAILABLE,
        reason="UpstreamUnavailable",
        message="the required-document status could not be computed; retry",
    )


def policy_unavailable() -> TmfApiError:
    """503 ``PolicyUnavailable`` — the SSM upload policy is unreadable on a
    cold environment (no last-known-good). Upload operations refuse; **never**
    accept an unvalidated upload (fail closed)."""
    return TmfApiError(
        TmfErrorKind.DOWNSTREAM_UNAVAILABLE,
        reason="PolicyUnavailable",
        message="the document upload policy is unavailable; retry",
    )


def forbidden_note_delete() -> TmfApiError:
    """403 ``Forbidden`` — a non-author, non-admin note delete (the spec's
    "non-author cannot delete" scenario); the note still exists."""
    return TmfApiError(
        TmfErrorKind.AUTHORIZATION,
        message="only the author or an unrestricted administrator may delete this note",
    )


def forbidden_requirement_config() -> TmfApiError:
    """403 ``Forbidden`` — a non-unrestricted-admin caller on the
    requirement-configuration surface (platform-wide configuration, no customer
    context)."""
    return TmfApiError(
        TmfErrorKind.AUTHORIZATION,
        message="required-document configuration is restricted to an "
        "unrestricted administrator",
    )

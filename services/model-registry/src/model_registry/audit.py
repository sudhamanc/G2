"""The two audit handlers (design §8, D10 — task 4.4).

``listRegistryAuditEntry`` / ``getRegistryAuditEntry`` — Cedar
``readModelRegistryAudit``, **admin-only**: a non-admin is ``403`` and **no
records are returned** (T-7 — the gate runs before any query). Newest first;
filters ``targetType`` / ``targetId`` / ``action``; paging + totals headers.
Entries show actor, actor kind, action, target, changed fields (old/new
stringified — a ``secretReference`` change records the old/new **reference
identifiers**, never a value — T-6) and the correlation id (T-11).
"""

from __future__ import annotations

from galaxy_common import TmfRequest, TmfResponse, db, tmf_handler
from galaxy_common.policy import authorize

from model_registry import config, deps, domain, repository, tmf_helpers

__all__ = [
    "get_registry_audit_entry",
    "get_registry_audit_entry_handler",
    "list_registry_audit_entries",
    "list_registry_audit_entry_handler",
]

_AUDIT_ACTION = "readModelRegistryAudit"
# The identity-stack schema's entity type for audit entries (review-code-3;
# the schema declares no "RegistryAudit" type, so STRICT validation would
# reject an undeclared one).
_AUDIT_RESOURCE = "ModelRegistryAudit"

#: The ``targetType`` filter enum (contract › RegistryAuditEntry.targetType).
_TARGET_TYPES = ("modelProfile", "agentModelBinding")


def list_registry_audit_entries(request: TmfRequest) -> TmfResponse:
    """``GET /registryAuditEntry`` — admin-only; newest first."""
    offset, limit = tmf_helpers.parse_paging(request)
    target_type = tmf_helpers.parse_enum_filter(request, "targetType", _TARGET_TYPES)
    target_id = tmf_helpers.parse_filter(request, "targetId")
    action = tmf_helpers.parse_filter(request, "action")
    # T-7: the admin gate runs BEFORE any query — a non-admin gets a 403 and
    # no records are returned.
    authorize(
        action=_AUDIT_ACTION,
        resource=_AUDIT_RESOURCE,
        vp_client=deps.get_vp_client(),
        provider=deps.get_provider(),
    )
    total, rows = db.transaction(
        lambda conn: repository.list_audit(
            conn,
            offset=offset,
            limit=limit,
            target_type=target_type,
            target_id=target_id,
            action=action,
        ),
        provider=deps.get_provider(),
    )
    items = [tmf_helpers.audit_entry_to_resource(row) for row in rows]
    return TmfResponse(200, items, headers=tmf_helpers.page_headers(total, len(items)))


def get_registry_audit_entry(request: TmfRequest) -> TmfResponse:
    """``GET /registryAuditEntry/{id}`` — admin-only."""
    audit_id = str(
        tmf_helpers.uuid_or_404(tmf_helpers.path_segment(request, "registryAuditEntry"))
    )
    authorize(
        action=_AUDIT_ACTION,
        resource=_AUDIT_RESOURCE,
        resource_id=audit_id,
        vp_client=deps.get_vp_client(),
        provider=deps.get_provider(),
    )
    row = db.transaction(
        lambda conn: repository.get_audit_by_id(conn, audit_id),
        provider=deps.get_provider(),
    )
    if row is None:
        raise domain.not_found("Registry audit entry", audit_id)
    return TmfResponse(200, tmf_helpers.audit_entry_to_resource(row))


list_registry_audit_entry_handler = tmf_handler(
    list_registry_audit_entries,
    handler_name="registryAuditEntry.list",
    auth=config.auth_config(),
)
get_registry_audit_entry_handler = tmf_handler(
    get_registry_audit_entry,
    handler_name="registryAuditEntry.get",
    auth=config.auth_config(),
)

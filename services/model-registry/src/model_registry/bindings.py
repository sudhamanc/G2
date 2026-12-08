"""The five agent-model-binding handlers (design §3/§6, D5 — task 4.3).

- ``listAgentModelBinding`` (filter ``agent`` — the runtime's lookup) and
  ``getAgentModelBinding`` — any authenticated caller (Cedar
  ``readModelRegistry``).
- ``createAgentModelBinding`` / ``patchAgentModelBinding`` (the rebind) /
  ``deleteAgentModelBinding`` — admin (Cedar ``manageAgentModelBinding``; a
  non-admin is 403 with **no side effect** — T-7). Every mutation writes the
  binding change, the audit row and the outbox row in **one** DSQL
  transaction and publishes after commit (D9/D10).

The ``agent`` is the unique natural key and immutable (D5/T-5); a rebind is
a merge-patch of ``profileName`` validated against existing profiles — the
runtime's next resolution returns the new profile with **no deploy**. The
audit records the old and new profile names.
"""

from __future__ import annotations

from typing import Any

import psycopg
from galaxy_common import TmfRequest, TmfResponse, db, tmf_handler
from galaxy_common.events import OutboxRow
from galaxy_common.policy import authorize
from pydantic import BaseModel, ConfigDict, Field

from model_registry import config, deps, domain, events, repository, tmf_helpers

__all__ = [
    "AgentModelBindingCreate",
    "AgentModelBindingUpdate",
    "create_agent_model_binding",
    "create_agent_model_binding_handler",
    "delete_agent_model_binding",
    "delete_agent_model_binding_handler",
    "get_agent_model_binding",
    "get_agent_model_binding_handler",
    "list_agent_model_binding_handler",
    "list_agent_model_bindings",
    "patch_agent_model_binding",
    "patch_agent_model_binding_handler",
]

_MANAGE_ACTION = "manageAgentModelBinding"
_READ_ACTION = "readModelRegistry"
# The Cedar resource type for BOTH the manage and the read gate: the
# identity-stack schema declares the entity type ``AgentModelBinding``
# (readModelRegistry appliesTo ModelProfile/AgentModelBinding —
# review-code-3; the schema declares no "ModelRegistry" type).
_BINDING_RESOURCE = "AgentModelBinding"

#: The ``fields=`` allow-list (contract › AgentModelBinding).
_BINDING_FIELDS = frozenset(
    {
        "id",
        "href",
        "@type",
        "@baseType",
        "@schemaLocation",
        "agent",
        "profileName",
        "createdAt",
        "updatedAt",
    }
)


class AgentModelBindingCreate(BaseModel):
    """The create payload (closed — contract › AgentModelBindingCreate)."""

    model_config = ConfigDict(extra="forbid")

    agent: str = Field(min_length=1)
    profileName: str = Field(min_length=1)


class AgentModelBindingUpdate(BaseModel):
    """The merge-patch payload (closed — contract › AgentModelBindingUpdate):
    the rebind. The ``agent`` is immutable (D5/T-5)."""

    model_config = ConfigDict(extra="forbid")

    profileName: str = Field(min_length=1)


def _authorize_manage(binding_id: str | None = None) -> None:
    authorize(
        action=_MANAGE_ACTION,
        resource=_BINDING_RESOURCE,
        resource_id=binding_id,
        vp_client=deps.get_vp_client(),
        provider=deps.get_provider(),
    )


def _authorize_read(binding_id: str | None = None) -> None:
    authorize(
        action=_READ_ACTION,
        resource=_BINDING_RESOURCE,
        resource_id=binding_id,
        vp_client=deps.get_vp_client(),
        provider=deps.get_provider(),
    )


def _require_profile_exists(conn: Any, profile_name: str) -> None:
    """The ``profileName`` must reference an existing profile — a nonexistent
    profile is a 400 **naming it** (design §6)."""
    if repository.get_profile_by_name(conn, profile_name) is None:
        raise domain.invalid_input(
            f"profileName '{profile_name}' does not reference an existing profile"
        )


# --------------------------------------------------------------------------
# Reads (any authenticated)
# --------------------------------------------------------------------------


def list_agent_model_bindings(request: TmfRequest) -> TmfResponse:
    """``GET /agentModelBinding`` — the ``agent`` filter is the runtime's
    lookup (design §6)."""
    offset, limit = tmf_helpers.parse_paging(request)
    fields = tmf_helpers.parse_fields(request, _BINDING_FIELDS)
    agent = tmf_helpers.parse_filter(request, "agent")
    _authorize_read()
    total, rows = db.transaction(
        lambda conn: repository.list_bindings(
            conn, offset=offset, limit=limit, agent=agent
        ),
        provider=deps.get_provider(),
    )
    items = tmf_helpers.apply_fields(
        [tmf_helpers.binding_to_resource(row) for row in rows], fields
    )
    return TmfResponse(200, items, headers=tmf_helpers.page_headers(total, len(items)))


def get_agent_model_binding(request: TmfRequest) -> TmfResponse:
    """``GET /agentModelBinding/{id}``."""
    fields = tmf_helpers.parse_fields(request, _BINDING_FIELDS)
    binding_id = str(
        tmf_helpers.uuid_or_404(tmf_helpers.path_segment(request, "agentModelBinding"))
    )
    _authorize_read(binding_id)
    row = db.transaction(
        lambda conn: repository.get_binding_by_id(conn, binding_id),
        provider=deps.get_provider(),
    )
    if row is None:
        raise domain.not_found("Agent model binding", binding_id)
    resource = tmf_helpers.binding_to_resource(row)
    return TmfResponse(200, tmf_helpers.apply_fields_one(resource, fields))


# --------------------------------------------------------------------------
# Mutations (admin)
# --------------------------------------------------------------------------


def create_agent_model_binding(request: TmfRequest) -> TmfResponse:
    """``POST /agentModelBinding`` — one transaction: binding + audit +
    outbox; publish after commit. The ``profileName`` must exist (400 naming
    it); a duplicate ``agent`` is a 409 (the ``UniqueViolation`` is not
    retried — design §2)."""
    tmf_helpers.require_idempotency_key(request)
    _authorize_manage()
    body = tmf_helpers.closed_model(AgentModelBindingCreate, request.json)
    correlation_id = tmf_helpers.current_correlation_id()
    actor, actor_kind = tmf_helpers.actor_of()

    def work(conn: Any) -> tuple[dict[str, Any], OutboxRow]:
        _require_profile_exists(conn, body.profileName)
        row = repository.insert_binding(
            conn, agent=body.agent, profile_name=body.profileName
        )
        repository.insert_audit(
            conn,
            actor=actor,
            actor_kind=actor_kind,
            action="binding.create",
            target_type="agentModelBinding",
            target_id=str(row["id"]),
            target_name=str(row["agent"]),
            changed_fields=[
                domain.changed_field("profileName", None, body.profileName)
            ],
            correlation_id=correlation_id,
        )
        outbox_row = events.write_binding_event(
            conn,
            row=row,
            previous_profile_name=None,
            profile_name=body.profileName,
            change_type="created",
            actor=actor,
            correlation_id=correlation_id,
        )
        return row, outbox_row

    try:
        row, outbox_row = db.transaction(work, provider=deps.get_provider())
    except psycopg.errors.UniqueViolation:
        raise domain.conflict(
            f"Agent model binding for agent '{body.agent}' already exists"
        ) from None
    events.publish_rows([outbox_row], provider=deps.get_provider())
    return TmfResponse(
        201,
        tmf_helpers.binding_to_resource(row),
        headers={"Location": tmf_helpers.binding_to_resource(row)["href"]},
    )


def patch_agent_model_binding(request: TmfRequest) -> TmfResponse:
    """``PATCH /agentModelBinding/{id}`` — the rebind: merge-patch of
    ``profileName`` (the ``agent`` is immutable — T-5); the new profile must
    exist (400 naming it). The audit records the old and new profile names;
    the runtime's next resolution returns the new profile — **no deploy**."""
    tmf_helpers.require_idempotency_key(request)
    binding_id = str(
        tmf_helpers.uuid_or_404(tmf_helpers.path_segment(request, "agentModelBinding"))
    )
    _authorize_manage(binding_id)
    body = tmf_helpers.closed_model(AgentModelBindingUpdate, request.json)
    domain.validate_patch_fields(
        request.json or {},
        immutable=domain.IMMUTABLE_BINDING_PATCH_FIELDS,
        allowed=frozenset({"profileName"}),
    )
    row = db.transaction(
        lambda conn: repository.get_binding_by_id(conn, binding_id),
        provider=deps.get_provider(),
    )
    if row is None:
        raise domain.not_found("Agent model binding", binding_id)
    previous = str(row["profile_name"])
    correlation_id = tmf_helpers.current_correlation_id()
    actor, actor_kind = tmf_helpers.actor_of()

    def work(conn: Any) -> tuple[dict[str, Any], OutboxRow]:
        _require_profile_exists(conn, body.profileName)
        updated = repository.update_binding_profile_name(
            conn, binding_id, body.profileName
        )
        if updated is None:
            raise domain.not_found("Agent model binding", binding_id)
        repository.insert_audit(
            conn,
            actor=actor,
            actor_kind=actor_kind,
            action="binding.rebind",
            target_type="agentModelBinding",
            target_id=binding_id,
            target_name=str(updated["agent"]),
            changed_fields=[
                domain.changed_field("profileName", previous, body.profileName)
            ],
            correlation_id=correlation_id,
        )
        outbox_row = events.write_binding_event(
            conn,
            row=updated,
            previous_profile_name=previous,
            profile_name=body.profileName,
            change_type="rebound",
            actor=actor,
            correlation_id=correlation_id,
        )
        return updated, outbox_row

    updated, outbox_row = db.transaction(work, provider=deps.get_provider())
    events.publish_rows([outbox_row], provider=deps.get_provider())
    return TmfResponse(200, tmf_helpers.binding_to_resource(updated))


def delete_agent_model_binding(request: TmfRequest) -> TmfResponse:
    """``DELETE /agentModelBinding/{id}`` — one transaction: delete + audit +
    outbox; publish after commit. After removal, resolving the agent's
    effective configuration fails with a clear error identifying the agent
    (no binding — the runtime composes binding → resolution)."""
    tmf_helpers.require_idempotency_key(request)
    binding_id = str(
        tmf_helpers.uuid_or_404(tmf_helpers.path_segment(request, "agentModelBinding"))
    )
    _authorize_manage(binding_id)
    row = db.transaction(
        lambda conn: repository.get_binding_by_id(conn, binding_id),
        provider=deps.get_provider(),
    )
    if row is None:
        raise domain.not_found("Agent model binding", binding_id)
    correlation_id = tmf_helpers.current_correlation_id()
    actor, actor_kind = tmf_helpers.actor_of()

    def work(conn: Any) -> OutboxRow:
        repository.delete_binding(conn, binding_id)
        repository.insert_audit(
            conn,
            actor=actor,
            actor_kind=actor_kind,
            action="binding.remove",
            target_type="agentModelBinding",
            target_id=binding_id,
            target_name=str(row["agent"]),
            changed_fields=[
                domain.changed_field("profileName", row["profile_name"], None)
            ],
            correlation_id=correlation_id,
        )
        return events.write_binding_event(
            conn,
            row=row,
            previous_profile_name=str(row["profile_name"]),
            profile_name=None,
            change_type="removed",
            actor=actor,
            correlation_id=correlation_id,
        )

    outbox_row = db.transaction(work, provider=deps.get_provider())
    events.publish_rows([outbox_row], provider=deps.get_provider())
    return TmfResponse(204)


# --------------------------------------------------------------------------
# tmf_handler wiring
# --------------------------------------------------------------------------

list_agent_model_binding_handler = tmf_handler(
    list_agent_model_bindings,
    handler_name="agentModelBinding.list",
    auth=config.auth_config(),
)
get_agent_model_binding_handler = tmf_handler(
    get_agent_model_binding,
    handler_name="agentModelBinding.get",
    auth=config.auth_config(),
)
create_agent_model_binding_handler = tmf_handler(
    create_agent_model_binding,
    handler_name="agentModelBinding.create",
    auth=config.auth_config(),
)
patch_agent_model_binding_handler = tmf_handler(
    patch_agent_model_binding,
    handler_name="agentModelBinding.patch",
    auth=config.auth_config(),
)
delete_agent_model_binding_handler = tmf_handler(
    delete_agent_model_binding,
    handler_name="agentModelBinding.delete",
    auth=config.auth_config(),
)

"""The eight model-profile handlers (design §1/§9 — task 4.2).

- ``listModelProfile`` / ``getModelProfile`` — any authenticated caller
  (Cedar ``readModelRegistry``); paging + ``fields=`` + totals headers;
  filters ``state``/``provider``.
- ``createModelProfile`` / ``patchModelProfile`` / ``deleteModelProfile`` /
  ``activateModelProfile`` / ``deactivateModelProfile`` — admin (Cedar
  ``manageModelProfile``; a non-admin is 403 with **no side effect** — T-7).
  Every mutation writes the profile change, the audit row and the outbox row
  in **one** DSQL transaction and publishes after commit (D9/D10).
- ``testModelProfile`` — admin (Cedar ``testModelProfile``; a non-admin is
  403 and **no provider call is made**); the bounded probe (3.3); no
  ``Idempotency-Key`` (a side-effect-free probe).

Idempotency (D4): the ``Idempotency-Key`` header is **required** on every
state-changing command (absence → 400 ``MissingIdempotencyKey``); the
functional no-duplicate guarantee is the DSQL unique constraint on the
natural key — a duplicate create is a 409 naming the existing profile, never
a second record, and the ``UniqueViolation`` is **not** retried.
"""

from __future__ import annotations

from typing import Any, Literal

import psycopg
from galaxy_common import TmfRequest, TmfResponse, db, tmf_handler
from galaxy_common.events import OutboxRow
from galaxy_common.policy import authorize
from pydantic import BaseModel, ConfigDict, Field

from model_registry import config, deps, domain, events, repository, tmf_helpers

__all__ = [
    "ModelProfileCreate",
    "ModelProfileUpdate",
    "activate_model_profile",
    "activate_model_profile_handler",
    "create_model_profile",
    "create_model_profile_handler",
    "deactivate_model_profile",
    "deactivate_model_profile_handler",
    "delete_model_profile",
    "delete_model_profile_handler",
    "get_model_profile",
    "get_model_profile_handler",
    "list_model_profile_handler",
    "list_model_profiles",
    "patch_model_profile",
    "patch_model_profile_handler",
    "test_model_profile",
    "test_model_profile_handler",
]

_MANAGE_ACTION = "manageModelProfile"
_TEST_ACTION = "testModelProfile"
_READ_ACTION = "readModelRegistry"
# The Cedar resource type for BOTH the manage and the read gate: the
# identity-stack schema declares the entity type ``ModelProfile`` (and
# ``readModelRegistry`` appliesTo ModelProfile/AgentModelBinding —
# review-code-3; the schema declares no "ModelRegistry" type, so STRICT
# validation would reject an undeclared one).
_PROFILE_RESOURCE = "ModelProfile"

#: The ``fields=`` allow-list (contract › ModelProfile — every attribute).
_PROFILE_FIELDS = frozenset(
    {
        "id",
        "href",
        "@type",
        "@baseType",
        "@schemaLocation",
        "name",
        "provider",
        "baseUrl",
        "modelId",
        "authType",
        "secretReference",
        "timeoutSeconds",
        "maxTokens",
        "fallbackProfileName",
        "state",
        "createdAt",
        "updatedAt",
    }
)

#: The patchable fields (contract › ModelProfileUpdate; ``name``/``state``
#: are immutable — D8/T-5).
_PATCHABLE_FIELDS = frozenset(domain.PROFILE_MUTABLE_FIELDS)


class ModelProfileCreate(BaseModel):
    """The create payload (closed — contract › ModelProfileCreate; an unknown
    key is a 400, T-5). ``secretReference`` is required — a Secrets Manager
    secret ARN or name, never the credential value."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=128)
    provider: str = Field(min_length=1)
    baseUrl: str = Field(min_length=1)
    modelId: str = Field(min_length=1)
    authType: Literal["apiKey", "oauth2ClientCredentials"]
    secretReference: str = Field(min_length=1)
    timeoutSeconds: int = Field(ge=1)
    maxTokens: int = Field(ge=1)
    fallbackProfileName: str | None = Field(default=None, min_length=1)


class ModelProfileUpdate(BaseModel):
    """The merge-patch payload (closed — contract › ModelProfileUpdate).
    ``name`` and ``state`` are immutable here (state changes go through the
    activate/deactivate actions — D8/T-5)."""

    model_config = ConfigDict(extra="forbid")

    provider: str | None = Field(default=None, min_length=1)
    baseUrl: str | None = Field(default=None, min_length=1)
    modelId: str | None = Field(default=None, min_length=1)
    authType: Literal["apiKey", "oauth2ClientCredentials"] | None = None
    secretReference: str | None = Field(default=None, min_length=1)
    timeoutSeconds: int | None = Field(default=None, ge=1)
    maxTokens: int | None = Field(default=None, ge=1)
    fallbackProfileName: str | None = None  # null clears the fallback


def _authorize_manage(profile_id: str | None = None) -> None:
    """The admin gate for a profile mutation (deny → 403 + audit, **no side
    effect** — T-7)."""
    authorize(
        action=_MANAGE_ACTION,
        resource=_PROFILE_RESOURCE,
        resource_id=profile_id,
        vp_client=deps.get_vp_client(),
        provider=deps.get_provider(),
    )


def _authorize_read(profile_id: str | None = None) -> None:
    """The read gate (any authenticated caller — D11/R3)."""
    authorize(
        action=_READ_ACTION,
        resource=_PROFILE_RESOURCE,
        resource_id=profile_id,
        vp_client=deps.get_vp_client(),
        provider=deps.get_provider(),
    )


def _describe_secret(reference: str) -> None:
    """The resolution's ``DescribeSecret`` seam — existence/readability only,
    **never the value** (R1/R3)."""
    deps.get_secrets().describe_secret(SecretId=reference)


# --------------------------------------------------------------------------
# Reads (any authenticated)
# --------------------------------------------------------------------------


def list_model_profiles(request: TmfRequest) -> TmfResponse:
    """``GET /modelProfile``."""
    offset, limit = tmf_helpers.parse_paging(request)
    fields = tmf_helpers.parse_fields(request, _PROFILE_FIELDS)
    state = tmf_helpers.parse_enum_filter(request, "state", domain.STATES)
    provider = tmf_helpers.parse_filter(request, "provider")
    _authorize_read()
    total, rows = db.transaction(
        lambda conn: repository.list_profiles(
            conn, offset=offset, limit=limit, state=state, provider=provider
        ),
        provider=deps.get_provider(),
    )
    items = tmf_helpers.apply_fields(
        [tmf_helpers.profile_to_resource(row) for row in rows], fields
    )
    return TmfResponse(200, items, headers=tmf_helpers.page_headers(total, len(items)))


def get_model_profile(request: TmfRequest) -> TmfResponse:
    """``GET /modelProfile/{id}``."""
    fields = tmf_helpers.parse_fields(request, _PROFILE_FIELDS)
    profile_id = str(
        tmf_helpers.uuid_or_404(tmf_helpers.path_segment(request, "modelProfile"))
    )
    _authorize_read(profile_id)
    row = db.transaction(
        lambda conn: repository.get_profile_by_id(conn, profile_id),
        provider=deps.get_provider(),
    )
    if row is None:
        raise domain.not_found("Model profile", profile_id)
    resource = tmf_helpers.profile_to_resource(row)
    return TmfResponse(200, tmf_helpers.apply_fields_one(resource, fields))


# --------------------------------------------------------------------------
# Mutations (admin)
# --------------------------------------------------------------------------


def create_model_profile(request: TmfRequest) -> TmfResponse:
    """``POST /modelProfile`` — one transaction: profile + audit + outbox;
    publish after commit. A duplicate ``name`` is a 409 naming the existing
    profile (the ``UniqueViolation`` is not retried — design §2)."""
    tmf_helpers.require_idempotency_key(request)
    _authorize_manage()
    body = tmf_helpers.closed_model(ModelProfileCreate, request.json)
    domain.validate_profile_fields(
        name=body.name,
        provider=body.provider,
        base_url=body.baseUrl,
        model_id=body.modelId,
        auth_type=body.authType,
        secret_reference=body.secretReference,
        timeout_seconds=body.timeoutSeconds,
        max_tokens=body.maxTokens,
        secret_prefix=config.model_secret_prefix(),
    )
    correlation_id = tmf_helpers.current_correlation_id()
    actor, actor_kind = tmf_helpers.actor_of()
    changed = [
        domain.changed_field(field, None, value)
        for field, value in (
            ("name", body.name),
            ("provider", body.provider),
            ("baseUrl", body.baseUrl),
            ("modelId", body.modelId),
            ("authType", body.authType),
            ("secretReference", body.secretReference),
            ("timeoutSeconds", body.timeoutSeconds),
            ("maxTokens", body.maxTokens),
            ("fallbackProfileName", body.fallbackProfileName),
        )
    ]

    def work(conn: Any) -> tuple[dict[str, Any], OutboxRow]:
        domain.validate_fallback_acyclicity(
            body.name,
            body.fallbackProfileName,
            lambda name: repository.get_profile_by_name(conn, name),
        )
        row = repository.insert_profile(
            conn,
            name=body.name,
            provider=body.provider,
            base_url=body.baseUrl,
            model_id=body.modelId,
            auth_type=body.authType,
            secret_reference=body.secretReference,
            timeout_seconds=body.timeoutSeconds,
            max_tokens=body.maxTokens,
            fallback_profile_name=body.fallbackProfileName,
        )
        repository.insert_audit(
            conn,
            actor=actor,
            actor_kind=actor_kind,
            action="profile.create",
            target_type="modelProfile",
            target_id=str(row["id"]),
            target_name=str(row["name"]),
            changed_fields=changed,
            correlation_id=correlation_id,
        )
        outbox_row = events.write_profile_event(
            conn,
            row=row,
            change_type="created",
            actor=actor,
            correlation_id=correlation_id,
        )
        return row, outbox_row

    try:
        row, outbox_row = db.transaction(work, provider=deps.get_provider())
    except psycopg.errors.UniqueViolation:
        # The natural-key duplicate (D4): 409 naming the existing profile;
        # the aborted transaction stored nothing (audit + outbox rolled back
        # with it — T-12: never a second record, never a double publish).
        raise domain.conflict(f"Model profile '{body.name}' already exists") from None
    events.publish_rows([outbox_row], provider=deps.get_provider())
    return TmfResponse(
        201,
        tmf_helpers.profile_to_resource(row),
        headers={"Location": tmf_helpers.profile_to_resource(row)["href"]},
    )


def patch_model_profile(request: TmfRequest) -> TmfResponse:
    """``PATCH /modelProfile/{id}`` — merge-patch of the mutable attributes;
    ``name``/``state`` immutable (T-5); the **resulting** profile is
    validated (secret-reference shape, fallback existence + acyclicity).
    Rotating credentials is a ``secretReference`` update; the audit records
    the old/new **reference identifiers**, never a value (T-6)."""
    tmf_helpers.require_idempotency_key(request)
    profile_id = str(
        tmf_helpers.uuid_or_404(tmf_helpers.path_segment(request, "modelProfile"))
    )
    _authorize_manage(profile_id)
    body = tmf_helpers.closed_model(ModelProfileUpdate, request.json)
    domain.validate_patch_fields(
        request.json or {},
        immutable=domain.IMMUTABLE_PROFILE_PATCH_FIELDS,
        allowed=_PATCHABLE_FIELDS,
    )
    patch = body.model_dump(exclude_unset=True)
    correlation_id = tmf_helpers.current_correlation_id()
    actor, actor_kind = tmf_helpers.actor_of()

    def work(conn: Any) -> tuple[dict[str, Any], OutboxRow]:
        # Read, validate and write in ONE transaction (review-code-4): the
        # audit diff is computed from the row read **here**, never from a
        # stale read outside the transaction — concurrent patches cannot
        # misreport ``changed_fields`` or duplicate the event (DSQL's
        # serializable isolation aborts a conflicting transaction, which the
        # library's bounded OCC retry re-runs with a fresh read).
        current = repository.get_profile_by_id(conn, profile_id)
        if current is None:
            raise domain.not_found("Model profile", profile_id)

        # Validate the RESULTING profile (design §1 patchModelProfile).
        merged: dict[str, Any] = {
            "name": str(current["name"]),
            "provider": str(current["provider"]),
            "base_url": str(current["base_url"]),
            "model_id": str(current["model_id"]),
            "auth_type": str(current["auth_type"]),
            "secret_reference": str(current["secret_reference"]),
            "timeout_seconds": int(current["timeout_seconds"]),
            "max_tokens": int(current["max_tokens"]),
        }
        for field, column in domain.PROFILE_MUTABLE_FIELDS.items():
            if field in patch:
                merged[column] = patch[field]
        domain.validate_profile_fields(
            name=merged["name"],
            provider=merged["provider"],
            base_url=merged["base_url"],
            model_id=merged["model_id"],
            auth_type=merged["auth_type"],
            secret_reference=merged["secret_reference"],
            timeout_seconds=merged["timeout_seconds"],
            max_tokens=merged["max_tokens"],
            secret_prefix=config.model_secret_prefix(),
        )
        domain.validate_fallback_acyclicity(
            str(current["name"]),
            patch.get("fallbackProfileName", current.get("fallback_profile_name")),
            lambda name: repository.get_profile_by_name(conn, name),
        )
        updated = repository.update_profile(conn, profile_id, patch)
        if updated is None:  # vanished between the read and the write
            raise domain.not_found("Model profile", profile_id)
        repository.insert_audit(
            conn,
            actor=actor,
            actor_kind=actor_kind,
            action="profile.update",
            target_type="modelProfile",
            target_id=profile_id,
            target_name=str(updated["name"]),
            changed_fields=domain.profile_changed_fields(current, updated),
            correlation_id=correlation_id,
        )
        outbox_row = events.write_profile_event(
            conn,
            row=updated,
            change_type="updated",
            actor=actor,
            correlation_id=correlation_id,
        )
        return updated, outbox_row

    updated, outbox_row = db.transaction(work, provider=deps.get_provider())
    events.publish_rows([outbox_row], provider=deps.get_provider())
    return TmfResponse(200, tmf_helpers.profile_to_resource(updated))


def delete_model_profile(request: TmfRequest) -> TmfResponse:
    """``DELETE /modelProfile/{id}`` — deletion of a profile that a binding
    or another profile's fallback references is **refused** with a 409
    naming the referencing records; the profile still exists."""
    tmf_helpers.require_idempotency_key(request)
    profile_id = str(
        tmf_helpers.uuid_or_404(tmf_helpers.path_segment(request, "modelProfile"))
    )
    _authorize_manage(profile_id)
    row = db.transaction(
        lambda conn: repository.get_profile_by_id(conn, profile_id),
        provider=deps.get_provider(),
    )
    if row is None:
        raise domain.not_found("Model profile", profile_id)
    correlation_id = tmf_helpers.current_correlation_id()
    actor, actor_kind = tmf_helpers.actor_of()

    def work(conn: Any) -> OutboxRow:
        bindings = repository.bindings_referencing_profile(conn, str(row["name"]))
        fallbacks = repository.profiles_referencing_fallback(conn, str(row["name"]))
        if bindings or fallbacks:
            raise domain.conflict(_referenced_message(row, bindings, fallbacks))
        repository.delete_profile(conn, profile_id)
        repository.insert_audit(
            conn,
            actor=actor,
            actor_kind=actor_kind,
            action="profile.delete",
            target_type="modelProfile",
            target_id=profile_id,
            target_name=str(row["name"]),
            changed_fields=None,
            correlation_id=correlation_id,
        )
        # The deletion event carries the profile's LAST state (contract ›
        # ModelProfileStateChangeEventBody.state).
        return events.write_profile_event(
            conn,
            row=row,
            change_type="deleted",
            actor=actor,
            correlation_id=correlation_id,
        )

    outbox_row = db.transaction(work, provider=deps.get_provider())
    events.publish_rows([outbox_row], provider=deps.get_provider())
    return TmfResponse(204)


def _referenced_message(
    row: dict[str, Any],
    bindings: list[dict[str, Any]],
    fallbacks: list[dict[str, Any]],
) -> str:
    """The delete-protection 409 message — names the referencing records
    (contract › Conflict example: "… is referenced by binding 'order-intake'
    and cannot be deleted")."""
    parts: list[str] = []
    if bindings:
        agents = "', '".join(str(binding["agent"]) for binding in bindings)
        parts.append(f"binding '{agents}'")
    if fallbacks:
        names = "', '".join(str(profile["name"]) for profile in fallbacks)
        parts.append(f"profile '{names}'")
    return (
        f"Model profile '{row['name']}' is referenced by {' and '.join(parts)} "
        "and cannot be deleted"
    )


def _set_state(
    request: TmfRequest, target: str, change_type: str, audit_action: str
) -> TmfResponse:
    """The shared activate/deactivate core: already-in-state → 409; one
    transaction (state + audit + outbox); publish after commit. The audit
    action is ``profile.activate``/``profile.deactivate`` (design §8) while
    the event ``changeType`` is ``activated``/``deactivated`` (contract ›
    ModelProfileStateChangeEventBody)."""
    tmf_helpers.require_idempotency_key(request)
    profile_id = str(
        tmf_helpers.uuid_or_404(tmf_helpers.path_segment(request, "modelProfile"))
    )
    _authorize_manage(profile_id)
    row = db.transaction(
        lambda conn: repository.get_profile_by_id(conn, profile_id),
        provider=deps.get_provider(),
    )
    if row is None:
        raise domain.not_found("Model profile", profile_id)
    if str(row["state"]) == target:
        raise domain.set_profile_state_error(str(row["name"]), target)
    correlation_id = tmf_helpers.current_correlation_id()
    actor, actor_kind = tmf_helpers.actor_of()

    def work(conn: Any) -> tuple[dict[str, Any], OutboxRow]:
        # The guarded transition (review-code-4): the UPDATE matches only
        # while the state is still the one read above — a concurrent
        # transition (or a delete) makes it match zero rows, and the re-read
        # below reports the accurate outcome instead of writing a second
        # transition (one audit row + one event per logical change).
        updated = repository.set_profile_state(
            conn, profile_id, target, expected_state=str(row["state"])
        )
        if updated is None:
            current = repository.get_profile_by_id(conn, profile_id)
            if current is None:
                raise domain.not_found("Model profile", profile_id)
            if str(current["state"]) == target:
                raise domain.set_profile_state_error(str(current["name"]), target)
            raise domain.conflict(
                f"Model profile '{current['name']}' changed concurrently; "
                "retry the transition"
            )
        repository.insert_audit(
            conn,
            actor=actor,
            actor_kind=actor_kind,
            action=audit_action,
            target_type="modelProfile",
            target_id=profile_id,
            target_name=str(updated["name"]),
            changed_fields=[
                domain.changed_field("state", row["state"], updated["state"])
            ],
            correlation_id=correlation_id,
        )
        outbox_row = events.write_profile_event(
            conn,
            row=updated,
            change_type=change_type,
            actor=actor,
            correlation_id=correlation_id,
        )
        return updated, outbox_row

    updated, outbox_row = db.transaction(work, provider=deps.get_provider())
    events.publish_rows([outbox_row], provider=deps.get_provider())
    return TmfResponse(200, tmf_helpers.profile_to_resource(updated))


def activate_model_profile(request: TmfRequest) -> TmfResponse:
    """``POST /modelProfile/{id}/activate`` — already-active → 409."""
    return _set_state(request, "active", "activated", "profile.activate")


def deactivate_model_profile(request: TmfRequest) -> TmfResponse:
    """``POST /modelProfile/{id}/deactivate`` — already-inactive → 409; the
    profile is then not resolvable (``409 ProfileDeactivated``)."""
    return _set_state(request, "inactive", "deactivated", "profile.deactivate")


def test_model_profile(request: TmfRequest) -> TmfResponse:
    """``POST /modelProfile/{id}/test`` — the admin-gated bounded probe
    (3.3, R2/T-2/T-4). A non-admin is 403 and **no provider call is made**
    (the Cedar gate runs before the probe). No ``Idempotency-Key`` (a
    side-effect-free probe — a repeated call simply re-probes). The profile
    record is unchanged."""
    profile_id = str(
        tmf_helpers.uuid_or_404(tmf_helpers.path_segment(request, "modelProfile"))
    )
    authorize(
        action=_TEST_ACTION,
        resource=_PROFILE_RESOURCE,
        resource_id=profile_id,
        vp_client=deps.get_vp_client(),
        provider=deps.get_provider(),
    )
    row = db.transaction(
        lambda conn: repository.get_profile_by_id(conn, profile_id),
        provider=deps.get_provider(),
    )
    if row is None:
        raise domain.not_found("Model profile", profile_id)
    result = domain.test_profile_connectivity(
        row,
        secrets_client=deps.get_secrets(),
        timeout_s=config.connectivity_timeout_s(),
        resolver=deps.get_resolver(),
        transport=deps.get_transport(),
    )
    return TmfResponse(200, result)


# --------------------------------------------------------------------------
# tmf_handler wiring (auth required-by-default; commands carry the required
# Idempotency-Key — enforced in the core, D4: no DynamoDB gateway)
# --------------------------------------------------------------------------

list_model_profile_handler = tmf_handler(
    list_model_profiles, handler_name="modelProfile.list", auth=config.auth_config()
)
get_model_profile_handler = tmf_handler(
    get_model_profile, handler_name="modelProfile.get", auth=config.auth_config()
)
create_model_profile_handler = tmf_handler(
    create_model_profile, handler_name="modelProfile.create", auth=config.auth_config()
)
patch_model_profile_handler = tmf_handler(
    patch_model_profile, handler_name="modelProfile.patch", auth=config.auth_config()
)
delete_model_profile_handler = tmf_handler(
    delete_model_profile, handler_name="modelProfile.delete", auth=config.auth_config()
)
activate_model_profile_handler = tmf_handler(
    activate_model_profile,
    handler_name="modelProfile.activate",
    auth=config.auth_config(),
)
deactivate_model_profile_handler = tmf_handler(
    deactivate_model_profile,
    handler_name="modelProfile.deactivate",
    auth=config.auth_config(),
)
test_model_profile_handler = tmf_handler(
    test_model_profile, handler_name="modelProfile.test", auth=config.auth_config()
)

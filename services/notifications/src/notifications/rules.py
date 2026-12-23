"""Notification rules — the validation layer (task 3.3) and the write side
(task 4.3), plus the seed ensure path (task 6.3).

**Validation (closed create/patch rules):**

- event rules require ``eventTypes``; sweep rules forbid it;
- non-empty ``recipientSpecifiers`` (the closed model enforces ``min_length=1``);
- ``name`` is the natural key (409 ``AlreadyExists`` on create collision);
- non-patchable ``name``/``category``/``triggerKind`` (400 naming the key —
  replace-don't-morph, T-2: the closed patch model rejects them);
- template length caps per the contract (the closed model) + malformed
  template tokens (unbalanced ``{{``) are a 400 at rule-write time;
- ``task-due`` sweep rules require ``sweepWindowDays``; event rules forbid it;
- error mapping per design › Error model (400 with non-empty TMF
  ``code``/``reason`` naming the offending field).

**Write side:** ``POST /notificationRule`` + ``PATCH /notificationRule/{id}``
(merge-patch; enable/disable is a PATCH of ``enabled``; rules are never
deleted — disable-don't-delete) wrapped in the shared ``IdempotencyGateway``
on ``galaxy-idempotency`` (required key; replay returns the original
status+body; a failed command does not consume its key — the handler factory
propagates exceptions so the IN_PROGRESS record is deleted).

**TM-4 rule-write audit:** a structured CloudWatch entry **before** the
commit on every rule write — ``{event: rule_write, outcome,
operator_user_id, rule_id, action, changed_fields (names only — never
template/filter values), correlation_id, idempotency_key_present}``.
Fail-open log but alarmed (``RuleWriteAuditMissing``).

**Listener reconcile (D3):** the trigger fires after commit when the
enabled-rule event-type set changed (a failed reconcile is logged + metric'd
and retried on the next rule write — it never blocks or rolls back the
commit).
"""

from __future__ import annotations

import re
from typing import Any

from aws_lambda_powertools import Metrics
from galaxy_common import TmfRequest, TmfResponse
from galaxy_common.auth import current_caller
from galaxy_common.db import transaction
from galaxy_common.handler import tmf_handler
from galaxy_common.idempotency import IdempotencySpec
from galaxy_common.observability import get_correlation, setup_observability
from galaxy_common.policy import authorize
from galaxy_common.tmf import TmfApiError, TmfErrorKind
from pydantic import ValidationError

from notifications import config, deps, repository, templates
from notifications.models import NotificationRuleCreate, NotificationRuleUpdate
from notifications.notifications import (
    apply_fields,
    iso_timestamp,
    paging_headers,
    parse_fields,
    parse_paging,
)

__all__ = [
    "create_notification_rule_handler",
    "ensure_seed_rules",
    "list_notification_rule_handler",
    "patch_notification_rule_handler",
    "retrieve_notification_rule_handler",
    "rule_from_create",
    "rule_to_response",
    "validate_rule",
]

_metrics = Metrics()
_audit_logger = setup_observability().logger

#: The Cedar action/resource for rule management (design › Security and IAM —
#: the additive Identity policies (task 8.2) bind these names).
RULES_ACTION = "manageNotificationRules"
RULES_RESOURCE = "NotificationRuleCollection"

#: The patchable columns (the contract's NotificationRuleUpdate set).
_PATCHABLE_COLUMNS = (
    "event_types",
    "payload_filter",
    "sweep_window_days",
    "channels",
    "recipient_specifiers",
    "severity",
    "in_app_title_template",
    "in_app_body_template",
    "email_subject_template",
    "email_body_template",
    "enabled",
)

#: The template fields and their contract camelCase names (the 400 message
#: names the field; the message never echoes the template content — TM-4).
_TEMPLATE_FIELDS = (
    ("in_app_title_template", "inAppTitleTemplate"),
    ("in_app_body_template", "inAppBodyTemplate"),
    ("email_subject_template", "emailSubjectTemplate"),
    ("email_body_template", "emailBodyTemplate"),
)


def _invalid(message: str) -> TmfApiError:
    return TmfApiError(TmfErrorKind.VALIDATION, reason="InvalidValue", message=message)


def _missing(message: str) -> TmfApiError:
    return TmfApiError(
        TmfErrorKind.VALIDATION, reason="MissingAttribute", message=message
    )


# --------------------------------------------------------------------------
# Validation (task 3.3)
# --------------------------------------------------------------------------


def validate_rule(rule: dict[str, Any]) -> None:
    """The cross-field validation of a (merged) rule — raises a TMF 400
    naming the offending field; nothing is stored on rejection."""
    trigger_kind = rule.get("trigger_kind")
    event_types = rule.get("event_types") or []
    window = rule.get("sweep_window_days")
    if trigger_kind == "event":
        if not event_types:
            raise _missing("eventTypes is required for an event-triggered rule")
        if window is not None:
            raise _invalid("sweepWindowDays must be absent for an event-triggered rule")
    elif trigger_kind == "sweep":
        if event_types:
            raise _invalid("eventTypes must be absent for a sweep-triggered rule")
        if rule.get("category") == "task-due" and window is None:
            raise _missing("sweepWindowDays is required for a task-due sweep rule")
    else:  # pragma: no cover — the closed model rejects unknown kinds
        raise _invalid(f"unknown triggerKind '{trigger_kind}'")
    channels = rule.get("channels") or []
    if not channels:
        raise _missing("channels is required (at least one)")
    for channel in channels:
        if channel not in ("in-app", "email"):
            raise _invalid(
                f"channels: unknown channel '{channel}'; allowed: in-app, email"
            )
    if not rule.get("recipient_specifiers"):
        raise _missing("recipientSpecifiers is required (at least one)")
    for column, camel in _TEMPLATE_FIELDS:
        value = rule.get(column)
        if not isinstance(value, str) or not value:
            raise _missing(f"{camel} is required")
        try:
            templates.validate_template(value, field=camel)
        except templates.TemplateTokenError as exc:
            raise _invalid(str(exc)) from None


def rule_from_create(payload: NotificationRuleCreate) -> dict[str, Any]:
    """The create payload → the rule row dict (jsonb config blobs as Python
    values; :mod:`notifications.repository` serializes)."""
    return {
        "name": payload.name,
        "category": payload.category,
        "trigger_kind": payload.triggerKind,
        "event_types": list(payload.eventTypes or []),
        "payload_filter": dict(payload.payloadFilter or {}),
        "sweep_window_days": payload.sweepWindowDays,
        "channels": list(payload.channels),
        "recipient_specifiers": [
            specifier.model_dump(exclude_none=True)
            for specifier in payload.recipientSpecifiers
        ],
        "severity": payload.severity,
        "in_app_title_template": payload.inAppTitleTemplate,
        "in_app_body_template": payload.inAppBodyTemplate,
        "email_subject_template": payload.emailSubjectTemplate,
        "email_body_template": payload.emailBodyTemplate,
        "enabled": payload.enabled,
    }


# --------------------------------------------------------------------------
# Response mapping
# --------------------------------------------------------------------------


def rule_to_response(row: dict[str, Any]) -> dict[str, Any]:
    """The rule row → the contract's ``NotificationRule`` resource dict.

    ``sweepWindowDays`` is **omitted** when null (TEST-N1): the contract
    schema is ``type: integer`` (null is not valid) and documents the field
    as "must be absent for event-triggered rules" — never emit null.
    """
    rule_id = str(row["id"])
    response: dict[str, Any] = {
        "id": rule_id,
        "href": f"{config.BASE_PATH}/notificationRule/{rule_id}",
        "@type": "NotificationRule",
        "name": row["name"],
        "category": row["category"],
        "triggerKind": row["trigger_kind"],
        "eventTypes": row.get("event_types") or [],
        "payloadFilter": row.get("payload_filter") or {},
        "channels": row.get("channels") or [],
        "recipientSpecifiers": row.get("recipient_specifiers") or [],
        "severity": row["severity"],
        "inAppTitleTemplate": row["in_app_title_template"],
        "inAppBodyTemplate": row["in_app_body_template"],
        "emailSubjectTemplate": row["email_subject_template"],
        "emailBodyTemplate": row["email_body_template"],
        "enabled": bool(row["enabled"]),
        "createdDate": iso_timestamp(row.get("created_at")),
        "lastUpdated": iso_timestamp(row.get("updated_at")),
    }
    sweep_window_days = row.get("sweep_window_days")
    if sweep_window_days is not None:
        response["sweepWindowDays"] = sweep_window_days
    return response


# --------------------------------------------------------------------------
# TM-4 rule-write audit (fail-open, alarmed)
# --------------------------------------------------------------------------


def _audit_rule_write(
    *,
    outcome: str,
    operator_user_id: str,
    rule_id: str | None,
    action: str,
    changed_fields: list[str],
    idempotency_key_present: bool,
) -> None:
    """The structured audit entry (design › Handlers › Rule-write audit).

    Field **names** are logged, not values (rule bodies can carry recipient
    rosters; the DSQL row + the announced stream remain the content record).
    A failure here never blocks the commit (fail-open) but is alarmed
    (``RuleWriteAuditMissing``).
    """
    correlation = get_correlation()
    correlation_id = correlation.correlation_id if correlation else ""
    try:
        _audit_logger.info(
            "rule write",
            extra={
                "event": "rule_write",
                "outcome": outcome,
                "operator_user_id": operator_user_id,
                "rule_id": rule_id,
                "action": action,
                "changed_fields": changed_fields,
                "correlation_id": correlation_id,
                "idempotency_key_present": idempotency_key_present,
            },
        )
    except Exception:  # noqa: BLE001 — fail-open audit (alarmed)
        _metrics.add_metric("RuleWriteAuditMissing", "Count", 1)


# --------------------------------------------------------------------------
# Listener reconcile trigger (D3)
# --------------------------------------------------------------------------


def _enabled_event_type_set() -> set[str]:
    def work(conn: Any) -> set[str]:
        rules = repository.load_enabled_rules(conn)
        types: set[str] = set()
        for rule in rules:
            types.update(str(item) for item in rule.get("event_types") or [])
        return types

    return transaction(work, provider=deps.get_provider())


def _reconcile_after_write(before: set[str], after: set[str]) -> None:
    """Fire the listener reconcile when the enabled-rule event-type set
    changed (fail-open: a failed reconcile is logged + metric'd and retried
    on the next rule write — it never blocks or rolls back the commit)."""
    if before == after:
        return
    try:
        from notifications import registration

        registration.reconcile_components_for_event_types(after)
    except Exception:  # noqa: BLE001 — never blocks the commit
        _metrics.add_metric("RuleReconcileFailed", "Count", 1)


# --------------------------------------------------------------------------
# Authorization
# --------------------------------------------------------------------------


def _authorize_rules() -> None:
    """The Cedar decision (fail closed — 503 on policy outage, never 403,
    never open). The identity-directory interactions run through the
    directory provider (board m-2674; ADR-0034) — the dedicated cluster does
    not host the identity directory tables."""
    authorize(
        action=RULES_ACTION,
        resource=RULES_RESOURCE,
        vp_client=deps.get_vp_client(),
        provider=deps.get_provider(),
        directory_provider=deps.get_directory_provider(),
    )


# --------------------------------------------------------------------------
# The write side (task 4.3) — the shared command cores
# --------------------------------------------------------------------------


def create_rule(request: TmfRequest) -> TmfResponse:
    """``POST /notificationRule`` — the shared command core (the REST router
    and the async command consumer both run it)."""
    _authorize_rules()
    if request.json is None:
        raise _missing("a rule payload is required")
    try:
        payload = NotificationRuleCreate.model_validate(request.json)
    except ValidationError as exc:
        raise _closed_payload_error(exc) from None
    rule = rule_from_create(payload)
    validate_rule(rule)

    caller = current_caller()
    operator = caller.subject if caller is not None else "unknown"
    _audit_rule_write(
        outcome="attempted",
        operator_user_id=operator,
        rule_id=None,
        action="create",
        changed_fields=sorted(rule.keys()),
        idempotency_key_present="idempotency-key" in request.headers,
    )
    before = _enabled_event_type_set()

    def work(conn: Any) -> dict[str, Any]:
        return repository.insert_rule(conn, rule)

    try:
        stored = transaction(work, provider=deps.get_provider())
    except repository.RuleNameConflictError:
        _audit_rule_write(
            outcome="failed",
            operator_user_id=operator,
            rule_id=None,
            action="create",
            changed_fields=sorted(rule.keys()),
            idempotency_key_present="idempotency-key" in request.headers,
        )
        raise TmfApiError(
            TmfErrorKind.STATE_CONFLICT,
            reason="AlreadyExists",
            message=f"notification rule '{rule['name']}' already exists",
        ) from None
    _audit_rule_write(
        outcome="committed",
        operator_user_id=operator,
        rule_id=str(stored["id"]),
        action="create",
        changed_fields=sorted(rule.keys()),
        idempotency_key_present="idempotency-key" in request.headers,
    )
    _reconcile_after_write(before, _enabled_event_type_set())
    return TmfResponse(
        status=201,
        body=rule_to_response(stored),
        headers={"Location": rule_to_response(stored)["href"]},
    )


def patch_rule(request: TmfRequest, rule_id: str) -> TmfResponse:
    """``PATCH /notificationRule/{id}`` — the shared command core (merge-patch;
    enable/disable is a PATCH of ``enabled``; rules are never deleted)."""
    _authorize_rules()
    if request.json is None:
        raise _missing("a merge-patch payload is required")
    try:
        payload = NotificationRuleUpdate.model_validate(request.json)
    except ValidationError as exc:
        raise _closed_payload_error(exc) from None

    def work(conn: Any) -> dict[str, Any] | None:
        existing = repository.get_rule(conn, rule_id)
        if existing is None:
            return None
        merged = _merge_patch(existing, payload)
        validate_rule(merged)
        updated = repository.update_rule(conn, rule_id, merged)
        return updated

    caller = current_caller()
    operator = caller.subject if caller is not None else "unknown"
    changed_fields = sorted(payload.model_dump(exclude_unset=True).keys())
    _audit_rule_write(
        outcome="attempted",
        operator_user_id=operator,
        rule_id=rule_id,
        action="patch",
        changed_fields=changed_fields,
        idempotency_key_present="idempotency-key" in request.headers,
    )
    before = _enabled_event_type_set()
    updated = transaction(work, provider=deps.get_provider())
    if updated is None:
        raise TmfApiError(TmfErrorKind.NOT_FOUND, message="Notification rule not found")
    _audit_rule_write(
        outcome="committed",
        operator_user_id=operator,
        rule_id=rule_id,
        action="patch",
        changed_fields=changed_fields,
        idempotency_key_present="idempotency-key" in request.headers,
    )
    _reconcile_after_write(before, _enabled_event_type_set())
    return TmfResponse(status=200, body=rule_to_response(updated))


def _merge_patch(
    existing: dict[str, Any], payload: NotificationRuleUpdate
) -> dict[str, Any]:
    """Apply the merge patch (RFC 7386 reading — ``null`` resets to the
    default where one exists) onto the stored rule; returns the merged rule
    dict (column shape)."""
    merged = dict(existing)
    updates = payload.model_dump(exclude_unset=True)
    if "eventTypes" in updates:
        merged["event_types"] = list(updates["eventTypes"] or [])
    if "payloadFilter" in updates:
        merged["payload_filter"] = dict(updates["payloadFilter"] or {})
    if "sweepWindowDays" in updates:
        merged["sweep_window_days"] = updates["sweepWindowDays"]
    if "channels" in updates:
        merged["channels"] = list(updates["channels"] or [])
    if "recipientSpecifiers" in updates:
        merged["recipient_specifiers"] = [
            item.model_dump(exclude_none=True) if hasattr(item, "model_dump") else item
            for item in (updates["recipientSpecifiers"] or [])
        ]
    if "severity" in updates:
        merged["severity"] = updates["severity"]
    for column, key in (
        ("in_app_title_template", "inAppTitleTemplate"),
        ("in_app_body_template", "inAppBodyTemplate"),
        ("email_subject_template", "emailSubjectTemplate"),
        ("email_body_template", "emailBodyTemplate"),
    ):
        if key in updates:
            merged[column] = updates[key]
    if "enabled" in updates:
        merged["enabled"] = bool(updates["enabled"])
    return merged


def _closed_payload_error(exc: ValidationError) -> TmfApiError:
    """The closed-payload violation → a TMF 400 naming the first offending
    key (the TEST-AIR-2 / V-6 strictness lesson: an unknown or null-where-
    forbidden attribute is a 400, never silently dropped)."""
    errors = exc.errors()
    first: Any = errors[0] if errors else {}
    loc = ".".join(str(part) for part in first.get("loc", ()))
    msg = str(first.get("msg", "invalid request"))
    if "Extra inputs are not permitted" in msg and loc:
        return TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="UnknownAttribute",
            message=f"unknown attribute '{loc}'",
        )
    if "Field required" in msg and loc:
        return _missing(f"{loc} is required")
    return TmfApiError(
        TmfErrorKind.VALIDATION,
        reason="InvalidValue",
        message=f"{loc}: {msg}" if loc else msg,
    )


# --------------------------------------------------------------------------
# The read side (list / retrieve — admin-gated)
# --------------------------------------------------------------------------

#: The ``fields=`` allow-list for the rule resource (an unknown attribute is
#: a 400 ``InvalidFieldSelection`` — selection never reaches SQL).
RULE_FIELDS = frozenset(
    {
        "name",
        "category",
        "triggerKind",
        "eventTypes",
        "payloadFilter",
        "sweepWindowDays",
        "channels",
        "recipientSpecifiers",
        "severity",
        "inAppTitleTemplate",
        "inAppBodyTemplate",
        "emailSubjectTemplate",
        "emailBodyTemplate",
        "enabled",
        "createdDate",
        "lastUpdated",
    }
)

_RULE_REQUIRED = frozenset(
    {
        "name",
        "category",
        "triggerKind",
        "channels",
        "recipientSpecifiers",
        "severity",
        "inAppTitleTemplate",
        "inAppBodyTemplate",
        "emailSubjectTemplate",
        "emailBodyTemplate",
        "enabled",
        "createdDate",
        "lastUpdated",
    }
)

_UUID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)

_CATEGORIES = frozenset(
    {"jeopardy", "milestone-reached", "po-sent", "task-due", "overdue", "at-risk"}
)


def list_rules(request: TmfRequest) -> TmfResponse:
    """``GET /notificationRule`` — a page of rules (admin-gated)."""
    _authorize_rules()
    offset, limit = parse_paging(request)
    fields = parse_fields(request, RULE_FIELDS)
    enabled_raw = request.query.get("enabled")
    enabled: bool | None = None
    if enabled_raw is not None:
        if enabled_raw == "true":
            enabled = True
        elif enabled_raw == "false":
            enabled = False
        else:
            raise TmfApiError(
                TmfErrorKind.VALIDATION,
                reason="InvalidValue",
                message="enabled must be true or false",
            )
    category = request.query.get("category")
    if category is not None and category not in _CATEGORIES:
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidValue",
            message=f"unknown category '{category}'",
        )

    def work(conn: Any) -> tuple[list[dict[str, Any]], int]:
        return repository.list_rules(
            conn, enabled=enabled, category=category, offset=offset, limit=limit
        )

    rows, total = transaction(work, provider=deps.get_provider())
    items = [rule_to_response(row) for row in rows]
    items = apply_fields(items, fields, _RULE_REQUIRED)
    return TmfResponse(
        status=200, body=items, headers=paging_headers(total, len(items))
    )


def retrieve_rule(request: TmfRequest, rule_id: str) -> TmfResponse:
    """``GET /notificationRule/{id}`` — one rule (admin-gated)."""
    _authorize_rules()
    if not _UUID_RE.match(rule_id):
        raise TmfApiError(
            TmfErrorKind.VALIDATION, reason="InvalidValue", message="id must be a UUID"
        )
    fields = parse_fields(request, RULE_FIELDS)

    def work(conn: Any) -> dict[str, Any] | None:
        return repository.get_rule(conn, rule_id)

    row = transaction(work, provider=deps.get_provider())
    if row is None:
        raise TmfApiError(TmfErrorKind.NOT_FOUND, message="Notification rule not found")
    item = apply_fields([rule_to_response(row)], fields, _RULE_REQUIRED)[0]
    return TmfResponse(status=200, body=item)


# --------------------------------------------------------------------------
# The tmf_handler-wrapped routes (the REST router dispatches these)
# --------------------------------------------------------------------------

#: ``GET /notificationRule`` — authenticated, admin-gated.
list_notification_rule_handler = tmf_handler(
    list_rules, auth=config.auth_config(), handler_name="notificationRule.list"
)


def _retrieve_rule_request(request: TmfRequest) -> TmfResponse:
    return retrieve_rule(request, request.path.rsplit("/", 1)[-1])


#: ``GET /notificationRule/{id}`` — authenticated, admin-gated.
retrieve_notification_rule_handler = tmf_handler(
    _retrieve_rule_request,
    auth=config.auth_config(),
    handler_name="notificationRule.retrieve",
)

#: ``POST /notificationRule`` — authenticated, idempotent (required
#: ``Idempotency-Key``; replay returns the original status+body; a failed
#: command does not consume its key — the factory propagates exceptions so
#: the IN_PROGRESS record is deleted).
create_notification_rule_handler = tmf_handler(
    create_rule,
    auth=config.auth_config(),
    idempotency=IdempotencySpec(required=True),
    handler_name="notificationRule.create",
)


def _patch_rule_request(request: TmfRequest) -> TmfResponse:
    rule_id = request.path.rsplit("/", 1)[-1]
    return patch_rule(request, rule_id)


#: ``PATCH /notificationRule/{id}`` — authenticated, idempotent.
patch_notification_rule_handler = tmf_handler(
    _patch_rule_request,
    auth=config.auth_config(),
    idempotency=IdempotencySpec(required=True),
    handler_name="notificationRule.patch",
)


# --------------------------------------------------------------------------
# The seed ensure path (task 6.3 — ensure-by-natural-key)
# --------------------------------------------------------------------------

#: The seed rule ensure statement — ``INSERT ... ON CONFLICT (name) DO
#: NOTHING`` semantics: the rule ``name`` unique index **is** the
#: idempotency key (a re-run is a no-op). Composed with the validated
#: helper; the conflict target is the fixed natural-key index.
_SEED_INSERT = (
    "INSERT INTO notification_rule (name, category, trigger_kind, event_types, "
    "payload_filter, sweep_window_days, channels, recipient_specifiers, severity, "
    "in_app_title_template, in_app_body_template, email_subject_template, "
    "email_body_template, enabled) "
    "VALUES (%s, %s, %s, %s::jsonb, %s::jsonb, %s, %s::jsonb, %s::jsonb, %s, %s, %s, %s, %s, %s) "
    "ON CONFLICT (name) DO NOTHING"
)


def ensure_rule(conn: Any, rule: dict[str, Any]) -> bool:
    """Ensure one seed rule by natural key; returns True when this call
    inserted it, False when it already exists (a no-op re-run)."""
    import json as _json

    result = conn.execute(
        _SEED_INSERT,
        (
            rule["name"],
            rule["category"],
            rule["trigger_kind"],
            _json.dumps(rule.get("event_types") or []),
            _json.dumps(rule.get("payload_filter") or {}),
            rule.get("sweep_window_days"),
            _json.dumps(rule.get("channels") or []),
            _json.dumps(rule.get("recipient_specifiers") or []),
            rule["severity"],
            rule["in_app_title_template"],
            rule["in_app_body_template"],
            rule["email_subject_template"],
            rule["email_body_template"],
            bool(rule.get("enabled", True)),
        ),
    )
    rowcount = getattr(result, "rowcount", None)
    if isinstance(rowcount, int):
        return rowcount == 1
    # A fake without rowcount: fall back to existence (the insert committed).
    return repository.get_rule_by_name(conn, str(rule["name"])) is not None


def ensure_seed_rules(conn: Any, rules: list[dict[str, Any]]) -> dict[str, bool]:
    """Ensure the seed rules (idempotent — the name unique index is the
    key). Returns ``{name: inserted}``."""
    return {str(rule["name"]): ensure_rule(conn, rule) for rule in rules}

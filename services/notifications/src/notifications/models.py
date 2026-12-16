"""Closed Pydantic boundary models for the notification-rule commands and
the async command envelope (contract › NotificationRuleCreate /
NotificationRuleUpdate; design › Handlers).

Every model here is **closed** (``extra="forbid"``): an unknown key is a 400,
never silently dropped (the TEST-AIR-2 / m-1366 strictness lesson — V-6). The
create/patch payloads are closed against exactly the sets the contract
declares:

- ``NotificationRuleCreate`` — ``{name, category, triggerKind, eventTypes,
  payloadFilter, sweepWindowDays, channels, recipientSpecifiers, severity,
  inAppTitleTemplate, inAppBodyTemplate, emailSubjectTemplate,
  emailBodyTemplate, enabled}``;
- ``NotificationRuleUpdate`` (merge-patch) — the patchable subset.
  ``name``, ``category`` and ``triggerKind`` are **not patchable**: they are
  absent from the closed patch model, so a patch carrying them is a 400
  naming the key (replace-don't-morph, T-2).

The cross-field validation (an event rule requires ``eventTypes``; a sweep
rule forbids them; ``task-due`` requires ``sweepWindowDays``; specifier
value rules; template token balance) lives in :mod:`notifications.rules` —
the validation layer (task 3.3) — because it needs the merged rule state.

The read-side resources (``Notification``, ``NotificationDelivery``, …) are
built as response dicts by the handlers (the project-management ``reads.py``
pattern — ``fields=`` is a post-query projection over dicts); only the
command boundaries and the async command envelope are Pydantic here.
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationInfo, field_validator

__all__ = [
    "CommandEnvelope",
    "CommandName",
    "CommandPrincipal",
    "NotificationRuleCreate",
    "NotificationRuleUpdate",
    "RecipientSpecifier",
]

#: The OM-PM-81 notification categories (contract › NotificationCategory).
NotificationCategory = Literal[
    "jeopardy", "milestone-reached", "po-sent", "task-due", "overdue", "at-risk"
]

#: The delivery channels (contract › NotificationRule.channels).
Channel = Literal["in-app", "email"]

#: The rule severity (contract › NotificationRule.severity).
Severity = Literal["info", "warning", "critical"]

#: The trigger kinds (contract › NotificationRule.triggerKind).
TriggerKind = Literal["event", "sweep"]

#: The recipient-specifier kinds (contract › RecipientSpecifier.kind).
SpecifierKind = Literal["taskOwner", "projectPm", "role", "user"]


class _ClosedModel(BaseModel):
    """Closed (``extra="forbid"``) base for the boundary models."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)


class RecipientSpecifier(_ClosedModel):
    """One recipient-resolution specifier (contract › RecipientSpecifier) —
    evaluated **at event time** against current assignments (never a stored
    roster).

    ``value`` is required for ``role`` (the role name) and ``user`` (the user
    id) and must be absent for ``taskOwner`` and ``projectPm`` (the model
    validator enforces both directions — a crafted payload carrying a value
    on a valueless kind is a 400, never silently ignored).
    """

    kind: SpecifierKind
    # ``validate_default`` — the cross-field rules below MUST run when
    # ``value`` is absent (the default), not only when it is present: a
    # ``role``/``user`` specifier without its value is a 400, and a
    # ``taskOwner``/``projectPm`` specifier carrying one is a 400.
    value: str | None = Field(default=None, min_length=1, validate_default=True)

    @field_validator("value")
    @classmethod
    def _value_rules(cls, value: str | None, info: ValidationInfo) -> str | None:
        kind = info.data.get("kind")
        if kind in ("taskOwner", "projectPm") and value is not None:
            raise ValueError(f"'value' must be absent for the '{kind}' specifier")
        if kind in ("role", "user") and not value:
            raise ValueError(f"'value' is required for the '{kind}' specifier")
        return value


class NotificationRuleCreate(_ClosedModel):
    """The rule-create payload (contract › NotificationRuleCreate — closed)."""

    name: str = Field(min_length=1, max_length=128)
    category: NotificationCategory
    triggerKind: TriggerKind
    eventTypes: list[str] | None = None
    payloadFilter: dict[str, str | list[str]] | None = None
    sweepWindowDays: int | None = Field(default=None, ge=0, le=365)
    channels: list[Channel] = Field(min_length=1)
    recipientSpecifiers: list[RecipientSpecifier] = Field(min_length=1)
    severity: Severity
    inAppTitleTemplate: str = Field(min_length=1, max_length=512)
    inAppBodyTemplate: str = Field(min_length=1, max_length=4000)
    emailSubjectTemplate: str = Field(min_length=1, max_length=512)
    emailBodyTemplate: str = Field(min_length=1, max_length=20000)
    enabled: bool = True

    @field_validator("channels")
    @classmethod
    def _unique_channels(cls, value: list[Channel]) -> list[Channel]:
        if len(set(value)) != len(value):
            raise ValueError("channels must be unique")
        return value

    @field_validator("eventTypes")
    @classmethod
    def _event_type_items(cls, value: list[str] | None) -> list[str] | None:
        if value is not None and any(not item for item in value):
            raise ValueError("eventTypes items must be non-empty")
        return value


class NotificationRuleUpdate(_ClosedModel):
    """The merge-patch payload (contract › NotificationRuleUpdate — closed,
    RFC 7386). ``name``/``category``/``triggerKind`` are absent by design:
    carrying them is a 400 (the closed model rejects the unknown key).

    Setting a patchable field to ``null`` resets it to its default where one
    exists (``payloadFilter: null`` → ``{}``); ``enabled`` accepts
    ``true``/``false``.
    """

    eventTypes: list[str] | None = None
    payloadFilter: dict[str, str | list[str]] | None = None
    sweepWindowDays: int | None = Field(default=None, ge=0, le=365)
    channels: list[Channel] | None = Field(default=None, min_length=1)
    recipientSpecifiers: list[RecipientSpecifier] | None = Field(
        default=None, min_length=1
    )
    severity: Severity | None = None
    inAppTitleTemplate: str | None = Field(default=None, min_length=1, max_length=512)
    inAppBodyTemplate: str | None = Field(default=None, min_length=1, max_length=4000)
    emailSubjectTemplate: str | None = Field(default=None, min_length=1, max_length=512)
    emailBodyTemplate: str | None = Field(default=None, min_length=1, max_length=20000)
    enabled: bool | None = None

    @field_validator("channels")
    @classmethod
    def _unique_channels(cls, value: list[Channel] | None) -> list[Channel] | None:
        if value is not None and len(set(value)) != len(value):
            raise ValueError("channels must be unique")
        return value

    @field_validator("eventTypes")
    @classmethod
    def _event_type_items(cls, value: list[str] | None) -> list[str] | None:
        if value is not None and any(not item for item in value):
            raise ValueError("eventTypes items must be non-empty")
        return value


#: The async command names (design › Workflows 3 — the rule commands are the
#: component's only state-mutating management API; the other commands are
#: deliberately excluded with rationale — design › Handlers).
CommandName = Literal["createNotificationRule", "updateNotificationRule"]


class CommandPrincipal(_ClosedModel):
    """The acting principal asserted by a **trusted producer** (the R1 trust
    invariant — the project-management command-consumer pattern verbatim:
    ``sqs:SendMessage`` on the command queue + DLQ is restricted to trusted
    internal principals in CDK, task 8.1; the consumer fails closed on an
    absent/malformed principal)."""

    sub: str = Field(min_length=1)
    roles: list[str] = Field(default_factory=list)


class CommandEnvelope(_ClosedModel):
    """The async command envelope (design › Workflows 3) — closed.

    ``payload`` is validated per command by the **same** closed REST body
    models the router uses (``NotificationRuleCreate`` /
    ``NotificationRuleUpdate``) — one domain service, one result.
    ``idempotencyKey`` and ``correlationId`` carry **no** ``maxLength`` (the
    m-0139 lesson — the gateway hashes the key; the handler substitutes a
    malformed correlation id).
    """

    command: CommandName
    payload: dict[str, Any]
    idempotencyKey: str = Field(min_length=1)
    correlationId: str | None = Field(default=None, min_length=1)
    principal: CommandPrincipal

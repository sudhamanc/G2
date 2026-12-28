"""Audit trail: record shape, actor resolution, PII redaction, secret guard.

One additive module (change ``add-entity-audit-trail``, design › Shared
library) fixing the audit-record shape for every component, mirroring how
:mod:`galaxy_common.events` owns the outbox write. No existing py-common
symbol changes.

- :class:`AuditEntry` — the frozen record shape (entity, action, actor,
  correlation id, old/new/context value maps).
- :func:`resolve_actor` — actor attribution from the **verified** caller
  (never a caller-writable header or message attribute; threat-model T-5).
  Never anonymous: user → ``(sub, "human")``, client → ``(client_id,
  "system")``, no caller → the component id (or the configured ``fallback``
  for the JWT-less async consumer) as ``"system"``.
- Redaction (D3, fail-closed over-redaction): :data:`REDACTION_FIELD_PATTERNS`
  v1 — field-NAME patterns applied to **every key at any depth** of
  ``old_values``/``new_values``/``context``. Match semantics (pinned per
  threat-model TM-1 / board m-1659): **case-insensitive substring search**
  of the key name — not exact/full match (``contactEmail`` matches the
  ``email`` pattern; ``phoneExtension`` matches ``phone``). A matching key's
  value is replaced with ``[redacted]`` on **both** sides before the row is
  built; the real value appears nowhere in the entry. **Addresses are
  deliberately NOT redacted** (the demo requires the site address change
  auditable with values). The classifier is an injectable protocol — when
  change #9 delivers field classifications the list becomes data-driven with
  no spec change.
- :class:`AuditWriter` — ``write(conn, entry)`` runs **redact →
  ``assert_no_secrets`` → parameterized INSERT** on the caller's connection
  (the same DSQL transaction as the state change). A ``SecretLeakError``
  aborts the whole transaction — the audit write can never be silently
  skipped and a secret can never be persisted (threat-model I-4).

Entries **never enter the outbox** and are never published (no events; the
proposal's Out of scope). If a future change needs audit entries as events,
the transactional write path supports adding an outbox publisher later
without a spec change (ADR-0022).
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol, runtime_checkable

from galaxy_common.auth import Caller, current_caller
from galaxy_common.db import Executor
from galaxy_common.observability import get_correlation, new_correlation_id
from galaxy_common.secrets import assert_no_secrets

__all__ = [
    "ACTOR_TYPES",
    "CATALOG_ACTIONS",
    "CATALOG_ENVIRONMENTS",
    "ORCHESTRATION_ACTIONS",
    "ORCHESTRATION_ENTITY_TYPES",
    "PRODUCT_CATALOG_ENTITY_TYPES",
    "PRODUCT_ORDERING_ACTIONS",
    "PRODUCT_ORDERING_ENTITY_TYPES",
    "PROJECT_MANAGEMENT_ACTIONS",
    "PROJECT_MANAGEMENT_ENTITY_TYPES",
    "REDACTED_VALUE",
    "REDACTION_FIELD_PATTERNS",
    "SERVICE_CATALOG_ENTITY_TYPES",
    "ActorType",
    "AuditEntry",
    "AuditWriter",
    "PatternRedactionClassifier",
    "RedactionClassifier",
    "redact_values",
    "resolve_actor",
    "write_audit_entry",
]

#: Replacement written in place of a redacted PII value (design › Shared
#: library — distinct from ``galaxy_common.secrets.REDACTED``, which masks
#: secret *values* in logs; this marker replaces the whole value).
REDACTED_VALUE = "[redacted]"

#: v1 redaction field-NAME patterns (design › Shared library, finalized per
#: threat-model TM-1 / board m-1659 — implement verbatim). Matched by
#: **case-insensitive substring search** of every key name at any depth:
#: ``email`` covers ``email``/``contactEmail``/``billingEmail``/…; ``phone``
#: covers ``phone``/``telephone``/``phoneExtension``. Addresses are
#: deliberately NOT in this list (the demo's address-change scenario needs
#: the values visible; the spec classes PII as contact/identity fields).
REDACTION_FIELD_PATTERNS: tuple[str, ...] = (
    "telephone",
    "phone",
    "mobile",
    "fax",
    "email",
    "contactName",
    "contact_name",
    "idNumber",
    "passport",
    "ssn",
    "taxId",
    "identityDocument",
    "nameOnDocument",
)

#: The actor-type vocabulary — identical CHECK enum in all three tables.
ActorType = Literal["human", "system", "agent"]

#: Actor types (the DDL ``actor_type`` CHECK vocabulary, all components).
ACTOR_TYPES: frozenset[str] = frozenset({"human", "system", "agent"})

# Per-component entityType/action vocabularies (design › Data model / D7).
# These mirror the per-component DDL CHECK enums and the contract enums
# exactly (contract tests cross-check all three); the writer validates every
# entry against the vocabularies the component passes to it.
PRODUCT_ORDERING_ENTITY_TYPES: frozenset[str] = frozenset(
    {"productOrder", "productOrderItem"}
)
PRODUCT_ORDERING_ACTIONS: frozenset[str] = frozenset(
    {"create", "update", "stateChange", "revise", "reject"}
)
PROJECT_MANAGEMENT_ENTITY_TYPES: frozenset[str] = frozenset(
    {"projectSite", "projectTask", "raItem"}
)
PROJECT_MANAGEMENT_ACTIONS: frozenset[str] = frozenset(
    {"create", "update", "stateChange"}
)
# add-capability-registry (design › Detailed design §3.3, threat-model V-10):
# entity_type widened with ``manualTask`` to match the orchestration audit
# CHECK (migrations 0031-0033) and the contract ``AuditEntityType`` enum;
# the action vocabulary is unchanged (manual-task transitions use
# ``stateChange``).
ORCHESTRATION_ENTITY_TYPES: frozenset[str] = frozenset(
    {"plan", "planItem", "manualTask"}
)
ORCHESTRATION_ACTIONS: frozenset[str] = frozenset(
    {
        "stateChange",
        "retry",
        "skip",
        "compensate",
        "cancel",
        "jeopardyRaised",
        "jeopardyCleared",
        "revisionUntouched",
        "revisionAdded",
        "revisionAmended",
        "revisionCancelled",
        "revisionRejected",
    }
)

# Catalog vocabularies (add-catalog-effective-dates-and-promotion, design ›
# Data model). The two catalogs share one action vocabulary and one environment
# vocabulary; their entity_type sets differ (the service catalog also audits
# decomposition rules). These mirror the per-catalog DDL CHECK enums and the
# contract enums exactly (contract tests cross-check all three).
CATALOG_ACTIONS: frozenset[str] = frozenset(
    {
        "created",
        "updated",
        "lifecycleTransition",
        "deleted",
        "expiryRetired",
        "promotionCreated",
        "promotionApproved",
        "promotionRejected",
        "promotionCancelled",
        "promotionApplied",
        "promotionRolledBack",
    }
)
PRODUCT_CATALOG_ENTITY_TYPES: frozenset[str] = frozenset(
    {"productSpecification", "promotionRequest"}
)
SERVICE_CATALOG_ENTITY_TYPES: frozenset[str] = frozenset(
    {"serviceSpecification", "decompositionRule", "promotionRequest"}
)
CATALOG_ENVIRONMENTS: frozenset[str] = frozenset({"dev", "test", "prod"})

# Table names are interpolated into SQL (identifiers cannot be parameterized),
# so they are validated against this regex and are never user input (E-2).
# ``fullmatch`` — pinned per the design: no trailing-newline acceptance (a
# ``$``-anchored ``match`` would accept ``"audit_record\n"``).
_TABLE_NAME_RE = re.compile(r"[a-z_][a-z0-9_]*")


@runtime_checkable
class RedactionClassifier(Protocol):
    """Decides whether a field NAME must be redacted (injectable, design D3).

    The v1 built-in is :class:`PatternRedactionClassifier` (the
    :data:`REDACTION_FIELD_PATTERNS` substring list). When change #9
    (party enrichment) delivers field classifications, a data-driven
    classifier implementing this protocol replaces the built-in with no
    spec change.
    """

    def should_redact(self, key: str) -> bool: ...


class PatternRedactionClassifier:
    """The v1 built-in classifier.

    Case-insensitive **substring** search of the key name against
    :data:`REDACTION_FIELD_PATTERNS` (TM-1 semantics — exact/full match
    would miss ``contactEmail`` under ``email`` and ``phoneExtension``
    under ``phone``).
    """

    def __init__(self, patterns: Sequence[str] = REDACTION_FIELD_PATTERNS) -> None:
        self._patterns = tuple(pattern.lower() for pattern in patterns)

    def should_redact(self, key: str) -> bool:
        lowered = key.lower()
        return any(pattern in lowered for pattern in self._patterns)


_DEFAULT_CLASSIFIER: RedactionClassifier = PatternRedactionClassifier()


def _redact_item(value: Any, classifier: RedactionClassifier) -> Any:
    """Redact one non-key value (list items, nested structures)."""
    if isinstance(value, dict):
        return redact_values(value, classifier)
    if isinstance(value, (list, tuple)):
        return [_redact_item(item, classifier) for item in value]
    return value


def redact_values(
    values: Mapping[str, Any],
    classifier: RedactionClassifier | None = None,
) -> dict[str, Any]:
    """Return a copy of ``values`` with every matched key's value redacted.

    Applies the classifier to **every key name at any depth** of nested
    dicts and dicts inside lists; a matching key's value is replaced with
    :data:`REDACTED_VALUE` (the real value appears nowhere in the result).
    The input is never mutated — the entry's own maps stay intact for the
    caller; only the built row carries the redacted copy.
    """
    cls = classifier if classifier is not None else _DEFAULT_CLASSIFIER
    return {
        key: (REDACTED_VALUE if cls.should_redact(key) else _redact_item(value, cls))
        for key, value in values.items()
    }


def resolve_actor(
    caller: Caller | None,
    *,
    component: str,
    fallback: str | None = None,
) -> tuple[str, ActorType]:
    """Resolve the audit actor of one operation (design D8; threat-model T-5).

    - ``caller.kind == "user"`` → ``(sub, "human")``;
    - ``caller.kind == "client"`` → ``(client_id, "system")`` (for M2M
      tokens ``subject == client_id`` by the delivered TM-01 rule);
    - no caller (coordinator, sweeper, consumer, timer steps) →
      ``(component, "system")``;
    - ``fallback`` covers the one path with no JWT at all — the
      product-ordering async consumer attributes the submitting system from
      its configured identity (``GALAXY_ASYNC_INTAKE_SYSTEM_ID``).

    **Never anonymous**: an empty component (and empty fallback) raises.
    The ``agent`` actor type stays in the CHECK vocabularies with a
    documented resolver extension point (a Cognito agent-identity claim,
    when an agent ever acts on its own identity); today agent tool calls
    carry the caller's own token, so agent-mediated actions attribute to
    the human.
    """
    if caller is not None:
        if not caller.subject:
            raise ValueError("audit actor must never be anonymous")
        if caller.kind == "user":
            return (caller.subject, "human")
        return (caller.subject, "system")
    if not component:
        raise ValueError("audit actor must never be anonymous")
    actor_id = fallback if fallback else component
    if not actor_id:
        raise ValueError("audit actor must never be anonymous")
    return (actor_id, "system")


@dataclass(frozen=True)
class AuditEntry:
    """One immutable audit record (design › Shared library / Data model).

    ``entity_id`` is the entity's caller-facing business handle (semantics
    per component — design › Data model); ``order_id`` is the join key
    where applicable (NULL for project-management entities and for
    reject-only orders that were never stored). ``old_values``/``new_values``
    carry the changed-field maps; ``context`` carries stable domain reason
    codes — never exception text or payloads.

    ``environment`` is the catalog dimension (add-catalog-effective-dates-
    and-promotion): the environment of the audited change (``dev``/``test``/
    ``prod``). It is ``None`` for the order components (whose audit tables
    carry ``order_id`` instead); a catalog writer constructed with an
    ``environments`` vocabulary requires it on every entry.
    """

    entity_type: str
    entity_id: str
    action: str
    actor_id: str
    actor_type: ActorType
    correlation_id: str
    order_id: str | None = None
    environment: str | None = None
    old_values: dict[str, Any] = field(default_factory=dict)
    new_values: dict[str, Any] = field(default_factory=dict)
    context: dict[str, Any] = field(default_factory=dict)


class AuditWriter:
    """Inserts audit rows inside the caller's transaction (same connection).

    The state change and the audit row commit atomically or not at all.
    ``write`` runs **redact → ``assert_no_secrets`` → parameterized INSERT**
    (fail-closed): a secret-shaped value raises ``SecretLeakError`` and
    aborts the whole state-change transaction — no silent audit gap, nothing
    at rest (threat-model I-4). Entries never enter the outbox.

    The table name and the vocabularies are constructor-validated code
    constants — a misconfiguration cannot point a writer at another table
    or accept an out-of-vocabulary entry (design › Configuration).

    **Column shape (two variants).** The order components (product-ordering,
    project-management, orchestration) write the ADR-0021 shape with an
    ``order_id`` join column (the default). The catalogs (add-catalog-
    effective-dates-and-promotion) write the same record shape **plus an
    ``environment`` column and no ``order_id``** (catalogs have no orders):
    constructing the writer with an ``environments`` vocabulary selects that
    shape, validates ``entry.environment`` against it, and requires it on
    every entry.
    """

    #: The order-component column shape (ADR-0021, with ``order_id``).
    _ORDER_COLUMNS: tuple[str, ...] = (
        "entity_type",
        "entity_id",
        "order_id",
        "action",
        "actor_id",
        "actor_type",
        "correlation_id",
        "old_values",
        "new_values",
        "context",
    )
    #: The catalog column shape (ADR-0021 + ``environment``, no ``order_id``).
    _CATALOG_COLUMNS: tuple[str, ...] = (
        "entity_type",
        "entity_id",
        "environment",
        "action",
        "actor_id",
        "actor_type",
        "correlation_id",
        "old_values",
        "new_values",
        "context",
    )
    #: The jsonb value-map columns (serialized to JSON strings on the way out).
    _JSONB_COLUMNS: frozenset[str] = frozenset({"old_values", "new_values", "context"})

    def __init__(
        self,
        table: str,
        *,
        entity_types: frozenset[str],
        actions: frozenset[str],
        actor_types: frozenset[str] = ACTOR_TYPES,
        environments: frozenset[str] | None = None,
        classifier: RedactionClassifier | None = None,
    ) -> None:
        if not _TABLE_NAME_RE.fullmatch(table):
            raise ValueError(f"invalid audit table name: {table!r}")
        self._table = table
        self._entity_types = entity_types
        self._actions = actions
        self._actor_types = actor_types
        self._environments = environments
        self._classifier = classifier
        # The column shape is fixed by whether an environments vocabulary was
        # supplied (catalog shape) or not (order shape). Identifiers cannot be
        # parameterized; the table name is validated above and the column names
        # are code constants — never user input (E-2, mirroring OutboxWriter).
        # Every VALUE is parameterized (§8.4 rule 10).
        self._columns = (
            self._CATALOG_COLUMNS if environments is not None else self._ORDER_COLUMNS
        )
        placeholders = ", ".join(["%s"] * len(self._columns))
        self._insert_sql = (
            f"INSERT INTO {table} ({', '.join(self._columns)}) VALUES ({placeholders})"
        )

    def write(self, conn: Executor, entry: AuditEntry) -> None:
        """Redact, guard and insert one audit entry on ``conn``.

        Raises :class:`ValueError` for an out-of-vocabulary
        ``entity_type``/``action``/``actor_type``/``environment`` (fail closed,
        before any SQL) and :class:`~galaxy_common.secrets.SecretLeakError` for
        a secret-shaped value (the caller's transaction aborts with it).
        """
        conn.execute(self._insert_sql, self._guarded_row(entry))

    def write_if_absent(
        self,
        conn: Executor,
        entry: AuditEntry,
        *,
        fold_sql: str,
        fold_params: tuple[Any, ...],
    ) -> None:
        """Conditional insert — the row is written only when ``fold_sql``
        matches nothing (add-entity-audit-trail RC-AUD-1 ruling, m-2139).

        Runs the **same** vocabulary validation, redaction and fail-closed
        secret guard as :meth:`write` (the guard ordering is non-negotiable:
        redact → ``assert_no_secrets`` → parameterized INSERT), then issues
        ``INSERT … SELECT … WHERE NOT EXISTS (fold_sql)`` in one statement —
        the fold and the insert are atomic within the caller's transaction
        (DSQL serializable isolation + the OCC retry settle concurrent
        replays: the loser retries, sees the committed row and folds).

        ``fold_sql`` is a caller-provided ``SELECT 1 FROM <this table> WHERE
        …`` subquery with ``%s`` placeholders (its values in ``fold_params``)
        — caller code, never user input (same trust level as the validated
        table name). The fold key is the caller's decision; the library adds
        no unique constraint (D4: a legitimate ``stateChange`` may repeat).
        """
        values = self._guarded_row(entry)
        cols = ", ".join(self._columns)
        placeholders = ", ".join(["%s"] * len(self._columns))
        sql = (
            f"INSERT INTO {self._table} ({cols}) SELECT {placeholders} "
            f"WHERE NOT EXISTS ({fold_sql})"
        )
        conn.execute(sql, (*values, *fold_params))

    def _guarded_row(self, entry: AuditEntry) -> tuple[Any, ...]:
        """Validate the vocabularies, redact and secret-guard one entry, and
        return the INSERT's parameter tuple in :attr:`_columns` order (shared
        by :meth:`write` and :meth:`write_if_absent` — one pipeline, one guard
        ordering)."""
        if entry.entity_type not in self._entity_types:
            raise ValueError(
                f"entity_type {entry.entity_type!r} outside the component vocabulary"
            )
        if entry.action not in self._actions:
            raise ValueError(
                f"action {entry.action!r} outside the component vocabulary"
            )
        if entry.actor_type not in self._actor_types:
            raise ValueError(
                f"actor_type {entry.actor_type!r} outside the actor vocabulary"
            )
        if (
            self._environments is not None
            and entry.environment not in self._environments
        ):
            # Catalog shape: the environment is required and vocabulary-checked.
            raise ValueError(
                f"environment {entry.environment!r} outside the component vocabulary"
            )
        # Redact FIRST (D3): the real PII value must never reach the guard,
        # the row or the database — both sides, every key at any depth.
        old = redact_values(entry.old_values, self._classifier)
        new = redact_values(entry.new_values, self._classifier)
        context = redact_values(entry.context, self._classifier)
        values: dict[str, Any] = {
            "entity_type": entry.entity_type,
            "entity_id": entry.entity_id,
            "action": entry.action,
            "actor_id": entry.actor_id,
            "actor_type": entry.actor_type,
            "correlation_id": entry.correlation_id,
            "old_values": old,
            "new_values": new,
            "context": context,
        }
        if self._environments is not None:
            values["environment"] = entry.environment
        else:
            values["order_id"] = entry.order_id
        # Fail-closed secret guard (I-4): runs over the FULL built row before
        # any INSERT. A secret-shaped value raises SecretLeakError, which
        # aborts the whole state-change transaction — the audit write can
        # never be silently skipped.
        assert_no_secrets(values, context="audit entry")
        return tuple(
            json.dumps(values[column])
            if column in self._JSONB_COLUMNS
            else values[column]
            for column in self._columns
        )


# --------------------------------------------------------------------------
# Platform audit (identity_audit_entry) — lifted from identity-access
# (add-pm-assignment-and-checklists, design › Handlers › Audit helper, TM-5).
# --------------------------------------------------------------------------

#: The platform audit INSERT (the delivered identity-access ``assignments.py``
#: pattern — byte-identical). The platform audit table ``identity_audit_entry``
#: and every component's INSERT grant are delivered (the shared policy helper
#: already writes denied/failed entries here from every component), so this
#: helper needs no new grant.
_PLATFORM_AUDIT_INSERT_SQL = (
    "INSERT INTO identity_audit_entry "
    "(actor, actor_kind, action, target, outcome, correlation_id) "
    "VALUES (%s, %s, %s, %s, %s, %s)"
)


def write_audit_entry(
    conn: Executor,
    *,
    action: str,
    target: str,
    outcome: str = "success",
    caller: Caller | None = None,
) -> None:
    """Append one platform audit entry inside the caller's open transaction.

    ``conn`` is the executor of the surrounding :func:`galaxy_common.db.
    transaction` — the entry commits atomically with the change it records
    (rule/template CRUD, supervision assignments). The actor defaults to the
    verified caller of the current request (never a caller-writable header);
    the correlation id is the active request's. This is the **platform** audit
    (``identity_audit_entry`` — who changed which config/supervision and when),
    distinct from the entity :class:`AuditWriter` above (the per-entity trail,
    change #18). Append-only by convention — no update/delete surface exists.
    """
    resolved = caller if caller is not None else current_caller()
    correlation = get_correlation()
    correlation_id = correlation.correlation_id if correlation else new_correlation_id()
    actor = resolved.subject if resolved is not None else "anonymous"
    actor_kind = resolved.kind if resolved is not None else "user"
    conn.execute(
        _PLATFORM_AUDIT_INSERT_SQL,
        (actor, actor_kind, action, target, outcome, correlation_id),
    )

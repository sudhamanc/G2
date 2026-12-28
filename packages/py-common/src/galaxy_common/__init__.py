"""galaxy_common — the shared Galaxy library.

One distribution, seven areas plus a handler factory:

- :mod:`galaxy_common.observability` — correlation-aware structured logging,
  tracing/metrics setup, correlation across asynchronous boundaries.
- :mod:`galaxy_common.tmf` — TMF base resource and error models, status mapping.
- :mod:`galaxy_common.db` — DSQL access, bounded jittered OCC retry,
  validated SQL composition, migrations.
- :mod:`galaxy_common.events` — transactional outbox, CloudEvents envelope,
  Publisher protocol.
- :mod:`galaxy_common.outbox` — the shared post-commit publish tail
  (OutboxBinding, the conditional mark; ADR-0032).
- :mod:`galaxy_common.idempotency` — idempotency key resolution and the
  idempotent command wrapper.
- :mod:`galaxy_common.jsonsafe` — Decimal → number JSON-safety helpers
  (DynamoDB reads / DSQL NUMERIC columns; BB-DEV-5).
- :mod:`galaxy_common.auth` — handler-side JWT authentication (RS256/JWKS,
  TMF-shaped 401, verified-caller contextvar; add-identity-access).
- :mod:`galaxy_common.policy` — the single authorization decision path:
  fail-closed Verified Permissions decisions with deny/503 audit (add-identity-access).
- :mod:`galaxy_common.secrets` — redaction filter and secret-pattern guard.
- :mod:`galaxy_common.audit` — audit-trail record shape, actor resolution,
  PII redaction and the fail-closed transactional audit writer
  (add-entity-audit-trail).
- :mod:`galaxy_common.handler` — the ``tmf_handler`` factory wiring all areas.
- :mod:`galaxy_common.testing` — TEST-ONLY fakes (TM-05).

Design rule: nothing imports boto3/psycopg in a way that requires an AWS
environment at import time (imports are lazy where AWS is needed), so unit
tests can import :mod:`galaxy_common` anywhere.

The curated public re-export list lives in ``__all__`` below and grows with
each area as it lands.
"""

from galaxy_common.audit import (
    ACTOR_TYPES,
    ORCHESTRATION_ACTIONS,
    ORCHESTRATION_ENTITY_TYPES,
    PRODUCT_ORDERING_ACTIONS,
    PRODUCT_ORDERING_ENTITY_TYPES,
    PROJECT_MANAGEMENT_ACTIONS,
    PROJECT_MANAGEMENT_ENTITY_TYPES,
    REDACTED_VALUE,
    REDACTION_FIELD_PATTERNS,
    ActorType,
    AuditEntry,
    AuditWriter,
    PatternRedactionClassifier,
    RedactionClassifier,
    redact_values,
    resolve_actor,
)
from galaxy_common.auth import (
    AuthConfig,
    Caller,
    authenticate,
    current_caller,
    use_caller,
)
from galaxy_common.db import (
    DbConfig,
    DsqlConnectionProvider,
    Executor,
    OccExhaustedError,
    column_list,
    count_from,
    delete_from,
    insert_into,
    insert_select_if_absent,
    is_retryable,
    migrate,
    order_by_clause,
    safe_identifier,
    select_from,
    transaction,
    update_from,
)
from galaxy_common.events import (
    OUTBOX_DDL,
    EventSpec,
    HttpTransport,
    HubPublisher,
    HubPublishError,
    OutboxRow,
    OutboxWriter,
    Publisher,
    build_envelope,
    envelope_identifier_values,
    tmf_event_payload,
)
from galaxy_common.handler import TmfRequest, TmfResponse, tmf_handler
from galaxy_common.idempotency import (
    IdempotencyGateway,
    IdempotencySpec,
    build_effective_key,
    resolve_idempotency_key,
    resolve_principal,
)
from galaxy_common.jsonsafe import json_default, json_safe
from galaxy_common.observability import (
    CORRELATION_HEADER,
    get_correlation,
    invoke_async,
    new_correlation_id,
    restore_correlation,
    stamp_async_invocation,
    use_correlation,
)
from galaxy_common.outbox import OutboxBinding, mark_outbox_published
from galaxy_common.policy import IsAuthorizedResult, PolicyClient, authorize
from galaxy_common.secrets import RedactionFilter, SecretLeakError, assert_no_secrets
from galaxy_common.tmf import (
    TmfApiError,
    TmfError,
    TmfErrorKind,
    TmfResource,
    tmf_error_response,
)

__all__ = [
    "ACTOR_TYPES",
    "CORRELATION_HEADER",
    "ORCHESTRATION_ACTIONS",
    "ORCHESTRATION_ENTITY_TYPES",
    "OUTBOX_DDL",
    "PRODUCT_ORDERING_ACTIONS",
    "PRODUCT_ORDERING_ENTITY_TYPES",
    "PROJECT_MANAGEMENT_ACTIONS",
    "PROJECT_MANAGEMENT_ENTITY_TYPES",
    "REDACTED_VALUE",
    "REDACTION_FIELD_PATTERNS",
    "ActorType",
    "AuditEntry",
    "AuditWriter",
    "AuthConfig",
    "Caller",
    "DbConfig",
    "DsqlConnectionProvider",
    "EventSpec",
    "Executor",
    "HttpTransport",
    "HubPublishError",
    "HubPublisher",
    "IdempotencyGateway",
    "IdempotencySpec",
    "IsAuthorizedResult",
    "OccExhaustedError",
    "OutboxBinding",
    "OutboxRow",
    "OutboxWriter",
    "PatternRedactionClassifier",
    "PolicyClient",
    "Publisher",
    "RedactionClassifier",
    "RedactionFilter",
    "SecretLeakError",
    "TmfApiError",
    "TmfError",
    "TmfErrorKind",
    "TmfRequest",
    "TmfResource",
    "TmfResponse",
    "assert_no_secrets",
    "authenticate",
    "authorize",
    "build_effective_key",
    "build_envelope",
    "column_list",
    "count_from",
    "current_caller",
    "delete_from",
    "envelope_identifier_values",
    "get_correlation",
    "insert_into",
    "insert_select_if_absent",
    "invoke_async",
    "is_retryable",
    "json_default",
    "json_safe",
    "mark_outbox_published",
    "migrate",
    "new_correlation_id",
    "order_by_clause",
    "redact_values",
    "resolve_actor",
    "resolve_idempotency_key",
    "resolve_principal",
    "restore_correlation",
    "safe_identifier",
    "select_from",
    "stamp_async_invocation",
    "tmf_error_response",
    "tmf_event_payload",
    "tmf_handler",
    "transaction",
    "update_from",
    "use_caller",
    "use_correlation",
]

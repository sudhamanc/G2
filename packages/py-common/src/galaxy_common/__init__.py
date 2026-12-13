"""galaxy_common — the shared Galaxy library.

One distribution, seven areas plus a handler factory:

- :mod:`galaxy_common.observability` — correlation-aware structured logging,
  tracing/metrics setup, correlation across asynchronous boundaries.
- :mod:`galaxy_common.tmf` — TMF base resource and error models, status mapping.
- :mod:`galaxy_common.db` — DSQL access, bounded jittered OCC retry, migrations.
- :mod:`galaxy_common.events` — transactional outbox, CloudEvents envelope,
  Publisher protocol.
- :mod:`galaxy_common.idempotency` — idempotency key resolution and the
  idempotent command wrapper.
- :mod:`galaxy_common.jsonsafe` — Decimal → number JSON-safety helpers
  (DynamoDB reads / DSQL NUMERIC columns; BB-DEV-5).
- :mod:`galaxy_common.auth` — handler-side JWT authentication (RS256/JWKS,
  TMF-shaped 401, verified-caller contextvar; add-identity-access).
- :mod:`galaxy_common.policy` — the single authorization decision path:
  fail-closed Verified Permissions decisions with deny/503 audit (add-identity-access).
- :mod:`galaxy_common.secrets` — redaction filter and secret-pattern guard.
- :mod:`galaxy_common.handler` — the ``tmf_handler`` factory wiring all areas.
- :mod:`galaxy_common.testing` — TEST-ONLY fakes (TM-05).

Design rule: nothing imports boto3/psycopg in a way that requires an AWS
environment at import time (imports are lazy where AWS is needed), so unit
tests can import :mod:`galaxy_common` anywhere.

The curated public re-export list lives in ``__all__`` below and grows with
each area as it lands.
"""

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
    is_retryable,
    migrate,
    transaction,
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
    "CORRELATION_HEADER",
    "OUTBOX_DDL",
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
    "OutboxRow",
    "OutboxWriter",
    "PolicyClient",
    "Publisher",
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
    "current_caller",
    "envelope_identifier_values",
    "get_correlation",
    "invoke_async",
    "is_retryable",
    "json_default",
    "json_safe",
    "migrate",
    "new_correlation_id",
    "resolve_idempotency_key",
    "resolve_principal",
    "restore_correlation",
    "stamp_async_invocation",
    "tmf_error_response",
    "tmf_event_payload",
    "tmf_handler",
    "transaction",
    "use_caller",
    "use_correlation",
]

"""Idempotency: key resolution and the idempotent command wrapper.

Two entry points feed one mechanism (AGENTS.md §8.2): an ``Idempotency-Key``
header or a caller-declared natural key (e.g. CPQ ``externalId``). The resolved
key is scoped to the authenticated principal and hashed by Powertools'
``@idempotent`` (DynamoDB persistence), so a duplicate submission returns the
original result and side effects execute at most once per key.

**Principal scoping (TM-01).** The stamped effective key is
``{handler}#{principal}#{hash(resolved_key)}`` — *not* the raw caller-supplied
value. The principal is the **verified** caller: ``galaxy_common.auth``
stores the authenticated principal in a contextvar inside ``tmf_handler``
(handler-side JWT authentication, add-identity-access), and
:func:`resolve_principal` reads it first — the ``sub`` for users, the
``client_id`` (which equals ``sub``) for M2M clients. It never reads a
caller-writable header, so caller B presenting the same ``Idempotency-Key``
value as caller A gets an independent record (no cross-tenant replay). For a
future gateway-authorizer API the principal falls back to the verified
authorizer JWT claims, then ``"anonymous"``.

**Secret guard (TM-04).** ``assert_no_secrets`` runs on the serialized response
body **inside** the decorated function, before Powertools persists it. A
``SecretLeakError`` propagates through the decorator (which deletes the
IN_PROGRESS record, so the key is not consumed) and is mapped to a contained 500.

**Entry-independent record key (RC-1 / m-0943).** Powertools' default record-key
prefix embeds ``AWS_LAMBDA_FUNCTION_NAME`` (``{function-name}.{qualname}#hash``),
which differs between the REST router and the async command-consumer Lambdas —
the same principal-scoped effective key would get two records, and a
cross-entry duplicate (the same ``Idempotency-Key`` submitted through the other
entry) would execute again. The gateway therefore configures its persistence
layer with the fixed :data:`GALAXY_IDEMPOTENCY_KEY_PREFIX`, so **one record per
effective key exists on every entry** (D6/R12). Records written before this
change (keyed ``{function-name}.{qualname}#…``) are orphaned — accepted for a
showcase; they expire with the 24 h retention.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import random
import time
from collections.abc import Callable
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any

from aws_lambda_powertools import Metrics
from aws_lambda_powertools.utilities.idempotency import (
    DynamoDBPersistenceLayer,
    IdempotencyConfig,
    idempotent,
)
from aws_lambda_powertools.utilities.idempotency.exceptions import (
    IdempotencyAlreadyInProgressError,
    IdempotencyItemNotFoundError,
)
from aws_lambda_powertools.utilities.idempotency.persistence.base import (
    BasePersistenceLayer,
)
from aws_lambda_powertools.utilities.idempotency.persistence.datarecord import (
    STATUS_CONSTANTS,
)

from galaxy_common.auth import current_caller
from galaxy_common.invocation import current_lambda_context
from galaxy_common.secrets import assert_no_secrets
from galaxy_common.tmf import TmfApiError, TmfErrorKind

__all__ = [
    "GALAXY_IDEMPOTENCY_KEY_FIELD",
    "GALAXY_IDEMPOTENCY_KEY_PREFIX",
    "IdempotencyGateway",
    "IdempotencySpec",
    "build_effective_key",
    "resolve_idempotency_key",
    "resolve_principal",
]

_logger = logging.getLogger(__name__)

#: The event field carrying the stamped effective idempotency key.
GALAXY_IDEMPOTENCY_KEY_FIELD = "_galaxy_idempotency_key"

#: The fixed record-key prefix (RC-1 / m-0943): the record key is
#: ``{prefix}#{hash(effective_key)}`` — the Lambda function name is **out** of
#: the key, so the REST router and the async command-consumer (different
#: Lambdas) share one record per principal-scoped effective key (D6/R12). The
#: effective key already scopes per handler + principal (TM-01), so the prefix
#: cannot collide across components sharing the table.
GALAXY_IDEMPOTENCY_KEY_PREFIX = "galaxy-idempotency"

#: Header name (case-insensitive) for the caller-supplied idempotency key.
_IDEMPOTENCY_KEY_HEADER = "idempotency-key"

#: Read-only HTTP methods (ICA-13): a request with one of these methods is
#: never idempotency-wrapped, even when it carries an ``Idempotency-Key``
#: header — persisting a GET's response would replay stale reads for 24 h.
#: The contract documents the header on commands only.
_READ_ONLY_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})

#: Default retention for idempotency records (24 h).
_EXPIRES_AFTER_SECONDS = 86400

#: Carries the already-parsed request from ``execute`` into the decorated core
#: so the event is parsed once per invocation (review-code-3). Set by
#: ``execute`` for the duration of one invocation; read inside the decorated
#: function. A ContextVar keeps this safe across threads/async tasks.
_current_request: ContextVar[Any] = ContextVar("galaxy_idempotency_request")


@dataclass(frozen=True)
class IdempotencySpec:
    """Declares how a command's idempotency key is resolved.

    ``natural_key`` extracts a caller-declared natural key (e.g. CPQ
    ``externalId``) from the request; it receives the parsed request object.
    ``required`` — §8.2: commands require an ``Idempotency-Key`` or a natural
    key; when required and neither is present, resolution raises a 400.
    """

    natural_key: Callable[[Any], str | None] | None = None
    required: bool = True


def resolve_idempotency_key(request: Any, spec: IdempotencySpec) -> str | None:
    """Resolve the idempotency key: header first, then the natural key.

    The ``Idempotency-Key`` header is matched case-insensitively and wins. When
    absent, ``spec.natural_key`` is consulted. When neither yields a key and
    ``spec.required`` is True, raises ``TmfApiError(VALIDATION,
    reason="MissingIdempotencyKey")`` (→ 400). With ``required=False`` and no
    key, returns None (the command runs without idempotency protection).
    """
    headers: dict[str, str] = getattr(request, "headers", {}) or {}
    lowered = {key.lower(): value for key, value in headers.items()}
    header_key = lowered.get(_IDEMPOTENCY_KEY_HEADER)
    if header_key:
        return header_key

    if spec.natural_key is not None:
        natural = spec.natural_key(request)
        if natural:
            return str(natural)

    if spec.required:
        raise TmfApiError(TmfErrorKind.VALIDATION, reason="MissingIdempotencyKey")
    return None


def build_effective_key(handler: str, principal: str, resolved_key: str) -> str:
    """Build the principal-scoped effective key (TM-01).

    ``{handler}#{principal}#{hash(resolved_key)}`` — the handler scopes keys to
    a component, the principal scopes them to an authenticated caller, and the
    hash of the resolved key keeps the stored value bounded. Two callers
    presenting the same ``resolved_key`` get different effective keys, so their
    records never collide.
    """
    digest = hashlib.sha256(resolved_key.encode("utf-8")).hexdigest()
    return f"{handler}#{principal}#{digest}"


def resolve_principal(event: dict[str, Any]) -> str:
    """Resolve the authenticated principal (TM-01 binding).

    Reads the **verified-caller contextvar first**: when
    :func:`galaxy_common.auth.current_caller` is set (``tmf_handler``
    authenticated the request), the principal is that caller's ``subject`` —
    the ``sub`` for users, the ``client_id`` (``sub == client_id``) for M2M
    clients, used as-is. Otherwise it falls back to the API Gateway v2
    request context's JWT claims (``requestContext.authorizer.jwt.claims`` —
    ``sub`` / ``client_id``) for a future gateway-authorizer API, then
    ``"anonymous"``. Never a caller-writable header, so the fallback cannot be
    spoofed.
    """
    caller = current_caller()
    if caller is not None:
        return caller.subject

    request_context = event.get("requestContext") or {}
    authorizer = request_context.get("authorizer") or {}
    jwt = authorizer.get("jwt") or {}
    claims: Any = jwt.get("claims") or {}
    if isinstance(claims, str):
        try:
            claims = json.loads(claims)
        except json.JSONDecodeError:
            claims = {}
    if not isinstance(claims, dict):
        return "anonymous"
    for claim in ("sub", "client_id"):
        value = claims.get(claim)
        if value:
            return str(value)
    return "anonymous"


class IdempotencyGateway:
    """The idempotent command wrapper for one handler (task 7.2).

    Wraps a *core* callable — ``core(request) -> proxy-response dict`` — with
    Powertools' ``@idempotent`` (DynamoDB persistence), the principal-scoped key
    stamping, the bounded concurrent-duplicate wait loop, the secret guard and
    the response size guard.

    The core receives the **already-parsed request** (the event is parsed once
    per invocation, review-code-3) and returns the final API Gateway proxy dict
    (``statusCode`` + JSON ``body`` + ``headers``), so the **stored** result is
    status + body + headers and duplicates replay exactly that.
    """

    def __init__(
        self,
        handler_name: str,
        spec: IdempotencySpec,
        core: Callable[[Any], dict[str, Any]],
        *,
        persistence: BasePersistenceLayer | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.handler_name = handler_name
        self.spec = spec
        self._core = core
        self._persistence = persistence
        self._sleep = sleep
        self._metrics = Metrics()
        # The decorated function (and, if not injected, the persistence layer)
        # are resolved lazily on the first keyed invocation so a missing
        # IDEMPOTENCY_TABLE_NAME fails with a clear RuntimeError at first use
        # rather than an opaque KeyError at import (review-code-4).
        self._decorated: Callable[[dict[str, Any], Any], dict[str, Any]] | None = None
        self._config: IdempotencyConfig | None = None

    def _ensure_decorated(self) -> Callable[[dict[str, Any], Any], dict[str, Any]]:
        """Build the ``@idempotent``-decorated core on first use (review-code-4)."""
        if self._decorated is not None:
            return self._decorated
        persistence = self._persistence
        if persistence is None:
            table_name = os.environ.get("IDEMPOTENCY_TABLE_NAME")
            if not table_name:
                raise RuntimeError(
                    "IDEMPOTENCY_TABLE_NAME is required when a handler uses "
                    "idempotency; set it to the DynamoDB idempotency table name"
                )
            persistence = DynamoDBPersistenceLayer(table_name=table_name)
        config = IdempotencyConfig(
            event_key_jmespath=GALAXY_IDEMPOTENCY_KEY_FIELD,
            raise_on_no_idempotency_key=True,
            expires_after_seconds=_EXPIRES_AFTER_SECONDS,
        )
        self._config = config
        # Align the persistence layer with the gateway's record key BEFORE the
        # decorated core ever runs (RC-1 / m-0943): the fixed ``key_prefix``
        # keeps the record key entry-independent (the Lambda function name
        # leaves the key), and Powertools' first-configure-wins makes the
        # decorator's later configure a no-op. Also required by
        # :meth:`peek_duplicate`, which reads the record before the decorated
        # core would configure the layer.
        persistence.configure(config=config, key_prefix=GALAXY_IDEMPOTENCY_KEY_PREFIX)

        @idempotent(
            persistence_store=persistence,
            config=config,
            key_prefix=GALAXY_IDEMPOTENCY_KEY_PREFIX,
        )
        def _decorated(event: dict[str, Any], context: Any) -> dict[str, Any]:
            # The request was parsed once by the handler and carried here via
            # the ContextVar (review-code-3) — the event is not re-parsed.
            request = _current_request.get()
            proxy = self._core(request)
            self._apply_guards(proxy)
            return proxy

        decorated: Callable[[dict[str, Any], Any], dict[str, Any]] = _decorated
        self._persistence = persistence
        self._decorated = decorated
        return decorated

    def execute(
        self, event: dict[str, Any], context: Any, request: Any
    ) -> dict[str, Any]:
        """Resolve the key + principal, stamp the event, invoke idempotently.

        Raises ``TmfApiError(VALIDATION)`` when the key is missing and required,
        and ``TmfApiError(DOWNSTREAM_UNAVAILABLE, reason="CommandInProgress")``
        (→ 503) when a concurrent duplicate never completes within the wait
        budget.

        With ``spec.required=False`` and no key, the command runs **without**
        idempotency: the undecorated core is invoked directly, so no record is
        written and no ``IdempotencyKeyError`` is raised (review-code-1).

        Read-only methods (GET/HEAD/OPTIONS) are never idempotency-wrapped
        (ICA-13): even a GET carrying an ``Idempotency-Key`` header runs the
        undecorated core, so a read is never persisted and replayed for 24 h.
        """
        method = str(getattr(request, "method", "")).upper()
        if method in _READ_ONLY_METHODS:
            # ICA-13: a read is executed directly — no key resolution, no
            # stamped-key decorator, no persisted record (stale reads).
            return self._core(request)
        resolved_key = resolve_idempotency_key(request, self.spec)
        if resolved_key is None:
            # required=False and no key: run the core without idempotency —
            # bypass the stamped-key decorator entirely (review-code-1).
            return self._core(request)
        principal = resolve_principal(event)
        effective = build_effective_key(self.handler_name, principal, resolved_key)
        stamped = {**event, GALAXY_IDEMPOTENCY_KEY_FIELD: effective}
        token = _current_request.set(request)
        try:
            return self._invoke(stamped, context)
        except IdempotencyAlreadyInProgressError:
            return self._wait_for_duplicate(stamped, context)
        finally:
            _current_request.reset(token)

    def peek_duplicate(
        self, principal: str, resolved_key: str
    ) -> dict[str, Any] | None:
        """Public duplicate pre-check (RC-4 / m-0946): the stored original
        response when a COMPLETE record exists for this principal-scoped
        effective key, else ``None``.

        Never executes the command and never writes a record —
        :meth:`execute` remains the at-most-once guarantee; this is only the
        fast path so a caller that already resolved the key (e.g. the async
        command entry) can return the original result without re-entering
        the decorated core (R12). The record key is aligned by
        :meth:`_ensure_decorated` (fixed ``key_prefix`` — entry-independent,
        RC-1), so the pre-check reads exactly the record :meth:`execute`
        writes — on every entry.
        """
        self._ensure_decorated()
        persistence = self._persistence
        if persistence is None:  # pragma: no cover - unreachable by construction
            raise RuntimeError("idempotency persistence layer is not initialised")
        effective = build_effective_key(self.handler_name, principal, resolved_key)
        stamped = {GALAXY_IDEMPOTENCY_KEY_FIELD: effective}
        try:
            record = persistence.get_record(stamped)
        except IdempotencyItemNotFoundError:
            return None
        if record is not None and record.status == STATUS_CONSTANTS["COMPLETED"]:
            stored: dict[str, Any] | None = record.response_json_as_dict()
            if stored is not None:
                return stored
        return None

    def _invoke(self, event: dict[str, Any], context: Any) -> dict[str, Any]:
        decorated = self._ensure_decorated()
        # A seam below the handler's parsed-request core may not have the
        # Lambda context (it calls ``execute(event, None, request)``); fall
        # back to the invocation context the handler stamped (test-1). The
        # effective context is what the decorator registers for the
        # in-progress expiry — passing ``None`` there would strand the record.
        effective = context
        if effective is None:
            effective = current_lambda_context()
        self._register_lambda_context(effective)
        # The @idempotent decorator is loosely typed; bridge the return once.
        result: dict[str, Any] = decorated(event, effective)
        return result

    def _register_lambda_context(self, context: Any) -> None:
        """Give the idempotency config the invocation's Lambda context (test-1).

        Powertools stamps ``save_inprogress`` records with an
        ``in_progress_expiry_timestamp`` = *now + the invocation's remaining
        time* only when a context is registered; without it the record carries
        no in-progress expiry, a killed invocation strands the key IN_PROGRESS
        for the full 24 h TTL, and every same-key re-dispatch is blocked
        (test-1 root cause, §10.14). With it, a stranded record self-heals:
        the persistence layer's conditional write treats an IN_PROGRESS record
        whose in-progress expiry has passed as expired, so the next
        re-dispatch re-invokes instead of 503ing.
        """
        config = self._config
        if config is None:
            return
        if callable(getattr(context, "get_remaining_time_in_millis", None)):
            config.register_lambda_context(context)

    def _wait_for_duplicate(
        self, stamped: dict[str, Any], context: Any
    ) -> dict[str, Any]:
        """Bounded wait for a concurrent duplicate to complete (design: idempotency).

        Polls ``get_record`` every ~0.5 s (jittered) until: record COMPLETE →
        return the stored original response; record gone (the first execution
        failed and cleared its lock) → re-invoke once; record IN_PROGRESS but
        **stale** (its ``in_progress_expiry_timestamp`` — the first execution's
        own invocation deadline — has passed, so that invocation is provably
        dead) → re-invoke instead of polling the full budget (test-1: a killed
        invocation used to strand the key until the record TTL); budget
        ``GALAXY_IDEMPOTENCY_WAIT_SECONDS`` (default 30 s) exceeded → 503
        ``CommandInProgress``.

        A record without an in-progress expiry (written before the context
        registration above, or by a caller without a Lambda context) cannot be
        proven dead, so it keeps the conservative behaviour: poll until the
        budget, then 503 — re-invoking could double-execute a live command.
        """
        budget = float(os.environ.get("GALAXY_IDEMPOTENCY_WAIT_SECONDS", "30"))
        # _wait_for_duplicate is only reached after _invoke -> _ensure_decorated,
        # which guarantees the persistence layer; re-assert for the type-checker.
        self._ensure_decorated()
        persistence = self._persistence
        if persistence is None:  # pragma: no cover - unreachable by construction
            raise RuntimeError("idempotency persistence layer is not initialised")
        deadline = time.monotonic() + budget
        while time.monotonic() < deadline:
            self._sleep(random.uniform(0.25, 0.75))
            try:
                record = persistence.get_record(stamped)
            except IdempotencyItemNotFoundError:
                # The first execution failed and cleared its lock: re-invoke once.
                try:
                    return self._invoke(stamped, context)
                except IdempotencyAlreadyInProgressError:
                    continue  # a new execution started; keep waiting
            if record is None:
                return self._invoke(stamped, context)
            if record.status == STATUS_CONSTANTS["COMPLETED"]:
                stored: dict[str, Any] | None = record.response_json_as_dict()
                if stored is not None:
                    return stored
            in_progress_expiry = record.in_progress_expiry_timestamp
            if (
                in_progress_expiry is not None
                and int(time.time() * 1000) > in_progress_expiry
            ):
                # Stale IN_PROGRESS record: the first execution's own deadline
                # has passed, so it is dead — the record is stranded, not in
                # flight. Re-invoke (the conditional write overwrites the
                # expired IN_PROGRESS record) instead of polling the budget.
                try:
                    return self._invoke(stamped, context)
                except IdempotencyAlreadyInProgressError:
                    continue  # another duplicate grabbed it first; keep waiting
            # Still in flight (or no expiry to judge by): keep polling.
        raise TmfApiError(
            TmfErrorKind.DOWNSTREAM_UNAVAILABLE, reason="CommandInProgress"
        )

    def _apply_guards(self, proxy: dict[str, Any]) -> None:
        """Run the secret guard (TM-04 / SEC-02) and the response size guard.

        The secret guard runs **before** Powertools persists the response; a
        ``SecretLeakError`` propagates (the decorator deletes the IN_PROGRESS
        record, so the key is not consumed). It covers the serialized body
        **and** the stored response headers — a handler that set a sensitive
        header (e.g. a cookie/token) must not persist or replay it (SEC-02).
        The size guard logs + records the ``IdempotencyResponseTooLarge`` metric
        and lets Powertools' failure path run (a documented known limit).
        """
        body = proxy.get("body")
        if body is not None:
            parsed: Any = body
            if isinstance(body, str):
                try:
                    parsed = json.loads(body)
                except json.JSONDecodeError:
                    parsed = body
            if isinstance(parsed, dict):
                assert_no_secrets(parsed, context="idempotency response body")
            elif isinstance(parsed, list):
                assert_no_secrets(
                    {"items": parsed}, context="idempotency response body"
                )
            elif isinstance(parsed, str):
                assert_no_secrets(
                    {"value": parsed}, context="idempotency response body"
                )

        headers = proxy.get("headers")
        if isinstance(headers, dict) and headers:
            assert_no_secrets(headers, context="idempotency response headers")

        max_bytes = int(
            os.environ.get("GALAXY_IDEMPOTENCY_MAX_RESPONSE_BYTES", "262144")
        )
        serialized_len = len(json.dumps(proxy).encode("utf-8"))
        if serialized_len > max_bytes:
            self._metrics.add_metric("IdempotencyResponseTooLarge", "Count", 1)
            _logger.error(
                "idempotency response exceeds the size guard; the stored record may fail "
                "to persist and duplicates will re-execute after the in-progress expiry",
                extra={"serialized_bytes": serialized_len, "max_bytes": max_bytes},
            )

"""The mapping engine: JSONata compile validation + guarded evaluation
(design §3.6, D7) and the mapping CRUD/lifecycle (task 4.3).

**Evaluation core (task 3.3).** Every evaluation (request mapping, response
mapping, ``externalRefPath``, status mapping) runs against **data only**
with the configured guardrails — ``timeout=GALAXY_MAPPING_TIMEOUT_MS``
(default 2000), ``stack=500``, ``sequence=100000``. A guardrail trip
(``D1012`` timeout / ``D1011`` stack / ``D2015`` sequence) fails the call as
``mapping-timeout`` (retryable) **before** any transformed payload is sent —
the mapped payload is built in memory and only sent after successful
evaluation. Secrets are injected at the transport layer, never in the
mapping input (data-only by construction; jsonata-python has no network or
file functions).

**Lifecycle (task 4.3).** ``proposed → active → retired``; at most one
active version per mapping id (the §2.4 activation transaction); calls
resolve the active version at call time (no cache). ``proposed`` mappings —
the future onboarding agent's write path — are not used by calls until a
human integration-engineer activates them.
"""

from __future__ import annotations

import re
from typing import Any

from galaxy_common import TmfApiError, TmfErrorKind, db
from jsonata import Jsonata
from jsonata.jexception import JException
from pydantic import BaseModel, ConfigDict, Field

from integration_hub import deps, repository
from integration_hub.config import API_BASE_PATH

__all__ = [
    "InvalidMappingExpressionError",
    "MappingCreate",
    "MappingEvaluationError",
    "MappingNotActiveError",
    "MappingTimeoutError",
    "MappingVersionCreate",
    "activate_mapping",
    "compile_expression",
    "create_mapping",
    "create_mapping_version",
    "evaluate_expression",
    "evaluate_optional",
    "get_mapping",
    "list_mappings",
    "resolve_active_mapping",
    "retire_mapping",
    "to_mapping_resource",
]

#: The guardrail error codes that fail a call as ``mapping-timeout``
#: (design §3.5: D1012 timeout, D1011 stack, D2015 sequence).
GUARDRAIL_ERROR_CODES: frozenset[str] = frozenset({"D1012", "D1011", "D2015"})

#: The evaluation guardrails (design §3.6).
STACK_LIMIT = 500
SEQUENCE_LIMIT = 100000

_MAPPING_ID_RE = re.compile(r"^[a-z][a-z0-9-]{1,62}[a-z0-9]$")


class InvalidMappingExpressionError(Exception):
    """The expression cannot be parsed/compiled (save time → 400
    ``InvalidMappingExpression``; nothing is stored)."""


class MappingTimeoutError(Exception):
    """A guardrail tripped (→ ``mapping-timeout``, retryable)."""


class MappingEvaluationError(Exception):
    """A valid expression failed against the data (→ ``mapping-error``,
    retryable — bounded by the caller's retry policy)."""


class MappingNotActiveError(Exception):
    """The referenced mapping has no active version (→ ``mapping-not-active``,
    non-retryable — design §3.2 step 5)."""

    def __init__(self, ref: str) -> None:
        self.ref = ref
        super().__init__(f"mapping '{ref}' has no active version")


def compile_expression(expression: str) -> Jsonata:
    """Compile-validate an expression at save time (design §3.6).

    Raises :class:`InvalidMappingExpressionError` when the expression cannot
    be parsed/compiled — the caller stores nothing and the previous active
    version stays active (spec scenario).
    """
    try:
        return Jsonata(expression)
    except JException as exc:
        raise InvalidMappingExpressionError(
            f"mapping expression does not compile ({exc.get_error()})"
        ) from exc
    except Exception as exc:  # IH-02: the jsonata parser raises
        # raw non-JException errors for some malformed inputs (e.g. KeyError for
        # ``!`` / ``~~~`` — its symbol-table lookup misses). A user-supplied
        # expression must never produce a 500: every parse-time error at this
        # compile boundary is an InvalidMappingExpression (400).
        raise InvalidMappingExpressionError(
            "mapping expression does not compile"
        ) from exc


def evaluate_expression(expression: str, data: Any, *, timeout_ms: int) -> Any:
    """Evaluate one mapping expression against data with the guardrails.

    The evaluation completes fully or not at all: a guardrail trip raises
    :class:`MappingTimeoutError` and a data failure raises
    :class:`MappingEvaluationError` — the caller never sees a partially
    transformed payload.
    """
    try:
        compiled = Jsonata(
            expression,
            timeout=timeout_ms,
            stack=STACK_LIMIT,
            sequence=SEQUENCE_LIMIT,
        )
    except JException as exc:
        raise InvalidMappingExpressionError(
            f"mapping expression does not compile ({exc.get_error()})"
        ) from exc
    except Exception as exc:  # IH-02: see compile_expression —
        # a raw parser error (e.g. KeyError) on a user-supplied expression is
        # an InvalidMappingExpression (400), never a 500.
        raise InvalidMappingExpressionError(
            "mapping expression does not compile"
        ) from exc
    try:
        return compiled.evaluate(data)
    except JException as exc:
        code = exc.get_error()
        if code in GUARDRAIL_ERROR_CODES:
            raise MappingTimeoutError(
                f"mapping evaluation exceeded the guardrail ({code})"
            ) from exc
        raise MappingEvaluationError(
            f"mapping evaluation failed against the data ({code})"
        ) from exc


def evaluate_optional(expression: str | None, data: Any, *, timeout_ms: int) -> Any:
    """Evaluate when an expression is present; None when it is not.

    Operations may omit ``requestMapping``/``responseMapping`` — the payload
    then passes through unmapped (the transport sends the raw payload; the
    result data is the raw response).
    """
    if expression is None or expression == "":
        return data
    return evaluate_expression(expression, data, timeout_ms=timeout_ms)


# --------------------------------------------------------------------------
# CRUD / lifecycle (task 4.3; design §3.6, §7)
# --------------------------------------------------------------------------


class MappingCreate(BaseModel):
    """Contract › MappingCreate."""

    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    id: str
    systemId: str = Field(min_length=1)
    direction: str
    description: str | None = None
    status: str = "proposed"
    expression: str = Field(min_length=1)


class MappingVersionCreate(BaseModel):
    """Contract › MappingVersionCreate."""

    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    description: str | None = None
    expression: str = Field(min_length=1)


def _mapping_invalid(field: str, message: str) -> TmfApiError:
    return TmfApiError(
        TmfErrorKind.VALIDATION, reason="InvalidInput", message=f"{field}: {message}"
    )


def to_mapping_resource(row: dict[str, Any]) -> dict[str, Any]:
    """The TMF630 resource shape (contract › Mapping)."""
    resource: dict[str, Any] = {
        "id": row["id"],
        "href": f"{API_BASE_PATH}/mapping/{row['id']}",
        "@type": "Mapping",
        "systemId": row["system_id"],
        "direction": row["direction"],
        "version": row["version"],
        "status": row["status"],
        "expression": row["expression"],
        "createdAt": row["created_at"],
        "createdBy": row["created_by"],
    }
    if row.get("description") is not None:
        resource["description"] = row["description"]
    if row.get("activated_at") is not None:
        resource["activatedAt"] = row["activated_at"]
    if row.get("retired_at") is not None:
        resource["retiredAt"] = row["retired_at"]
    return resource


def create_mapping(payload: dict[str, Any], *, actor: str) -> dict[str, Any]:
    """Create a mapping and its version 1 (contract › createMapping).

    ``status`` may be ``proposed`` (default — the future agent's write path;
    not used by calls until activated) or ``active`` (activated immediately,
    same compile validation). An invalid expression is ``400
    InvalidMappingExpression`` and nothing is stored; the previous active
    version stays active.
    """
    try:
        body = MappingCreate.model_validate(payload)
    except Exception as exc:  # pydantic ValidationError
        first: dict[str, Any] = (getattr(exc, "errors", lambda: [{}])() or [{}])[0]
        field = ".".join(str(part) for part in first.get("loc", ())) or "body"
        raise _mapping_invalid(field, first.get("msg", "invalid value")) from exc
    if not _MAPPING_ID_RE.match(body.id):
        raise _mapping_invalid("id", "must be kebab-case")
    if body.direction not in ("request", "response", "notification"):
        raise _mapping_invalid("direction", "must be request, response or notification")
    if body.status not in ("proposed", "active"):
        raise _mapping_invalid("status", "must be proposed or active")
    # Compile validation at save time (D7): invalid → nothing stored.
    try:
        compile_expression(body.expression)
    except InvalidMappingExpressionError as exc:
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidMappingExpression",
            message=str(exc),
        ) from exc

    def work(conn: Any) -> dict[str, Any] | None:
        # The systemId must reference a live registry entry.
        if repository.load_system(conn, body.systemId) is None:
            raise _TmfUnknownReference(body.systemId)
        repository.insert_mapping(
            conn,
            mapping_id=body.id,
            system_id=body.systemId,
            direction=body.direction,
            status=body.status,
            expression=body.expression,
            actor=actor,
            description=body.description,
        )
        return repository.load_mapping(conn, body.id, 1)

    try:
        created = db.transaction(work, provider=deps.get_provider())
    except _TmfUnknownReference as exc:
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="UnknownReference",
            message=f"no live registry entry '{exc.system_id}'",
        ) from exc
    except Exception as exc:
        if getattr(exc, "sqlstate", None) == "23505":
            raise TmfApiError(
                TmfErrorKind.STATE_CONFLICT,
                reason="StateConflict",
                message=f"a mapping with id '{body.id}' already exists",
            ) from exc
        raise
    if created is None:  # pragma: no cover
        raise RuntimeError("mapping vanished after insert")
    return to_mapping_resource(created)


class _TmfUnknownReference(Exception):
    """Internal signal: the referenced registry entry does not exist."""

    def __init__(self, system_id: str) -> None:
        self.system_id = system_id
        super().__init__(f"no live registry entry '{system_id}'")


def create_mapping_version(
    mapping_id: str, payload: dict[str, Any], *, actor: str
) -> dict[str, Any]:
    """Create the next ``proposed`` version; the active version is untouched
    (spec: "a new mapping version does not mutate the old one")."""
    try:
        body = MappingVersionCreate.model_validate(payload)
    except Exception as exc:
        first: dict[str, Any] = (getattr(exc, "errors", lambda: [{}])() or [{}])[0]
        field = ".".join(str(part) for part in first.get("loc", ())) or "body"
        raise _mapping_invalid(field, first.get("msg", "invalid value")) from exc
    try:
        compile_expression(body.expression)
    except InvalidMappingExpressionError as exc:
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidMappingExpression",
            message=str(exc),
        ) from exc

    def work(conn: Any) -> dict[str, Any] | None:
        anchor = repository.load_active_mapping(conn, mapping_id)
        if anchor is None:
            versions = repository.list_mappings(conn, mapping_id=mapping_id, limit=1)
            if not versions:
                return None
            anchor = versions[0]
        version = repository.insert_mapping_version(
            conn,
            mapping_id=mapping_id,
            system_id=anchor["system_id"],
            direction=anchor["direction"],
            expression=body.expression,
            actor=actor,
            description=body.description,
        )
        return repository.load_mapping(conn, mapping_id, version)

    created = db.transaction(work, provider=deps.get_provider())
    if created is None:
        raise TmfApiError(
            TmfErrorKind.NOT_FOUND,
            reason="NotFound",
            message=f"no mapping '{mapping_id}'",
        )
    return to_mapping_resource(created)


def activate_mapping(
    mapping_id: str, *, version: int | None = None, actor: str
) -> dict[str, Any]:
    """Activate a ``proposed`` version (the §2.4 activation transaction).

    Absent ``version``: the latest ``proposed`` version. Activating a version
    that is not ``proposed`` (or missing) is ``409 StateConflict``.
    """

    def work(conn: Any) -> tuple[str, dict[str, Any] | None]:
        target_version = version
        if target_version is None:
            proposed = repository.list_mappings(
                conn, mapping_id=mapping_id, status="proposed"
            )
            if not proposed:
                return "not-found", None
            target_version = max(row["version"] for row in proposed)
        outcome = repository.activate_mapping(
            conn, mapping_id=mapping_id, version=target_version
        )
        if outcome == repository.ActivationOutcome.NOT_FOUND:
            return "not-found", None
        if outcome == repository.ActivationOutcome.NOT_PROPOSED:
            return "not-proposed", None
        return "activated", repository.load_mapping(conn, mapping_id, target_version)

    state, row = db.transaction(work, provider=deps.get_provider())
    if state == "not-found":
        raise TmfApiError(
            TmfErrorKind.STATE_CONFLICT,
            reason="StateConflict",
            message=f"no proposed version to activate for '{mapping_id}'",
        )
    if state == "not-proposed" or row is None:
        raise TmfApiError(
            TmfErrorKind.STATE_CONFLICT,
            reason="StateConflict",
            message=f"version of '{mapping_id}' is not proposed",
        )
    return to_mapping_resource(row)


def retire_mapping(mapping_id: str, *, actor: str) -> dict[str, Any]:
    """Retire the active version (operations referencing it then fail at call
    time with ``mapping-not-active``). No active version → ``409``."""

    def work(conn: Any) -> dict[str, Any] | None:
        active = repository.load_active_mapping(conn, mapping_id)
        if active is None:
            return None
        if not repository.retire_mapping(
            conn, mapping_id=mapping_id, version=active["version"]
        ):
            return None
        return repository.load_mapping(conn, mapping_id, active["version"])

    retired = db.transaction(work, provider=deps.get_provider())
    if retired is None:
        raise TmfApiError(
            TmfErrorKind.STATE_CONFLICT,
            reason="StateConflict",
            message=f"no active version to retire for '{mapping_id}'",
        )
    return to_mapping_resource(retired)


def get_mapping(mapping_id: str, *, version: int | None = None) -> dict[str, Any]:
    """Read the active version, or the specific version (prior versions
    remain readable with their own content)."""

    def work(conn: Any) -> dict[str, Any] | None:
        if version is not None:
            return repository.load_mapping(conn, mapping_id, version)
        return repository.load_active_mapping(conn, mapping_id)

    row = db.transaction(work, provider=deps.get_provider())
    if row is None:
        suffix = (
            f" version {version}" if version is not None else " with an active version"
        )
        raise TmfApiError(
            TmfErrorKind.NOT_FOUND,
            reason="NotFound",
            message=f"no mapping '{mapping_id}'{suffix}",
        )
    return to_mapping_resource(row)


def list_mappings(
    *,
    system_id: str | None = None,
    mapping_id: str | None = None,
    status: str | None = None,
    direction: str | None = None,
    offset: int = 0,
    limit: int = 50,
) -> tuple[list[dict[str, Any]], int]:
    """List mapping versions (contract › listMapping filters)."""

    def work(conn: Any) -> tuple[list[dict[str, Any]], int]:
        rows = repository.list_mappings(
            conn,
            system_id=system_id,
            status=status,
            mapping_id=mapping_id,
            direction=direction,
            offset=offset,
            limit=limit,
        )
        total = repository.count_mappings(
            conn,
            system_id=system_id,
            status=status,
            mapping_id=mapping_id,
            direction=direction,
        )
        return rows, total

    rows, total = db.transaction(work, provider=deps.get_provider())
    return [to_mapping_resource(row) for row in rows], total


def resolve_active_mapping(ref: str) -> dict[str, Any]:
    """Resolve a mapping ref (bare id or ``<systemId>/<mappingId>``) to its
    **active** version at call time (no cache — D6). Raises
    :class:`MappingNotActiveError` when there is no active version (the
    invoke path classifies that ``mapping-not-active``, non-retryable)."""
    mapping_id = ref.split("/", 1)[1] if "/" in ref else ref

    def work(conn: Any) -> dict[str, Any] | None:
        return repository.load_active_mapping(conn, mapping_id)

    row = db.transaction(work, provider=deps.get_provider())
    if row is None:
        raise MappingNotActiveError(ref)
    return row

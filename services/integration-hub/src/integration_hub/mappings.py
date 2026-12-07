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

from typing import Any

from jsonata import Jsonata
from jsonata.jexception import JException

__all__ = [
    "InvalidMappingExpressionError",
    "MappingEvaluationError",
    "MappingTimeoutError",
    "compile_expression",
    "evaluate_expression",
    "evaluate_optional",
]

#: The guardrail error codes that fail a call as ``mapping-timeout``
#: (design §3.5: D1012 timeout, D1011 stack, D2015 sequence).
GUARDRAIL_ERROR_CODES: frozenset[str] = frozenset({"D1012", "D1011", "D2015"})

#: The evaluation guardrails (design §3.6).
STACK_LIMIT = 500
SEQUENCE_LIMIT = 100000


class InvalidMappingExpressionError(Exception):
    """The expression cannot be parsed/compiled (save time → 400
    ``InvalidMappingExpression``; nothing is stored)."""


class MappingTimeoutError(Exception):
    """A guardrail tripped (→ ``mapping-timeout``, retryable)."""


class MappingEvaluationError(Exception):
    """A valid expression failed against the data (→ ``mapping-error``,
    retryable — bounded by the caller's retry policy)."""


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

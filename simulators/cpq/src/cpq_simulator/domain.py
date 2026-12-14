"""Pure domain logic for the CPQ simulator (design §3) — no I/O.

Scenario scripts, the seeded-RNG derivation, identity resolution, the retry
policy and the bounded-injection budget guard, and the order builders with
**structural** placeholder substitution (TM-CPQ-03 / board m-0174: substitution
operates on the parsed object tree — field values — never on serialized JSON
text, and the substituted values are boundary-bound to
``^[A-Za-z0-9._-]{1,64}$``).

Everything here is deterministic and unit-testable without AWS.
"""

from __future__ import annotations

import copy
import random
import re
from dataclasses import dataclass
from typing import Any, cast

from galaxy_common.tmf import TmfApiError, TmfErrorKind

__all__ = [
    "BUDGET_MS",
    "EVENTBRIDGE_TARGET_RE",
    "EXTERNAL_ID_PLACEHOLDER",
    "IDENTITY_RE",
    "RELATED_ORDER_PLACEHOLDER",
    "SCENARIO_NAMES",
    "SCENARIO_SCRIPTS",
    "SQS_TARGET_RE",
    "AttemptOutcome",
    "Identity",
    "RetryPolicy",
    "ScenarioScript",
    "backoff_before_ms",
    "build_cancel_product_order",
    "build_product_order",
    "check_injection_budget",
    "is_retryable_status",
    "resolve_identity",
    "resolve_injection",
    "total_backoff_ms",
    "validate_channel",
    "validate_identity_value",
    "validate_scenario_name",
    "worst_case_total_ms",
]

# ---------------------------------------------------------------------------
# Boundary patterns (TM-CPQ-03 / board m-0174; the X-Correlation-Id convention)
# ---------------------------------------------------------------------------

#: The only shapes a target-facing identity value may have (TM-CPQ-03): bounded
#: length, restricted charset. Anything else — including quotes or braces that
#: could alter a serialized document — is rejected with a TMF 400 at the
#: boundary, before it ever reaches the order builder.
IDENTITY_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")

#: TM-CPQ-02 / board m-0173: the async channel target patterns (fail-fast
#: hygiene; the IAM queue-scoped grant is the real backstop).
SQS_TARGET_RE = re.compile(
    r"^https://sqs\.[a-z0-9-]+\.amazonaws\.com/\d{12}/[A-Za-z0-9._-]+$"
)
EVENTBRIDGE_TARGET_RE = re.compile(
    r"^arn:aws:events:[a-z0-9-]+:\d{12}:event-bus/[A-Za-z0-9._-]+$"
)

#: The template placeholders the builder substitutes (design §3.4).
EXTERNAL_ID_PLACEHOLDER = "{{externalId}}"
RELATED_ORDER_PLACEHOLDER = "{{relatedOrderId}}"


def validate_identity_value(value: Any, field: str) -> str:
    """Boundary-bound a target-facing identity value (TM-CPQ-03).

    ``externalId``, ``idempotencyKey`` and ``relatedOrderId`` must be strings
    matching :data:`IDENTITY_RE`; anything else raises a TMF 400 naming the
    field. The rejected value is never echoed (it is untrusted input).
    """
    if not isinstance(value, str) or not IDENTITY_RE.match(value):
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message=f"{field} must match ^[A-Za-z0-9._-]{{1,64}}$",
        )
    return value


# ---------------------------------------------------------------------------
# Scenario scripts (design §3.1)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ScenarioScript:
    """One seeded, data-defined scenario script (a ``SCENARIO#<name>`` item).

    The script describes **one submission's** behaviour: the template, the
    submission kind, the identity policy, the related-order requirement and the
    default injection. A "run" of a scenario is the operator triggering
    submissions under it.
    """

    name: str
    description: str
    template_id: str
    kind: str  # "order" | "cancellation"
    identity: str  # "new" | "repeat-last"
    requires_related_order_id: bool
    injection_latency_ms: int
    injection_failure_rate: float

    def to_item(self) -> dict[str, Any]:
        """The ``SCENARIO#<name>`` DynamoDB item shape (contract fields)."""
        return {
            "entity": "SCENARIO",
            "name": self.name,
            "description": self.description,
            "templateId": self.template_id,
            "kind": self.kind,
            "identity": self.identity,
            "requiresRelatedOrderId": self.requires_related_order_id,
            "injection": {
                "latencyMs": self.injection_latency_ms,
                "failureRate": self.injection_failure_rate,
            },
        }

    @classmethod
    def from_item(cls, item: dict[str, Any]) -> ScenarioScript:
        """Build from a stored item (seeded scripts or ``GET /scenarios``)."""
        injection = item.get("injection") or {}
        return cls(
            name=str(item["name"]),
            description=str(item.get("description", "")),
            template_id=str(item.get("templateId", "")),
            kind=str(item.get("kind", "order")),
            identity=str(item.get("identity", "new")),
            requires_related_order_id=bool(item.get("requiresRelatedOrderId", False)),
            injection_latency_ms=int(injection.get("latencyMs", 0)),
            injection_failure_rate=float(injection.get("failureRate", 0)),
        )


#: The seeded scenario scripts (design §3.1 table; the set grows to twelve
#: with the lifecycle-demo legs of allow-retired-versions-for-lifecycle-orders
#: — the constant was ``SEVEN_SCENARIOS`` while seven was true).
#: Cancellation has no template (built from ``relatedOrderId`` in code, §3.4).
SCENARIO_SCRIPTS: dict[str, ScenarioScript] = {
    script.name: script
    for script in (
        ScenarioScript(
            name="happy",
            description="One clean submission of the three-site bundle.",
            template_id="tpl-ott-dia-3site",
            kind="order",
            identity="new",
            requires_related_order_id=False,
            injection_latency_ms=0,
            injection_failure_rate=0,
        ),
        ScenarioScript(
            name="invalid-payload",
            description="Submits the invalid variant; the target rejects it with a TMF 400 naming the item (no retry).",
            template_id="tpl-ott-dia-3site-invalid",
            kind="order",
            identity="new",
            requires_related_order_id=False,
            injection_latency_ms=0,
            injection_failure_rate=0,
        ),
        ScenarioScript(
            name="duplicate-submission",
            description="Re-submits the most recent order with the same identity, exercising target deduplication.",
            template_id="tpl-ott-dia-3site",
            kind="order",
            identity="repeat-last",
            requires_related_order_id=False,
            injection_latency_ms=0,
            injection_failure_rate=0,
        ),
        ScenarioScript(
            name="revision",
            description="Amends an in-flight order (action modify, orderRelationship to the related order).",
            template_id="tpl-ott-dia-revision",
            kind="order",
            identity="new",
            requires_related_order_id=True,
            injection_latency_ms=0,
            injection_failure_rate=0,
        ),
        ScenarioScript(
            name="cancellation",
            description="Sends the TMF622 CancelProductOrder for the related order.",
            template_id="",
            kind="cancellation",
            identity="new",
            requires_related_order_id=True,
            injection_latency_ms=0,
            injection_failure_rate=0,
        ),
        ScenarioScript(
            name="slow",
            description="Submissions carry an injected latency (scenario default 2000 ms per attempt).",
            template_id="tpl-ott-dia-3site",
            kind="order",
            identity="new",
            requires_related_order_id=False,
            injection_latency_ms=2000,
            injection_failure_rate=0,
        ),
        ScenarioScript(
            name="downstream-error",
            description="Submissions fail downstream per the seeded RNG, retried per policy with the same key.",
            template_id="tpl-ott-dia-3site",
            kind="order",
            identity="new",
            requires_related_order_id=False,
            injection_latency_ms=0,
            injection_failure_rate=100,
        ),
        # -- lifecycle-demo legs (allow-retired-versions-for-lifecycle-orders
        # §6.3): lifecycle actions against the installed base citing the
        # lifecycle-demo spec (retired by the demo runbook first). All five
        # are deterministic (no injection) — the ``invalid-payload`` precedent
        # for the rejected legs (rejection recorded, never retried).
        ScenarioScript(
            name="retired-disconnect",
            description="Disconnect (action delete) citing the retired lifecycle-demo version; accepted as a lifecycle order (201 acknowledged).",
            template_id="tpl-retired-disconnect",
            kind="order",
            identity="new",
            requires_related_order_id=False,
            injection_latency_ms=0,
            injection_failure_rate=0,
        ),
        ScenarioScript(
            name="retired-change",
            description="Change (action modify) citing the retired lifecycle-demo version; accepted as a lifecycle order.",
            template_id="tpl-retired-change",
            kind="order",
            identity="new",
            requires_related_order_id=False,
            injection_latency_ms=0,
            injection_failure_rate=0,
        ),
        ScenarioScript(
            name="retired-new-sales",
            description="New-sale (action add) citing the retired lifecycle-demo version; the target rejects it with the TMF 400 naming item/version/state/reason (recorded, no retry — the invalid-payload precedent).",
            template_id="tpl-retired-new-sales",
            kind="order",
            identity="new",
            requires_related_order_id=False,
            injection_latency_ms=0,
            injection_failure_rate=0,
        ),
        ScenarioScript(
            name="retired-revision",
            description="Revision (action modify) amending the lifecycle order onto the retired version; accepted, the original unchanged apart from the revision relationship. Run with relatedOrderId = the lifecycle order's id.",
            template_id="tpl-retired-revision-modify",
            kind="order",
            identity="new",
            requires_related_order_id=True,
            injection_latency_ms=0,
            injection_failure_rate=0,
        ),
        ScenarioScript(
            name="retired-revision-rejected",
            description="Revision whose new item (action add) cites the retired version; rejected 400, the original order untouched. Run with relatedOrderId = the lifecycle order's id.",
            template_id="tpl-retired-revision-add",
            kind="order",
            identity="new",
            requires_related_order_id=True,
            injection_latency_ms=0,
            injection_failure_rate=0,
        ),
    )
}

#: The closed set of scenario names (contract enums).
SCENARIO_NAMES: tuple[str, ...] = tuple(SCENARIO_SCRIPTS)


def validate_scenario_name(name: Any) -> str:
    """A scenario name must be one of the seeded scripts (else 400)."""
    if not isinstance(name, str) or name not in SCENARIO_SCRIPTS:
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message=f"scenario must be one of: {', '.join(SCENARIO_NAMES)}",
        )
    return name


def resolve_injection(
    latency_override: int | None,
    failure_override: float | None,
    scenario: ScenarioScript,
) -> tuple[int, float]:
    """The effective per-attempt latency / failure rate (design §3.1).

    The configuration override when set (non-null), else the scenario default.
    This is what makes "switch to ``slow``" carry the scenario's latency while
    "set failure rate to 100%" applies over any scenario.
    """
    latency = (
        latency_override
        if latency_override is not None
        else scenario.injection_latency_ms
    )
    failure = (
        failure_override
        if failure_override is not None
        else scenario.injection_failure_rate
    )
    return latency, failure


# ---------------------------------------------------------------------------
# Seeded-RNG derivation (design §3.2)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class AttemptOutcome:
    """One attempt's deterministic outcome under the seeded RNG."""

    fails: bool
    planned_latency_ms: int


def attempt_outcome(
    seed: str,
    scenario: str,
    counter: int,
    attempt: int,
    failure_rate_pct: float,
    latency_ms: int,
) -> AttemptOutcome:
    """The exact derivation (design §3.2) — "same seed replays identically".

    The key is ``f"{seed}|{scenario}|{counter}|{attempt}"``: the HLD's
    ``(seed, scenario, counter)`` refined with the attempt index so retries of
    one submission get **independent** draws. No wall-clock or unseeded
    randomness lives outside this path.
    """
    rng = random.Random(f"{seed}|{scenario}|{counter}|{attempt}")
    u = rng.random()  # uniform [0, 1)
    fails = (u * 100.0) < failure_rate_pct
    planned_latency_ms = rng.randint(0, latency_ms) if latency_ms > 0 else 0
    return AttemptOutcome(fails=fails, planned_latency_ms=planned_latency_ms)


# ---------------------------------------------------------------------------
# Identity resolution (design §3.1)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Identity:
    """The target-facing ``externalId`` + ``Idempotency-Key`` pair."""

    external_id: str
    idempotency_key: str


def resolve_identity(
    *,
    scenario: ScenarioScript,
    counter: int,
    template_id: str,
    external_id: str | None = None,
    idempotency_key: str | None = None,
    prior: Identity | None = None,
) -> Identity:
    """Resolve the target-facing identity (design §3.1, in order).

    1. ``repeat-last`` → the most recent prior submission's identity (no prior
       → 400 "nothing to duplicate");
    2. the trigger's explicit values when supplied;
    3. else deterministic: ``cpq-<templateId>-<counter>`` /
       ``cpq-key-<templateId>-<counter>``.

    Explicit and derived values are boundary-bound (TM-CPQ-03).
    """
    if scenario.identity == "repeat-last":
        if prior is None:
            raise TmfApiError(
                TmfErrorKind.VALIDATION,
                reason="InvalidInput",
                message="duplicate-submission scenario requires a prior submission to repeat; none exists",
            )
        return Identity(
            external_id=validate_identity_value(prior.external_id, "externalId"),
            idempotency_key=validate_identity_value(
                prior.idempotency_key, "idempotencyKey"
            ),
        )
    resolved_external = (
        external_id if external_id is not None else f"cpq-{template_id}-{counter}"
    )
    resolved_key = (
        idempotency_key
        if idempotency_key is not None
        else f"cpq-key-{template_id}-{counter}"
    )
    return Identity(
        external_id=validate_identity_value(resolved_external, "externalId"),
        idempotency_key=validate_identity_value(resolved_key, "idempotencyKey"),
    )


# ---------------------------------------------------------------------------
# Retry policy and the bounded-injection budget (design §3.3, §5)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RetryPolicy:
    """The retry policy for retryable target failures (design §3.3).

    Bounds are the contract's (T-9): ``max_attempts`` 1–5, ``initial_interval_ms``
    100–10000, ``backoff_coefficient`` 1.0–3.0, ``max_interval_ms`` 1000–30000.
    Out-of-bounds values raise a TMF 400 (the config write is rejected and the
    previous policy stays in effect).
    """

    max_attempts: int = 3
    initial_interval_ms: int = 500
    backoff_coefficient: float = 2.0
    max_interval_ms: int = 5000

    def __post_init__(self) -> None:
        _check_bounds("maxAttempts", self.max_attempts, 1, 5, (int,))
        _check_bounds("initialIntervalMs", self.initial_interval_ms, 100, 10000, (int,))
        _check_bounds(
            "backoffCoefficient", self.backoff_coefficient, 1.0, 3.0, (int, float)
        )
        _check_bounds("maxIntervalMs", self.max_interval_ms, 1000, 30000, (int,))

    def to_dict(self) -> dict[str, Any]:
        return {
            "maxAttempts": self.max_attempts,
            "initialIntervalMs": self.initial_interval_ms,
            "backoffCoefficient": self.backoff_coefficient,
            "maxIntervalMs": self.max_interval_ms,
        }

    @classmethod
    def from_dict(cls, value: dict[str, Any]) -> RetryPolicy:
        return cls(
            max_attempts=_as_int(value.get("maxAttempts", 3), "maxAttempts"),
            initial_interval_ms=_as_int(
                value.get("initialIntervalMs", 500), "initialIntervalMs"
            ),
            backoff_coefficient=_as_number(
                value.get("backoffCoefficient", 2.0), "backoffCoefficient"
            ),
            max_interval_ms=_as_int(value.get("maxIntervalMs", 5000), "maxIntervalMs"),
        )


def _as_int(value: Any, field: str) -> int:
    """A contract integer field as an int — anything else is a TMF 400.

    ``from_dict`` must never leak ``TypeError``/``ValueError`` (a 500 on
    invalid input — the TEST-CPQ-2 defect class); the range check in
    ``__post_init__`` then enforces the contract's bounds.
    """
    if isinstance(value, bool) or not isinstance(value, int):
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message=f"{field} must be an integer",
        )
    return value


def _as_number(value: Any, field: str) -> float:
    """A contract number field as a float — anything else is a TMF 400."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message=f"{field} must be a number",
        )
    return float(value)


def _check_bounds(
    field: str, value: Any, low: float, high: float, types: tuple[type, ...]
) -> None:
    if not isinstance(value, types) or isinstance(value, bool):
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message=f"{field} must be a number",
        )
    numeric = cast(float, value)
    if not (low <= numeric <= high):
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message=f"{field} must be between {low} and {high}",
        )


def backoff_before_ms(policy: RetryPolicy, attempt: int) -> int:
    """The backoff before attempt *n* (1-based): ``min(initial × coeff^(n-1), max)``."""
    raw = policy.initial_interval_ms * (policy.backoff_coefficient ** (attempt - 1))
    return int(min(raw, policy.max_interval_ms))


def total_backoff_ms(policy: RetryPolicy) -> int:
    """Σ backoff over the retries (attempts 2..max_attempts; attempt 1 has none)."""
    return sum(backoff_before_ms(policy, n) for n in range(2, policy.max_attempts + 1))


#: The bounded-injection budget (design › Bounded-injection budget): the Lambda
#: timeout is 300 s; a config whose worst-case total exceeds 270 s (300 − 30 s
#: margin) is rejected.
BUDGET_MS = 270_000


def worst_case_total_ms(
    policy: RetryPolicy, latency_ms: int, read_timeout_ms: int
) -> int:
    """``maxAttempts × (latencyMs + readTimeoutMs) + Σ backoff`` (design §5)."""
    return policy.max_attempts * (latency_ms + read_timeout_ms) + total_backoff_ms(
        policy
    )


def check_injection_budget(
    policy: RetryPolicy, latency_ms: int, read_timeout_ms: int
) -> None:
    """Reject a config whose worst-case total exceeds :data:`BUDGET_MS` (400)."""
    total = worst_case_total_ms(policy, latency_ms, read_timeout_ms)
    if total > BUDGET_MS:
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message=(
                "retry/latency/read-timeout combination exceeds the bounded "
                f"injection budget ({total} ms > {BUDGET_MS} ms)"
            ),
        )


def is_retryable_status(status: int | None) -> bool:
    """Retryable classes (design §3.3): 5xx and 429. 4xx is never retried.

    Timeouts and connection errors carry no status and are retryable — the
    submission loop classifies those exceptions directly.
    """
    return status is not None and (status >= 500 or status == 429)


# ---------------------------------------------------------------------------
# Order builders (design §3.4) — structural substitution (TM-CPQ-03)
# ---------------------------------------------------------------------------


def _substitute(node: Any, placeholder: str, value: str) -> None:
    """Substitute a placeholder **inside the parsed object tree** (TM-CPQ-03).

    Walks dicts and lists and replaces the placeholder within string scalar
    values — never on serialized JSON text, so a value can never alter the
    document structure. The values are boundary-bound to
    :data:`IDENTITY_RE` by the callers, so they carry no quotes or braces.
    """
    if isinstance(node, dict):
        for key, child in node.items():
            if isinstance(child, str):
                if placeholder in child:
                    node[key] = child.replace(placeholder, value)
            else:
                _substitute(child, placeholder, value)
    elif isinstance(node, list):
        for index, child in enumerate(node):
            if isinstance(child, str):
                if placeholder in child:
                    node[index] = child.replace(placeholder, value)
            else:
                _substitute(child, placeholder, value)


def build_product_order(
    template_product_order: dict[str, Any],
    *,
    external_id: str,
    related_order_id: str | None,
) -> dict[str, Any]:
    """Build the ``ProductOrder`` for one submission (design §3.4).

    Deep-copies the template's parsed ``productOrder`` object tree, substitutes
    ``{{externalId}}`` (the resolved identity) and ``{{relatedOrderId}}`` (the
    trigger's, for the revision shape) **structurally** and returns. The input
    template is never mutated.

    **Server-assigned fields are never stamped** (board m-0280 / m-0283,
    Option A): TMF622 ``creationDate`` and ``state`` are assigned by the
    server, and product-ordering's ``ProductOrderCreate`` payload is closed
    (``additionalProperties: false``) — a client-submitted body carrying them
    is rejected with a TMF 400 naming the key.
    """
    validate_identity_value(external_id, "externalId")
    if related_order_id is not None:
        validate_identity_value(related_order_id, "relatedOrderId")
    order = copy.deepcopy(template_product_order)
    _substitute(order, EXTERNAL_ID_PLACEHOLDER, external_id)
    if related_order_id is not None:
        _substitute(order, RELATED_ORDER_PLACEHOLDER, related_order_id)
    return order


def build_cancel_product_order(related_order_id: str) -> dict[str, Any]:
    """Build the fixed ``CancelProductOrder`` shape in code (design §3.4).

    The cancellation shape is fixed and small — not a template. As for orders,
    the server-assigned ``state``/``creationDate`` are **not** included
    (board m-0280 / m-0283): ``CancelProductOrderCreate`` is closed against
    ``{productOrder, cancellationReason, requestedCancellationDate}``.
    """
    validate_identity_value(related_order_id, "relatedOrderId")
    return {
        "@type": "CancelProductOrder",
        "productOrder": {"id": related_order_id, "@type": "ProductOrderRef"},
        "cancellationReason": "customer-requested",
    }


# ---------------------------------------------------------------------------
# Channel configuration validation (design §5.3; TM-CPQ-02 / board m-0173)
# ---------------------------------------------------------------------------

_CHANNEL_KEYS = frozenset({"mode", "kind", "target"})


def validate_channel(channel: Any) -> dict[str, Any]:
    """Validate a ``ChannelConfig`` payload (closed, design §5.3).

    ``sync`` forbids ``kind``/``target``; ``async`` requires them; ``sqs``
    targets must match :data:`SQS_TARGET_RE` and ``eventbridge`` targets
    :data:`EVENTBRIDGE_TARGET_RE` (TM-CPQ-02). Unknown keys are rejected
    naming the key (T-7).
    """
    if not isinstance(channel, dict):
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message="channel must be an object",
        )
    for key in channel:
        if key not in _CHANNEL_KEYS:
            raise TmfApiError(
                TmfErrorKind.VALIDATION,
                reason="InvalidInput",
                message=f"channel.{key} is not a configurable field",
            )
    mode = channel.get("mode")
    if mode not in ("sync", "async"):
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message="channel.mode must be sync or async",
        )
    kind = channel.get("kind")
    target = channel.get("target")
    if mode == "sync":
        if kind is not None or target is not None:
            raise TmfApiError(
                TmfErrorKind.VALIDATION,
                reason="InvalidInput",
                message="channel.kind and channel.target are forbidden when mode is sync",
            )
        return {"mode": "sync"}
    if kind not in ("sqs", "eventbridge"):
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message="channel.kind is required for async mode and must be sqs or eventbridge",
        )
    if not isinstance(target, str) or not target:
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message="channel.target is required for async mode",
        )
    pattern = SQS_TARGET_RE if kind == "sqs" else EVENTBRIDGE_TARGET_RE
    if pattern.match(target) is None:
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message=f"channel.target is not a valid {kind} target",
        )
    return {"mode": "async", "kind": kind, "target": target}

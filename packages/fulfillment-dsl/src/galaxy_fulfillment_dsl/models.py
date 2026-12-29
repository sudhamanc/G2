"""Pydantic v2 models of the fulfillment-pattern DSL 1.0 (design › DSL, ADR-0006).

All models are ``extra="forbid"`` and strict (no ``"true"`` → ``True`` coercion):
the OpenAPI step variants are ``allOf`` compositions and so cannot express closed
objects; the closure is enforced here. Durations are carried as text and validated
by :mod:`galaxy_fulfillment_dsl.validate` (named ``InvalidDuration`` errors), then
normalized by :mod:`galaxy_fulfillment_dsl.canonical`. Numeric bounds of the retry
policy are likewise checked by the validator (``InvalidRetryPolicy``) so a bad
value is reported in the right phase.
"""

from __future__ import annotations

from typing import Annotated, Any, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StrictFloat,
    StrictInt,
    StrictStr,
    field_validator,
)

__all__ = [
    "DSL_VERSION",
    "STEP_KINDS",
    "ApprovalStep",
    "CallSystemStep",
    "CompensationStep",
    "FanOutStep",
    "FulfillmentPattern",
    "ManualTaskStep",
    "RetryPolicy",
    "Step",
    "TimerStep",
    "WaitForEventStep",
]

DSL_VERSION = "1.0"
STEP_KINDS = (
    "callSystem",
    "waitForEvent",
    "fanOut",
    "manualTask",
    "approval",
    "timer",
    "compensation",
)

_ID = r"^[a-z][a-z0-9_-]{0,63}$"
_SYSTEM = r"^[a-z][a-z0-9-]{0,31}$"
_OPERATION = r"^[A-Za-z][A-Za-z0-9_.-]{0,63}$"
_ROLE = r"^[A-Za-z][A-Za-z0-9_-]{0,63}$"
_EVENT = r"^[A-Za-z][A-Za-z0-9_.-]{0,127}$"
_CAPABILITY = r"^[a-z][A-Za-z0-9]{0,63}$"

type Number = StrictInt | StrictFloat
type Literal_ = StrictStr | StrictBool | StrictInt | StrictFloat

_CLOSED = ConfigDict(extra="forbid", strict=True)


class RetryPolicy(BaseModel):
    model_config = _CLOSED

    maxAttempts: StrictInt
    initialInterval: StrictStr
    backoffCoefficient: Number
    maxInterval: StrictStr
    nonRetryableErrors: list[StrictStr] | None = Field(default=None, max_length=20)


class _StepBase(BaseModel):
    model_config = _CLOSED

    id: StrictStr = Field(pattern=_ID)
    name: StrictStr | None = Field(default=None, max_length=200)
    dependsOn: list[StrictStr] = Field(default_factory=list, max_length=50)
    retryPolicy: RetryPolicy
    timeout: StrictStr
    jeopardyAfter: StrictStr | None = None
    ponr: StrictBool = False
    # Read-only on the API (derived); accepted so a GET body can be re-submitted,
    # never stored or hashed.
    compensatedBy: StrictStr | None = None


class CallSystemStep(_StepBase):
    """A call step declares exactly one target form (ADR-0036).

    The model keeps both forms parseable: exclusivity and per-form completeness
    are reported by validation phase 3 (``ConflictingTarget``/``MissingField``),
    not by Pydantic, so the 400 carries the DSL issue shape in delivered phase
    order. Invalid ``capability`` syntax fails the field pattern in phase 1.
    """

    kind: Literal["callSystem"]
    system: StrictStr | None = Field(default=None, pattern=_SYSTEM)
    operation: StrictStr | None = Field(default=None, pattern=_OPERATION)
    completionMode: Literal["sync", "callback", "poll"] | None = None
    pollInterval: StrictStr | None = None
    capability: StrictStr | None = Field(default=None, pattern=_CAPABILITY)
    mappingId: StrictStr | None = Field(default=None, max_length=128)
    parameters: (
        dict[StrictStr, Annotated[Literal_, Field(union_mode="left_to_right")]] | None
    ) = Field(default=None, max_length=20)

    @field_validator(
        "system", "operation", "completionMode", "pollInterval", "capability"
    )
    @classmethod
    def _reject_explicit_null(cls, value: Any) -> Any:
        if value is None:
            raise ValueError("must not be null; omit the field when not used")
        return value


class WaitForEventStep(_StepBase):
    kind: Literal["waitForEvent"]
    eventType: StrictStr = Field(pattern=_EVENT)


class FanOutStep(_StepBase):
    kind: Literal["fanOut"]
    repeats: list[StrictStr] = Field(min_length=1, max_length=50)


class ManualTaskStep(_StepBase):
    kind: Literal["manualTask"]
    assigneeRole: StrictStr = Field(pattern=_ROLE)
    taskType: StrictStr = Field(pattern=_OPERATION)


class ApprovalStep(_StepBase):
    kind: Literal["approval"]
    approverRole: StrictStr = Field(pattern=_ROLE)


class TimerStep(_StepBase):
    kind: Literal["timer"]
    duration: StrictStr


class CompensationStep(_StepBase):
    kind: Literal["compensation"]
    compensates: StrictStr
    system: StrictStr | None = Field(default=None, pattern=_SYSTEM)
    operation: StrictStr | None = Field(default=None, pattern=_OPERATION)
    mappingId: StrictStr | None = Field(default=None, max_length=128)


type Step = Annotated[
    CallSystemStep
    | WaitForEventStep
    | FanOutStep
    | ManualTaskStep
    | ApprovalStep
    | TimerStep
    | CompensationStep,
    Field(discriminator="kind"),
]


class FulfillmentPattern(BaseModel):
    """``{dslVersion, steps}`` — the hashed, stored document."""

    model_config = _CLOSED

    dslVersion: Literal["1.0"]
    steps: list[Step] = Field(min_length=1, max_length=200)

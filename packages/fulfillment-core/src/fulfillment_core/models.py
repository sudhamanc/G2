"""Closed Pydantic v2 boundary models pinned to the two contracts
(design §1, §17 — task 4.2).

Every request/response body of the vendor data API and the config body of
the control API is a **closed** model (``extra="forbid"`` — the contracts'
``additionalProperties: false``): an unknown key is a rejection, never a
silent drop. The models mirror
``contracts/openapi/simulators/cosmos.yaml`` / ``.../oso.yaml`` exactly —
the two contracts differ only in the resource voice (names/paths), which
the ``VendorProfile`` parameterizes; the shapes are identical.

The vendor error shape (``{error: {code, reason}}``) and the TMF ``Error``
shape live in :mod:`fulfillment_core.errors` and
:mod:`galaxy_common.tmf` respectively.
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

__all__ = [
    "CallbackDeliveryModel",
    "SimulatorConfigModel",
    "SimulatorConfigUpdateModel",
    "VendorErrorModel",
    "VendorErrorPayload",
    "WorkCancellationRequest",
    "WorkErrorModel",
    "WorkRecordModel",
    "WorkRequest",
    "WorkResource",
]

_WorkStatus = Literal[
    "pending",
    "received",
    "scheduled",
    "in-progress",
    "completed",
    "failed",
    "cancelled",
]
_RecordStatus = Literal[
    "pending",
    "received",
    "scheduled",
    "in-progress",
    "completed",
    "failed",
    "cancelled",
    "rejected",
]
_WorkKind = Literal["activate", "terminate", "amend"]
_RecordKind = Literal["activate", "terminate", "amend", "cancel"]
_ScenarioName = Literal[
    "happy-path",
    "partial-failure",
    "timeout",
    "late-callback",
    "rejection-after-accept",
    "fail-first-succeeds-on-retry",
]


class _Closed(BaseModel):
    """Shared closed-model behaviour (additionalProperties: false)."""

    model_config = ConfigDict(extra="forbid")


class WorkRequest(_Closed):
    """The accept body (contract › WorkOrderRequest / ProvisioningJobRequest).

    ``workType``, ``orderItemRef`` and ``siteRef`` are required; a missing
    one is a vendor 400 naming the field and creates **no work item**.
    """

    workType: str = Field(min_length=1)
    orderItemRef: str = Field(min_length=1)
    siteRef: str = Field(min_length=1)
    relatedWorkRef: str | None = None
    parameters: dict[str, Any] | None = None


class WorkCancellationRequest(_Closed):
    """The cancellation body (contract › WorkOrderCancellationRequest — the
    work ref in the body on a fixed path, NRM D5 rule)."""

    workOrderId: str = Field(min_length=1)
    reason: str | None = None


class WorkErrorModel(_Closed):
    """The vendor failure carried on the work resource (never an API
    rejection — design §17)."""

    code: str = Field(min_length=1)
    reason: str = Field(min_length=1)


class WorkResource(_Closed):
    """The work resource (contract › WorkOrder / ProvisioningJob) — the data
    API's resource, the callback body and the hub's poll response."""

    workOrderId: str = Field(min_length=1)
    status: _WorkStatus
    workType: str = Field(min_length=1)
    orderItemRef: str = Field(min_length=1)
    siteRef: str = Field(min_length=1)
    relatedWorkRef: str | None = None
    parameters: dict[str, Any] | None = None
    correlationId: str | None = None
    error: WorkErrorModel | None = None
    createdAt: str = Field(min_length=1)
    updatedAt: str = Field(min_length=1)


class CallbackDeliveryModel(_Closed):
    """The callback delivery result recorded on the work record (contract ›
    CallbackDelivery)."""

    state: Literal["scheduled", "delivered", "failed", "suppressed"]
    attempts: int = Field(ge=0)
    lastOutcome: str | None = None
    lastAttemptAt: str | None = None
    deliveredAt: str | None = None


class WorkRecordModel(_Closed):
    """A work-history record (contract › WorkRecord)."""

    id: str = Field(min_length=1)
    kind: _RecordKind
    workRef: str | None = None
    workType: str | None = None
    orderItemRef: str = Field(min_length=1)
    siteRef: str = Field(min_length=1)
    scenario: str = Field(min_length=1)
    status: _RecordStatus
    idempotencyKey: str = Field(min_length=1)
    callbackDelivery: CallbackDeliveryModel | None = None
    createdAt: str = Field(min_length=1)
    updatedAt: str = Field(min_length=1)


class SimulatorConfigModel(_Closed):
    """The run configuration (contract › SimulatorConfig)."""

    scenario: _ScenarioName
    seed: str = Field(min_length=1)
    latencyMs: int = Field(ge=0, le=25000)
    failureRate: float = Field(ge=0, le=100)
    callbackDelayMs: int = Field(ge=0)
    callbackUrl: str | None = None
    timeoutHoldMs: int = Field(ge=0, le=25000)
    workCounter: int = Field(ge=0)
    callCounter: int = Field(ge=0)


class SimulatorConfigUpdateModel(_Closed):
    """The closed config-update body (contract › SimulatorConfigUpdate —
    merge semantics; every field optional; the read-only counters are
    absent, so sending them is an unknown key → 400). Bounds are enforced
    in :mod:`fulfillment_core.config` (the single validation implementation)."""

    scenario: _ScenarioName | None = None
    seed: str | None = Field(default=None, min_length=1, max_length=64)
    latencyMs: int | None = Field(default=None, ge=0, le=25000)
    failureRate: float | None = Field(default=None, ge=0, le=100)
    callbackDelayMs: int | None = Field(default=None, ge=0)
    callbackUrl: str | None = None
    timeoutHoldMs: int | None = Field(default=None, ge=0, le=25000)


class VendorErrorPayload(_Closed):
    """The vendor error envelope (contract › VendorError)."""

    error: WorkErrorModel


class VendorErrorModel(WorkErrorModel):
    """Alias kept for symmetry with the contract's inline error schema."""


def vendor_error_body(code: str, reason: str) -> dict[str, Any]:
    """Build the ``{error: {code, reason}}`` response body."""
    return VendorErrorPayload(
        error=WorkErrorModel(code=code, reason=reason)
    ).model_dump(mode="json")

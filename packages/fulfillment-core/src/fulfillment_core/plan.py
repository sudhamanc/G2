"""The outcome-plan computation at accept (design §6 — task 3.2).

The plan is a pure function of ``(seed, scenario, work identity, config at
accept, WORKTYPE data)`` and is persisted **once** on the ``WORK#`` item:

    transitions    = [{status: progression[i], plannedAtMs: acceptedAt + stepDurationsMs[i]}]
    terminalAtMs   = plannedAt of the terminal transition (completion time)
    finalOutcome   = per the scenario rule: completed | failed
    outcomeError   = {code, reason} when finalOutcome == failed (seeded/vendor)
    callbackDueAtMs = terminalAtMs + callbackDelayMs   # >= terminalAtMs always

Under ``rejection-after-accept`` / failed ``partial-failure`` sites the
terminal transition is the failure (``failed`` at
``lastIntermediateAt + failAfterOffsetMs``); the progression up to that
point is unchanged.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from fulfillment_core.profile import VendorProfile, WorkTypeDef
from fulfillment_core.rng import frac

__all__ = ["OutcomePlan", "compute_plan"]

#: The scenario names (pinned by the spec / contract enum).
SCENARIO_HAPPY_PATH = "happy-path"
SCENARIO_PARTIAL_FAILURE = "partial-failure"
SCENARIO_TIMEOUT = "timeout"
SCENARIO_LATE_CALLBACK = "late-callback"
SCENARIO_REJECTION_AFTER_ACCEPT = "rejection-after-accept"
SCENARIO_FAIL_FIRST = "fail-first-succeeds-on-retry"

SCENARIO_NAMES: tuple[str, ...] = (
    SCENARIO_HAPPY_PATH,
    SCENARIO_PARTIAL_FAILURE,
    SCENARIO_TIMEOUT,
    SCENARIO_LATE_CALLBACK,
    SCENARIO_REJECTION_AFTER_ACCEPT,
    SCENARIO_FAIL_FIRST,
)


@dataclass(frozen=True)
class OutcomePlan:
    """The persisted outcome plan of one work item."""

    transitions: tuple[dict[str, Any], ...]
    final_outcome: str
    outcome_error: dict[str, str] | None
    terminal_at_ms: int
    callback_due_at_ms: int

    def to_item(self) -> dict[str, Any]:
        """The DynamoDB-serializable plan (stored on ``WORK#``)."""
        return {
            "transitions": [dict(t) for t in self.transitions],
            "finalOutcome": self.final_outcome,
            "outcomeError": dict(self.outcome_error) if self.outcome_error else None,
            "terminalAtMs": self.terminal_at_ms,
            "callbackDueAtMs": self.callback_due_at_ms,
        }


def _failed_plan(
    definition: WorkTypeDef,
    accepted_at_ms: int,
    fail_after_offset_ms: int,
    error: dict[str, str],
    callback_delay_ms: int,
) -> OutcomePlan:
    """The progression up to the last intermediate status, then ``failed``
    at ``lastIntermediateAt + failAfterOffsetMs`` (design §6)."""
    intermediate = definition.status_progression[:-1]  # excludes the terminal
    durations = definition.step_durations_ms
    transitions: list[dict[str, Any]] = [
        {"status": intermediate[i], "plannedAtMs": accepted_at_ms + durations[i]}
        for i in range(len(intermediate))
    ]
    last_intermediate_at = transitions[-1]["plannedAtMs"]
    failed_at = int(last_intermediate_at) + fail_after_offset_ms
    transitions.append({"status": "failed", "plannedAtMs": failed_at})
    return OutcomePlan(
        transitions=tuple(transitions),
        final_outcome="failed",
        outcome_error=error,
        terminal_at_ms=failed_at,
        callback_due_at_ms=failed_at + callback_delay_ms,
    )


def _completed_plan(
    definition: WorkTypeDef,
    accepted_at_ms: int,
    callback_delay_ms: int,
) -> OutcomePlan:
    """The full seeded progression; ``completed`` at the terminal transition."""
    progression = definition.status_progression
    durations = definition.step_durations_ms
    transitions = tuple(
        {"status": progression[i], "plannedAtMs": accepted_at_ms + durations[i]}
        for i in range(len(progression))
    )
    terminal_at_ms = int(accepted_at_ms + durations[-1])
    return OutcomePlan(
        transitions=transitions,
        final_outcome="completed",
        outcome_error=None,
        terminal_at_ms=terminal_at_ms,
        callback_due_at_ms=terminal_at_ms + callback_delay_ms,
    )


def compute_plan(
    profile: VendorProfile,
    definition: WorkTypeDef,
    *,
    scenario: str,
    seed: str,
    site_ref: str,
    work_id: str,
    accepted_at_ms: int,
    callback_delay_ms: int,
    partial_failure_threshold: float,
    fail_after_offset_ms: int,
) -> OutcomePlan:
    """The deterministic outcome plan for one accept (design §3, §6).

    ``scenario``/``seed``/``callbackDelayMs`` are the **current config at
    accept** (mid-run switches affect subsequent accepts only). The
    delivery invariant ``callbackDueAtMs >= terminalAtMs`` holds by
    construction (``callbackDelayMs >= 0``).
    """
    if scenario == SCENARIO_PARTIAL_FAILURE:
        site_frac = frac(seed, scenario, "partial", site_ref)
        if site_frac < partial_failure_threshold:
            return _failed_plan(
                definition,
                accepted_at_ms,
                fail_after_offset_ms,
                {
                    "code": profile.failure_error_code,
                    "reason": f"site {site_ref} fulfillment failed — seeded partial failure",
                },
                callback_delay_ms,
            )
        return _completed_plan(definition, accepted_at_ms, callback_delay_ms)
    if scenario == SCENARIO_REJECTION_AFTER_ACCEPT:
        return _failed_plan(
            definition,
            accepted_at_ms,
            fail_after_offset_ms,
            {
                "code": profile.failure_error_code,
                "reason": f"work {work_id} failed in flight — seeded rejection-after-accept scenario",
            },
            callback_delay_ms,
        )
    # happy-path, timeout, late-callback and fail-first all complete on
    # schedule; the scenario differences live in the accept pipeline
    # (the timeout hold, the unbounded callback delay, the FAILSEEN gate).
    return _completed_plan(definition, accepted_at_ms, callback_delay_ms)

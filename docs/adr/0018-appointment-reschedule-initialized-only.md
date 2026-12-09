# ADR-0018: Appointment rescheduling is restricted to the `initialized` state

- **Status:** Accepted
- **Date:** 2026-12-09
- **Deciders:** solution-architect (factory: add-project-reporting-and-appointments, HLD stage)
- **Change:** add-project-reporting-and-appointments
- **Applies to:** the `appointment` resource (TMF646 v4) in `project-management`

## Context

TMF646 v4 defines the appointment lifecycle (`initialized → confirmed →
completed | failed`, cancellable before completion) but does **not** forbid
patching a confirmed appointment: the spec leaves "what may change after
confirmation" open. Galaxy's spec for this change requires a testable state
machine: rescheduling — changing the time window, place or participants — is
allowed only while the appointment is `initialized`; once `confirmed` the
window is fixed and a change requires cancel-and-rebook (the proposal's
Assumptions name this as a Galaxy behavior decision).

The demo story depends on the refusal being crisp: a second reschedule attempt
after confirmation must be cleanly refused with a state-conflict error.

## Decision

- A `PATCH` that changes `validFor`, `relatedPlace` or `relatedParty` is
  accepted **only** while `status = initialized`.
- The same patch on a `confirmed` appointment is rejected with a **409** TMF
  `Error` (non-empty `code` and `reason`); the appointment is unchanged and no
  event is published.
- Changing an appointment after confirmation requires **cancel** (→
  `cancelled`) followed by **rebook** (a new appointment).
- State transitions themselves (`initialized → confirmed → completed | failed`,
  cancellation from any non-final state) follow the TMF646 lifecycle and are
  validated inside the DSQL transaction; terminal states reject any further
  patch with 409.

## Consequences

**Positive:**

- The state machine is deterministic and fully testable — every transition has
  exactly one outcome, which the spec scenarios pin.
- The demo's "reschedule refused after confirmation" story is a clean,
  observable 409 rather than an ambiguous partial update.
- No stored roll-up or calendar side effect can be invalidated by a silent
  window change on a confirmed appointment.

**Negative:**

- A client that wants to move a confirmed appointment must make two calls
  (cancel + create) instead of one patch. Accepted: the showcase flow and the
  spec both describe cancel-and-rebook as the intended path.
- This is a deliberate tightening of the literal TMF646 permissiveness; the
  deviation is documented here and in the design's Decisions (D2).

## Alternatives considered

- **Allow patching a confirmed appointment (literal TMF646 permissiveness).**
  Rejected: it makes the spec's "rescheduling after confirmation is refused"
  scenario untestable and leaves the semantics of a post-confirmation window
  change (who is notified, what happens to participants) undefined.
- **A dedicated reschedule sub-resource (`/appointment/{id}/reschedule`).**
  Rejected as over-engineering: TMF646 models the appointment as one resource
  with a `status` attribute; a sub-resource would split the lifecycle across
  two surfaces without adding behavior.

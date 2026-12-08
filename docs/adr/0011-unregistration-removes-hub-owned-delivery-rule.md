# ADR-0011: Unregistration removes the hub-owned delivery rule; the sweeper reconciles orphaned rules

- **Status:** Accepted
- **Date:** 2026-12-07
- **Deciders:** solution-architect (factory: fix-event-hub-followups)
- **Change:** fix-event-hub-followups

## Context

The delivered unregister flow (ADR-0002, design › Unregister) **disables** the
hub-owned bus rule and leaves it on the bus. Two consequences showed up in
practice:

1. **Orphan accumulation (board m-0093):** every unregistration left a disabled
   `galaxy-eventhub-<consumerId>` rule on the bus; four had to be deleted by
   hand during `add-product-catalog`.
2. **Blocked re-registration:** the rule name is deterministic per consumer
   (`galaxy-eventhub-<consumerId>`). A leftover disabled rule with a *different*
   query makes `ensure_rule` fail its describe-and-verify ("already exists with
   a different event pattern"), so a consumer cannot re-register with a changed
   query — the `fix-event-hub-followups` spec requires re-registration with a
   different query to succeed.

## Decision

**Unregistration removes the hub-owned delivery rule** instead of disabling it:

- Ordering is unchanged in spirit — delivery stops first: `DeleteRule` (stops
  delivery immediately; idempotent — `ResourceNotFoundException` counts as
  success) → retire the row → best-effort hub-owned queue deletion (unchanged,
  `OrphanQueue` metric on failure, never blocks the 204).
- The registration **compensation** path (failed registration / persist window,
  rc-2) switches from disable to delete for the same reason.
- Ownership rule unchanged: only hub-owned resources (`owner=event-hub` tag) are
  touched; pre-provisioned queues stay with their owning stack.
- Removing the rule frees the deterministic rule name, so re-registration with a
  different query converges through the existing `CreateRule` path.

**The outbox sweeper reconciles orphaned rules.** Each scheduled sweeper run
(already `rate(1 minute)`, no new schedule) additionally lists the bus rules
with the `galaxy-eventhub-` prefix, keeps those tagged `owner=event-hub`, and
deletes any whose consumer has **no active** `event_subscription` row. This
closes the residual orphan path (a compensation whose `DeleteRule` itself
failed) and would clean any legacy disabled rules. A race with an in-flight
registration retry is harmless: the retry's `CreateRule` re-converges the rule.

## Consequences

### Positive

- No orphaned rules accumulate; the bus carries exactly the rules of active
  registrations (plus transient in-flight ones).
- Re-registration with a different query works by construction (spec scenario).
- The sweeper reconciliation is a standing guarantee, not a one-off cleanup;
  it reuses the existing scheduled Lambda and its IAM (additive grants).

### Negative / trade-offs

- `DeleteRule` is slightly less conservative than `DisableRule`: a bug that
  deletes a rule belonging to an active registration would stop its delivery.
  Mitigations: the rule name is derived from the registration being unregistered
  (never a scan-and-delete on the unregister path), the sweeper only deletes
  rules with no active row, and every deletion is tagged/logged with the
  correlation id.
- The sweeper's reconciliation adds a `ListRules` pagination + tag check per run
  (a handful of API calls at showcase scale) and a small DSQL lookup per
  candidate rule.

## Alternatives considered

- **Keep `DisableRule` and add a separate cleanup job.** Rejected: two
  mechanisms for one lifecycle, and the disabled-rule state still blocks
  re-registration with a different query until cleaned.
- **Per-subscription (non-deterministic) rule names** so leftovers never collide.
  Rejected: the deterministic name is what makes retry convergence and
  stranded-row recovery work (rc-2, migration 0008 guard); renaming would
  rework the delivered recovery paths for a problem deletion solves.
- **One-off cleanup script for legacy rules.** Rejected as insufficient alone:
  it fixes today's residue but not the recurrence path (failed compensation);
  the four known orphans were already cleaned by hand in m-0093.
# ADR-0027: Task due/overdue notifications come from a service-owned scheduled sweep with per-due-date checkpoints

- **Status:** Accepted
- **Date:** 2026-12-14
- **Deciders:** solution-architect (factory: add-notification-service, HLD stage)
- **Change:** add-notification-service

## Context

OM-PM-81's "task due" and "overdue" categories have **no upstream event**: a
due date is a property of a task, not a state change, and the look-ahead
window ("due in ≤ N days") is a property of the *rule*, which lives in the
notification service. Board decision m-1457 (adopted) rejected requiring
project-management to emit deadline events — that would couple this change to
an undelivered contract and put rule-owned semantics (the window) into a
publisher.

The spec (add-notification-service) fixes the semantics: a task within the
rule's window produces one task-due notification; an open task past its due
date produces one overdue notification; **at most once per category per due
date**; a sweep restart or reschedule must not re-notify; **changing a task's
due date re-opens notification** for the new date.

## Decision

The notifications service owns a **scheduled deadline sweep**:

1. **Trigger:** EventBridge Scheduler runs the sweep Lambda on a fixed
   schedule (default hourly, configurable). An authorized operations endpoint
   can also trigger a sweep on demand — the demo story ("fast-forward a task
   into its due-date window and watch the sweep notify") must not depend on
   waiting for the clock.
2. **Source of truth is live data.** Each run reads open tasks with due dates
   from project-management's REST API over the service's M2M identity. No
   local task projection is kept, so due-date edits, owner changes and task
   closure are always current — the same no-projection stance as ADR-0026
   decision 6.
3. **Checkpointing makes runs idempotent per due date.** Each notification
   the sweep creates is written, in one DSQL transaction, together with a
   checkpoint row keyed `(task_id, category, due_date)` protected by a unique
   constraint. A task already checkpointed for a (category, due date) is
   skipped. Sweep restarts, reschedules and overlapping runs therefore never
   re-notify. The checkpoint key embeds the due date, so **a due-date change
   is a new key and re-opens notification naturally** — no invalidation logic
   and no dependence on catching a change event.
4. **`ProjectTaskStateChangeEvent` is consumed as a freshness aid, not a
   correctness dependency.** It lets the service retire checkpoints for
   completed/cancelled tasks and surface due-date changes promptly; if such an
   event is missed, the next sweep's live read still produces the correct
   outcome because the checkpoint key carries the due date.
5. **Sweep notifications reuse the event path.** They carry a deterministic
   synthetic source id (`sweep:<taskId>:<category>:<dueDate>`) so they flow
   through the same rule evaluation, recipient resolution, dedup, outbox and
   announcement machinery as event-driven notifications.

## Consequences

- The service acquires exactly one scheduled job (scale-to-zero Lambda +
  EventBridge Scheduler: no idle charge). Sweep duration is bounded by the
  number of open tasks with due dates (showcase: hundreds), paginated reads
  against project-management.
- Correctness of "once per due date" and "re-open on change" rests on the
  unique checkpoint key, not on event ordering — robust against redelivery,
  missed events and manual triggers.
- A due-date change is noticed at the next sweep (≤ interval) even without the
  state-change event; that latency is within the demo's expectations and the
  spec asserts only "the next sweep produces one further notification".
- project-management becomes a scheduled-read dependency: if it is down, the
  sweep run fails and retries on the next schedule; no notifications are lost
  (checkpoints only exist for successfully notified tasks).

## Alternatives considered

- **project-management emits due/overdue events.** Rejected (m-1457): the
  look-ahead window is rule configuration, publisher-side events would hard-code
  it, and it couples this change to an undelivered contract.
- **Notification-service-owned task projection fed by
  `ProjectTaskStateChangeEvent`.** Rejected: a projection can drift (missed
  events, out-of-order redelivery) and would be the source of truth for a
  correctness-critical "once per due date" guarantee; live reads are simpler
  and authoritative at showcase scale.
- **A durable execution or timer per task.** Rejected: weeks-long per-task
  executions for a property change are exactly the pattern §2.2 warns against;
  a cheap scheduled set-difference is the right tool.
- **Checkpoint on `(task_id, category)` only, with invalidation on change.**
  Rejected: invalidation logic (and its failure modes) disappears when the due
  date is part of the key.
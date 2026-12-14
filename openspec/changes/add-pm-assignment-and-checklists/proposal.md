# Proposal

## Why

Today a customer project is created from an accepted order with no ownership model: there is no unassigned queue, no Program Manager who oversees multiple Project Managers, no way to hand a project or a task over mid-flight, and no handoff/closure checklists gating execution and project closure. Internal PMs have no single "what do I need to act on" view and no overdue-task reporting. This is the biggest remaining gap in the project-management module for the order-manager workspace (stakeholder requirements OM-PM-01..05, OM-PM-10, OM-PM-41/42/43, OM-PM-90/91).

## What Changes

- **Program Manager persona and supervision scope** (OM-PM-01, identity-access): a new `program-manager` role overseeing a set of PMs; Program Managers see and act on the projects of the PMs they oversee. Admin keeps unrestricted assign/reassign.
- **Project ownership and the unassigned queue** (OM-PM-02, project-management): newly created projects with no owner land in an unassigned queue visible to the PM community; assignment removes them from the queue.
- **Assignment modes** (OM-PM-03, project-management): self-assign (claim), manual assign/transfer by Program Manager or Admin, and rule-based automatic assignment (ordered, configurable rules, e.g. by customer) applied when a project is created. Every assignment change is evented and idempotent.
- **Task ownership defaults and task actions** (OM-PM-04, OM-PM-41, project-management): tasks default to the project's PM and are reassignable by authorized users; tasks can be **recalled** (returned to the project's open pool), **bypassed** (skipped with a mandatory reason) and **transferred** to another user, each recorded with actor and timestamp.
- **Handoff checklist gating execution** (OM-PM-10, project-management): a configurable checklist (named, mandatory-optional items) instantiated per project; the project cannot be marked ready for execution while mandatory items are open, and the gate is refused with a TMF 409 naming the open items.
- **Closure checklist and customer acceptance** (OM-PM-90/91, project-management): a configurable closure checklist (customer acceptance, supplier invoice clearance, final drawings, delivery report); project closure requires all mandatory items done, and the customer-acceptance capture (who, when, evidence reference) is archived immutably and stays retrievable after closure.
- **Read-only project visibility for other internal users** (OM-PM-05, identity-access + project-portal): an internal read-only role may read any customer's project data; any mutation is refused.
- **"My follow-ups" view** (OM-PM-42, project-portal): a per-user workspace listing the projects, tasks (including ad hoc tasks) and checklist items the user must act on, with overdue flags.
- **Overdue-task reporting** (OM-PM-43, project-management + project-portal): overdue tasks (past due date, not completed/bypassed/cancelled) are queryable and visible per PM, per Program Manager oversight scope and to Admins.
- **New events** (project-management): `CustomerProjectAssignmentChangeEvent`, `ProjectTaskAssignmentChangeEvent` and `ProjectChecklistStateChangeEvent` on the existing hub, so portal views update live.

All deltas are strictly **additive** to the `project-management`, `project-portal` and `identity-access` specs — no existing requirement is modified or removed (the project-management cluster is being changed concurrently by #16, #18 and #20).

## Capabilities

### New Capabilities

None.

### Modified Capabilities

- `project-management`: ADDED requirements — project ownership and unassigned queue; assignment modes (self-assign, manual, rule-based, transfer) with events; task ownership defaults, recall/bypass/transfer; handoff checklist gating execution-ready; closure checklist gating closure with archived customer acceptance; overdue-task reporting; new assignment/checklist events.
- `project-portal`: ADDED requirements — unassigned-queue and assignment views; "my follow-ups"; handoff and closure checklist UI with gate feedback; overdue-task view; Program Manager oversight view; read-only rendering for internal read-only users.
- `identity-access`: ADDED requirements — Program Manager role and supervision scope; PM-to-Program-Manager assignments managed by Admins; read-only internal visibility across all customers.

## Impact

- **Components:** `project-management` (ownership, queue, checklists, task actions, overdue reporting), `identity-access` (new roles, supervision and read-only policies, PM-to-Program-Manager assignment resource), `apps/project-portal` (PM workspace views).
- **Contracts:** new/extended OpenAPI resources under `contracts/openapi/` for project-management (project owner/assignment, checklist template + instance, checklist item actions, overdue-task query) and identity-access (PM-to-Program-Manager assignment resource, TMF672-shaped role handling for the new roles); new AsyncAPI channels in `contracts/asyncapi/` for the three new events.
- **TMF APIs touched:** TMF672 (role/permission administration for the new roles), TMF630 conventions for all new resources, TMF688 hub for the new events. No new TMF API is introduced.
- **Events:** `galaxy.project-management.CustomerProjectAssignmentChangeEvent`, `...ProjectTaskAssignmentChangeEvent`, `...ProjectChecklistStateChangeEvent` (CloudEvents envelope, one per change, same-transaction commit, idempotent consumers).
- **Data:** new/extended domain tables for project ownership and assignment history, checklist templates and instances, checklist items, task action history (recall/bypass/transfer), customer-acceptance archive.
- **UIs:** Project Portal — unassigned queue, assignment actions, my follow-ups, checklists with gate feedback, overdue-task view, read-only mode.
- **Agents/MCP tools:** project-management MCP tools for assign/transfer/recall/bypass and checklist completion; the project-status agent can answer follow-up and overdue questions scoped to the caller.
- **Policies:** Verified Permissions policies for `program-manager` scope and the read-only internal role; enforcement stays fail-closed through the policy service.
- **Simulators:** none required.

## Out of scope

- Required-document-type configuration gating the handoff checklist (OM-PM-12) and TMF667 documents/notes (OM-PM-11/13) — change #16 `add-project-documents-and-notes`.
- Full audit trail at order/item/site/task level (OM-PM-95) — change #18 `add-entity-audit-trail`.
- Appointment flow-back (OM-PM-51) — change #20 `add-appointment-flowback`.
- Notification delivery (in-app/email) for assignment and overdue events — change #17 `add-notification-service`; this change only emits the events.
- Enrichment checklists per archetype and site readiness/release gating (OM-PM-20/21) — change #9.
- Rollout groups, releases and sub-project ownership (OM-PM-30/31) — change #4/#5.
- KPI board and PM performance metrics (OM-PM-73) — change #14.
- Load-balanced or capacity-aware automatic assignment (e.g. round-robin by workload).

## Assumptions

- The Project Portal application hosts the internal PM workspace (queue, follow-ups, checklists, overdue views) alongside the customer-facing views, gated by role — the roadmap assigns this change to the `project-portal` capability; the app's existing customer-scoping requirements are untouched.
- "Gating execution" is expressed at the project level: a project cannot be marked ready for execution while its handoff checklist has open mandatory items. Whether downstream orchestration additionally honors the gate is a design decision for the architect; the spec only fixes the project-level gate and the exposed readiness state.
- Checklist templates are generic configuration (named items, mandatory flag, optional owner); per-archetype binding of required documents/checklists belongs to #16/#9 and is not modeled here.
- Rule-based assignment matches on customer (optionally other simple project attributes) to a target PM, first-match-wins in configured order; if no rule matches or the target is not an active PM, the project stays in the unassigned queue (assignment never blocks project creation).
- "Default PM group" for the unassigned queue means every active user holding the project-manager role; the queue is not further group-scoped in this change.
- Recall returns a task to the project's open, unassigned pool; bypass permanently skips a task with a recorded reason and excludes it from open/overdue counts; neither deletes the task.
- Customer acceptance capture stores who accepted, when, and an evidence reference (e.g. a document id); storing and versioning the acceptance document itself is #16's TMF667 work.
- Assignment and task-action commands are synchronous REST with `Idempotency-Key`; the async variant is the event stream consumers (portal, notifications later) observe.

## Demo story

A new enterprise order is accepted and its project lands in the **unassigned queue** in the Project Portal. A **Program Manager** opens the queue, assigns the project by rule (or manually to a named PM), and the project vanishes from the queue as the assigned PM's portal updates live. The PM works **my follow-ups**, transfers one task to a colleague and bypasses another with a reason, completes the **handoff checklist**, and only then can mark the project ready for execution — the gate refuses with the open items named until they are done. At the end, the PM runs the **closure checklist**, captures customer acceptance, and closes the project; the acceptance record stays archived and retrievable, and an admin sees the **overdue-task report** across all PMs.
# Proposal

## Why

Internal users (order operations, project managers, program managers) currently have to watch dashboards to learn that something needs their attention: an order slips into jeopardy, a milestone is reached, a task is due or overdue, a product order is accepted from CPQ. Requirement OM-PM-80/81 asks for a shared, event-driven notification service (in-app and email) that pushes these signals to the right people, so attention is directed instead of hunted. The platform already has the guarantee this needs — every state change is published on the event hub (event-hub capability, TMF688) — so the service can be a pure consumer that turns hub events into notifications.

## What Changes

- Add a new **notifications** component (`services/notifications/`), a shared event-driven notification service, with the new **`notifications`** capability (authorized by the consolidation roadmap; no §2.1 baseline spec exists for it).
- The service consumes hub events as a registered TMF688 listener, deduplicates on event id, and evaluates them against **configurable notification rules** (event type + optional filter → template, channels, recipient resolution, severity, enabled flag). Rules are data managed through a TMF630-style REST API — adding or changing a notification is configuration, not code.
- Seed rules for the six OM-PM-81 categories: **jeopardy** (`PlanJeopardyRaisedEvent`), **milestone reached** (`PlanMilestoneReachedEvent`, `MilestoneStateChangeEvent`), **PO sent** (`ProductOrderCreateEvent` / `ProductOrderStateChangeEvent` for the accepted order), **task due** and **overdue** (produced by a scheduled deadline sweep over tasks with due dates — no upstream event exists for deadlines), and **at risk** (seeded but disabled until the four-date model, consolidation change 3, ships its at-risk events).
- **In-app delivery:** each recipient gets a notification in their own list (paged, filterable by unread, mark-as-read, unread count); users can never read another user's notifications.
- **Email delivery:** email notifications are sent through the configured email transport; delivery outcome is recorded; a failing send is retried a bounded number of times and then surfaced to operations as a failed notification with a resend action.
- Notifications are announced on the hub (`NotificationCreateEvent`, `NotificationStateChangeEvent`) so connected Studio/Portal views update live without polling.
- Read access to a user's own notifications is exposed as an MCP tool for the agents (scoped to the calling user), per the platform's every-component convention.
- An email-capture simulator endpoint lets tests and demos assert sent email content without a real mail system.

## Capabilities

### New Capabilities

- `notifications`: the shared event-driven notification service — hub-event consumption with idempotent dedup, configurable notification rules, scheduled deadline sweeps for due/overdue, in-app notification list and read behavior, email delivery with bounded retries and operations visibility, propagation bound (OM-NFR-14: event → notification p95 ≤ 30 s), and event announcements for live UI updates.

### Modified Capabilities

- None. The service only consumes existing events (product-ordering, orchestration, project-management, event-hub) and does not change any of their requirements. Customer-facing communications (OM-PM-82) stay with the external messaging platform (TMF681) consuming the same hub events; no requirement there changes.

## Impact

- **TMF APIs:** consumes TMF688 (hub/listener registration, event delivery); exposes a TMF630-style REST API for notification rules (admin) and notifications (recipient-scoped read, mark-as-read). TMF681 is referenced only as the external, out-of-scope consumer of the same events.
- **Components touched (AGENTS.md §2.1):** new `notifications` component (authorized by consolidation roadmap row 17 and its assumptions); `event-hub` as the event source (no requirement change); `identity-access` for roles/user resolution (no requirement change); `apps/studio` and `apps/project-portal` gain a notification indicator reading the new API (UI surfacing is an impact, spec'd only as the notifications capability's observable list/read behavior here).
- **Contracts:** new `contracts/openapi/notifications.openapi.yaml` (rules + notifications resources, TMF630 style) and `contracts/asyncapi/notifications.asyncapi.yaml` (`NotificationCreateEvent`, `NotificationStateChangeEvent`); event-hub AsyncAPI channel documentation gains the new consumed event types as listener queries (documentation only).
- **Events:** consumed — `PlanJeopardyRaisedEvent`, `PlanMilestoneReachedEvent`, `MilestoneStateChangeEvent`, `ProjectTaskStateChangeEvent`, `ProductOrderCreateEvent`, `ProductOrderStateChangeEvent` (all existing, `galaxy.<component>.<TmfEventType>` convention). Emitted — `NotificationCreateEvent`, `NotificationStateChangeEvent` in the same convention, through the transactional outbox.
- **Data:** new tables in the domain store — notification rules, notifications (per recipient), delivery attempts, deadline-sweep checkpoints; consumer dedup by event id.
- **UIs:** Studio and Project Portal show an unread-notification indicator and a notification list for the signed-in internal user (bell/menu surfacing implemented by the owning UI changes consuming this API).
- **Agents/MCP:** a read-only `list_my_notifications`-style MCP tool for the notification-aware agents (project-status/copilot), scoped to the calling user.
- **Simulators:** an email-capture transport in the simulator set that records sent messages for tests and demos.
- **Infra:** one new serverless component (event consumer, scheduled sweep, REST endpoints); no new always-on compute. Idle cost stays near zero.

## Out of scope

- Customer-facing communications (OM-PM-82): the enterprise messaging platform (TMF681) is external and consumes the same hub events; no customer-facing channel (SMS, email to customer contacts, portal messages to CPMs-as-customers) is built or spec'd here.
- Building CPQ, Cosmos, OSO, NRM or a real mail system — email goes through a configured transport; tests/demo use the capture simulator.
- Per-user notification preferences and digest batching (future enhancement on top of the rules registry).
- At-risk notifications going live — the rule is seeded disabled until consolidation change 3 (`add-four-date-model`) ships its at-risk events.
- Re-specifying any publishing component's event contract; the notification service is a pure consumer.

## Assumptions

- `notifications` is a new capability/component authorized by the consolidation roadmap (row 17 + assumptions); its baseline spec starts with this change.
- "PO sent" (OM-PM-81) means the product order has been sent from CPQ and accepted/acknowledged by the platform — i.e. `ProductOrderCreateEvent` and the order's acceptance state change. Recorded here because the requirement text is terse.
- "Task due" and "overdue" have no upstream events (deadlines are properties, not state changes), so the service owns a scheduled deadline sweep; the sweep reads task due dates through the platform's task data and is checkpointed so an item is notified once per due date per category.
- Recipients are internal platform users only; resolution happens at event time against current assignments (task owner, assigned project PM, role holders, named users).
- The event hub already guarantees per-consumer isolation and idempotent-consumption contract; the notification service relies on it and its own failures cannot delay other consumers.
- Propagation target OM-NFR-14 (event → notification p95 ≤ 30 s) is a functional bound the specs assert; load-scale NFRs remain with the NFR baseline.
- The external messaging platform's listener registration is out of scope — the hub already delivers to any registered listener.

## Demo story

A viewer triggers a jeopardy condition on an in-flight order in the orchestration demo: within seconds, the assigned PM's Studio bell shows a "Jeopardy on order PO-…" notification and an email lands in the capture inbox, while the external messaging platform's listener receives the very same `PlanJeopardyRaisedEvent` — showing one event stream feeding both internal and (external) customer-facing comms. The viewer then edits a notification rule in Studio (add a role recipient, flip a channel) with no deploy, fast-forwards a task to its due-date window, and watches the task-due sweep notify its owner; the at-risk rule is shown seeded but disabled until the four-date model arrives.
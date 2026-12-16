# Notifications component

The shared **notifications** capability (add-notification-service — ADR-0026/
0027/0028): a pure hub-event consumer + scheduled deadline sweep that turns
catalog **rules-as-data** into per-recipient in-app and email notifications
for internal users, within the OM-NFR-14 propagation bound (p95 ≤ 30 s).

## Surfaces

- **REST API** (`notifications.router.handler`, base
  `/tmf-api/notificationManagement/v1`, contract
  `contracts/openapi/notifications.yaml`): rule management
  (`notificationRule` list/create/read/patch — enable/disable is a PATCH of
  `enabled`, rules are never deleted), the owner-scoped user surface
  (`notification` list/get/unreadCount/mark-read — the recipient is always
  the token subject, structural scoping), the operations surface
  (`notificationDelivery` failed list + audited resend,
  `notificationUnresolvedResolution`, `deadlineSweep` on-demand trigger).
  Cognito JWT on every route; Cedar fail closed (`manageNotificationRules`
  admin / `operateNotifications` ops; VP outage → 503, never open).
- **Event consumer** (`notifications.consumer.handler`): SQS ESM × 3 over the
  component-scoped hub delivery queues
  (`galaxy-eventhub-notifications-{po,orch,pm}`), batch 10,
  `ReportBatchItemFailures`. The pipeline follows design › Workflows 1 in
  the pinned order — envelope parse + TM-7 component-prefix check → dedup
  marker **read** → load enabled rules (D8) → match → resolve recipients →
  commit (one DSQL transaction per recipient; the unique key
  `(source_event_id, recipient_user_id, channel)` is the authoritative dedup)
  → **post-commit** best-effort dedup marker write (TM-2) → fail-open AppSync
  announce → bounded-retry email sends.
- **Deadline sweep** (`notifications.sweep.handler`): hourly + on-demand +
  `{"mode": "retention"}` daily. UTC day boundary (Q11); checkpoints unique
  `(task_id, category, due_date)` — once per category per due date;
  checkpoints are **exempt from age-based retention** (TM-3).
- **Command consumer** (`notifications.command_consumer.handler`): the async
  rule-command entry (`notifications-rule-commands` + DLQ) — the same command
  handlers + the same Cedar decisions as the REST path through the shared
  IdempotencyGateway (the project-management pattern verbatim).
- **Deploy-time CR functions**: `notifications.seed.lambda_handler` (the six
  seed rules, ensure-by-natural-key) and
  `notifications.registration.lambda_handler` (the three component-scoped hub
  listener registrations, 201/409 → done).

## Events

- **Consumed** (six, all existing producers): `ProductOrderCreateEvent`,
  `ProductOrderStateChangeEvent`, `PlanJeopardyRaisedEvent`,
  `PlanMilestoneReachedEvent`, `MilestoneStateChangeEvent`,
  `ProjectTaskStateChangeEvent` (the freshness leg — retires closed tasks'
  checkpoints, never notifies).
- **Produced** (contract `contracts/asyncapi/notifications.yaml`):
  `NotificationCreateEvent` (subject = notification id, one per recipient)
  and `NotificationStateChangeEvent` (changed fields only) via the
  transactional outbox (`notification_outbox`) + the shared sweeper.

## Email transport (ADR-0028)

`GALAXY_EMAIL_TRANSPORT` (`ses` | `capture`) — fixed stack config, never
rule/user-editable. Both transports are **plain-text only** and **CR/LF-strip**
the subject and addresses (TM-5). Bounded in-invocation retries (3 attempts,
~1 s/2 s), then `failed` + last error; recovery is the audited operations
resend. The `capture` transport posts to the email-capture simulator
(`simulators/email-capture/`) with the `X-Api-Key` from Secrets Manager (TM-1).

## Configuration

Per-function env split per design › Configuration (the m-1254 lesson — every
function names its own upstream URLs). Secrets (M2M client secret, AppSync
events key, capture API key) live only in Secrets Manager — never env values,
never logs.

## Full documentation

The component README, the runbook and the demo doc are tech-writer tasks
(10.1–10.3); this stub carries the module map until then.
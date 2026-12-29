# `services/notifications` — the notifications component (shared, event-driven)

The Galaxy **notifications** capability (change `add-notification-service`,
consolidation roadmap row 17; ADR-0026/0027/0028): a shared, event-driven
notification service for **internal users** (order operations, project
managers, program managers). It is a **pure hub-event consumer + scheduled
deadline sweep** that turns **rules-as-data** into per-recipient in-app and
email notifications within the OM-NFR-14 propagation bound (event published →
notification created, p95 ≤ 30 s). Adding, changing or enabling a
notification is **configuration, not code** — rules are DSQL rows behind a
TMF630-style API, and a rule edit affects the next event with no deploy.

The component is **four plain event-driven Lambdas** (API router, SQS event
consumer, sweep function, async command consumer) plus **two deploy-time
custom-resource functions** (seed, listener registration) — **no durable
executions** (processing is short and stateless; §8.3 reserves durable
executions for waits/sagas), no callbacks, no integration-hub connectors. It
**references but does not own** task/project data (project-management), role
and user data (identity-access) and order data (product-ordering) —
recipient resolution reads them live over the component's M2M identity
(design D4, no projection).

Contracts: [`contracts/openapi/notifications.yaml`](../../contracts/openapi/notifications.yaml)
(the API) and [`contracts/asyncapi/notifications.yaml`](../../contracts/asyncapi/notifications.yaml)
(the two produced events + the seven consumed types). Spec:
[`openspec/changes/archive/2026-12-25-add-notification-service/specs/notifications/spec.md`](../../openspec/changes/archive/2026-12-25-add-notification-service/specs/notifications/spec.md)
(9 requirements, 30 scenarios). Design:
[`openspec/changes/archive/2026-12-25-add-notification-service/design.md`](../../openspec/changes/archive/2026-12-25-add-notification-service/design.md).

## API surface — 12 operations

Base path `/tmf-api/notificationManagement/v1`, dispatched by the single
Lambda entry point `notifications.router.handler` (an unknown route gets a
TMF-shaped 404). Cognito JWT on **every** route (401 TMF `Error` without or
with an invalid token); Cedar **fail closed** — a policy-service outage is
`503 PolicyServiceUnavailable`, never 403, never open.

| Operation | Method + path | Idempotency-Key | Authorization |
|---|---|---|---|
| `listNotificationRule` | `GET /notificationRule` | n/a (read) | `manageNotificationRules` (admin) |
| `createNotificationRule` | `POST /notificationRule` (closed payload) | **required** | `manageNotificationRules` |
| `getNotificationRule` | `GET /notificationRule/{id}` | n/a (read) | `manageNotificationRules` |
| `patchNotificationRule` | `PATCH /notificationRule/{id}` (merge-patch; enable/disable is a PATCH of `enabled`; rules are **never deleted** — disable-don't-delete) | **required** | `manageNotificationRules` |
| `listNotification` | `GET /notification` (newest first; filters `unread`/`category`/`orderId`; `offset`/`limit` + `X-Total-Count`/`X-Result-Count`) | n/a (read) | none — **owner-scoped by construction** |
| `unreadCount` | `GET /notification/unreadCount` | n/a (read) | none (owner-scoped) |
| `getNotification` | `GET /notification/{id}` | n/a (read) | none (foreign id → 404) |
| `markRead` | `POST /notification/{id}/read` | **not required** (idempotent by state) | none (owner-scoped) |
| `listNotificationDelivery` | `GET /notificationDelivery` (failed worklist + full attempt history) | n/a (read) | `operateNotifications` (orderOperations; admins pass) |
| `resendNotificationDelivery` | `POST /notificationDelivery/{id}/resend` | **required** | `operateNotifications` |
| `listNotificationUnresolvedResolution` | `GET /notificationUnresolvedResolution` (read-only diagnosis) | n/a (read) | `operateNotifications` |
| `triggerDeadlineSweep` | `POST /deadlineSweep` (202; async-invokes the sweep with `mode: on-demand`) | **required** | `operateNotifications`; 429 `SweepAlreadyRunning` overlap guard |

**Owner scoping is structural, not policy** (threat-model V-1/V-2): every
user-endpoint query binds `recipient_user_id` from the **verified token
subject** — never from a header or body field; a foreign notification id is a
404 `NotFound` indistinguishable from missing (single-statement read/mark-read
carrying the subject in the WHERE clause — no TOCTOU, no content leak). The
user endpoints carry **no Cedar policy** (a policy would only add a failure
mode). Every rule write emits a structured **TM-4 audit entry before the
commit** (`{event: rule_write, operator, rule_id, action, changed field
names only — never values, correlation_id}`; fail-open log, alarmed on
`RuleWriteAuditMissing`).

**Error model** (TMF `Error` with non-empty `code`/`reason` on every failure):
400 (`InvalidValue`, `MissingAttribute`, `UnknownAttribute`,
`MissingIdempotencyKey`, `InvalidFieldSelection` — closed payloads, unknown
`fields=` attributes never reach SQL), 401 `Unauthorized`, 403 `Forbidden`,
404 `NotFound`, 409 (`AlreadyExists` on the rule `name` natural key,
`AlreadySent`/`NotResendable` on resend of a non-`failed` record), 429
`SweepAlreadyRunning`, 503 (`PolicyServiceUnavailable`,
`DependencyUnavailable`), 500 `InternalError` (never containing secrets,
email bodies or other users' data).

## Rules-as-data (the heart of the component)

A rule row (`notification_rule`) carries: trigger (`event` with `eventTypes`
+ optional `payloadFilter`, or `sweep` with `sweepWindowDays`), `channels`
(`in-app` and/or `email`), `recipientSpecifiers` (`taskOwner`, `projectPm`,
`role:<name>`, `user:<id>`), `severity`, four `{{token}}` templates (in-app
title/body, email subject/body) and `enabled`. Multi-valued config stores as
`jsonb` arrays with `jsonb_typeof` CHECKs (DSQL has no array columns); every
filtered/sorted field is a typed column.

- **Templates** are pure `{{token}}` string substitution from a fixed context
  map (`order.id`, `order.state`, `project.id`, `project.name`, `task.id`,
  `task.title`, `task.dueDate`, `event.type`, `event.time`, `correlation.id`,
  `recipient.name`, `category.label`, `severity.label`) — **no expressions, no
  functions, no network/file/code execution**; unknown tokens render empty; a
  malformed token (`{{` unbalanced) is a 400 at rule-write time. Rendering
  happens inside the commit's input preparation — the **stored strings are
  rendered**; the announcement and the list never re-render.
- **Eligibility**: a rule is actionable only when `enabled`, the event name is
  in `eventTypes`, and **every** `payloadFilter` dot-path is present in the
  event data with its value in the allowed set (the filter restricts, never
  widens). Enabled rules load whole per batch from DSQL (design D8 — no
  cache), so a rule edit affects the next event immediately.
- **Six seed rules** (deploy-time CR `notifications.seed.lambda_handler`,
  ensure-by-natural-key — the `name` unique index **is** the idempotency key;
  a re-run is a no-op):

  | Name | Category | Trigger | Channels | Recipients | Enabled |
  |---|---|---|---|---|---|
  | `jeopardy-project-pm` | jeopardy | `PlanJeopardyRaisedEvent` | in-app | `projectPm` | `true` |
  | `milestone-reached-project-pm` | milestone-reached | `PlanMilestoneReachedEvent`, `MilestoneStateChangeEvent` | in-app | `projectPm` | `true` |
  | `po-sent-order-operations` | po-sent | `ProductOrderCreateEvent`, `ProductOrderStateChangeEvent` (filter `event.productOrder.state: [acknowledged]`) | in-app + email | `role:orderOperations` | `true` |
  | `task-due-owner` | task-due | sweep (window 3 days) | in-app | `taskOwner` | `true` |
  | `task-overdue-owner` | overdue | sweep | in-app | `taskOwner` | `true` |
  | `at-risk-placeholder` | at-risk | `PlanItemAtRiskRaisedEvent` | in-app | `projectPm` | `true` |

  All six rules are **seeded enabled** (spec › Seed rules cover the six
  notification categories). The PO-sent role specifier uses the delivered
  TMF role name `orderOperations` (exact role-name match; identity-access
  seed). The two task rules are **in-app only** (RC-N3): the `taskOwner`
  specifier resolves from the task record's `owner` field and never carries
  an email address, so an email channel there could never fire. The at-risk
  rule ships enabled now; `add-four-date-model` remains the producer of
  `PlanItemAtRiskRaisedEvent`.

## Event consumer — the pinned pipeline (TM-2 ordering is load-bearing)

`notifications.consumer.handler`: SQS event-source mapping × 3 over the
component-scoped hub delivery queues
(`galaxy-eventhub-notifications-{po,orch,pm}`), batch 10,
`ReportBatchItemFailures`. Per message:

1. **parse-envelope** — invalid envelope → **permanent reject** (log + ack,
   never retried). **TM-7 component-prefix check**: the event's component
   must match the queue leg it arrived on (`-po` ↔ `galaxy.product-ordering.*`,
   `-orch` ↔ `galaxy.orchestration.*`, `-pm` ↔ `galaxy.project-management.*`;
   mismatch → permanent reject); `galaxy.eventhub.canary.*` → silent ack.
2. **dedup-check** — **read** the DynamoDB marker (`event_id`, TTL 7 d,
   `galaxy-notifications-consumed-events`). Present → ack, no effect — but
   first run **stranded-pending recovery** for this source (below).
3. **load-rules** (enabled, per batch). `ProjectTaskStateChangeEvent` takes
   the **freshness branch**: retire the closed task's checkpoints in one
   transaction and ack — it never produces notifications (ADR-0027: a
   freshness aid, never a correctness dependency).
4. **match-rules** (the eligibility rule above). No match → ack, no effect.
5. **resolve-recipients** — per specifier, with union dedup on user id:
   `projectPm` = orderid → product-ordering `GET /productOrder/{id}` →
   `relatedParty[role=customer]` → identity-access `GET
   /customerAssignment?customer=<externalId>` → `user.id`; `role:<name>` =
   role → `userRole` holders, keeping **active holders with an email on
   file**; `user:<id>` = the user resource; `taskOwner` = the task record's
   owner (sweep context only). **Emails come from the identity-access `user`
   resource only — never Cognito attributes.** Per-specifier isolation: a
   source answering "no one" records an
   `notification_unresolved_resolution` row and the event continues; a source
   **down** (5xx/timeout after one immediate retry) fails the message → SQS
   redelivery owns the retry → DLQ after 5.
6. **commit** — one DSQL transaction per recipient (deterministic order —
   sorted by user id): the in-app row (`state='unread'`) and/or the
   email-channel row (`delivery_state='pending'`, `recipient_email` set — a
   recipient **without** an email address gets no email row: no send, no
   record, not a failure), plus `notification_outbox`
   `NotificationCreateEvent` rows in the **same** transaction. The DSQL
   unique key `(source_event_id, recipient_user_id, channel)` is the
   **authoritative dedup** (UniqueViolation → skip that row, commit
   continues).
7. **dedup-marker** — **after the commit succeeds**, conditional
   `attribute_not_exists(event_id)` write, TTL 7 d, **best-effort** (a write
   failure is logged + metric'd, never fails the message). This ordering is
   the TM-2 fix: a marker written *before* processing would leave a
   crash window (marker present + notification absent) where the redelivery
   acks on the marker — **silent notification loss**. With the post-commit
   write, a crash in any earlier step leaves the marker absent and the
   redelivery reprocesses; the unique key still prevents duplicates.
8. **announce-live** — best-effort AppSync Events publish per recipient
   channel `/users/{userId}/notifications` (fail-open, design D7 — either
   config key absent makes the publish a no-op; an error is never raised).
9. **send-email** — after commit, outside the propagation bound: bounded
   in-invocation retries (3 attempts, ~1 s/2 s backoff) through the
   configured transport; each attempt appends a `notification_delivery_attempt`
   row; the outcome updates the delivery row + **mirrors to the in-app
   sibling's `delivery_state`/`delivery_last_error`** (RC-N1 — the read side
   builds the `emailDelivery` summary from the in-app row's own mirror, so a
   page issues exactly one query + count) + a `NotificationStateChangeEvent`
   outbox row on transition. Exhaustion → `failed` + last error, **no further
   automatic attempts** — recovery is the audited operations resend.

**Two-layer dedup** (design D2): the DynamoDB marker is the fast-path skip
cache; the DSQL unique key is the authoritative guarantee — a redelivery
after a partial commit can never create a second notification.

**Stranded-pending recovery (RC-N2).** An invocation that commits and then
dies before the sends (Lambda timeout mid-batch, deploy/kill) would strand
the email rows at `pending` forever — the marker ack or the unique-key skip
never re-sends, and the resend endpoint only accepts `failed`.
`notify.recover_pending_sends(source_event_id)` re-sends a source's rows
still `pending` with the **same bounded policy** (attempt numbering continues
the delivery's history; a recovered send that exhausts goes `failed` — the
audited resend then owns recovery; `sent`/`failed` rows are never touched).
It runs on the **three stranding paths**: the consumer's duplicate path
(marker present, before the ack), the consumer's reprocess path (marker
absent, after the sends, gated on a dedup-skipped email row) and the sweep's
checkpoint-skip leg (best-effort — the next hourly run retries).

Failure classification: transient faults raise → SQS redelivery → DLQ after
5 (`maxReceiveCount 5`; redrive via event-hub ops, audited); permanent faults
ack. Steps 1–6 + the commit are the propagation-bound path (typical < 5 s);
email and AppSync run after commit, outside it.

## Deadline sweep + retention (ADR-0027)

`notifications.sweep.handler` — EventBridge Scheduler `rate(1 hour)` (sweep)
+ `rate(1 day)` (`{"mode": "retention"}`) + the authorized on-demand API
trigger (`{"mode": "on-demand"}`):

1. **guard-overlap** — DynamoDB conditional write on the fixed
   `sweep-run-lock` item (TTL 30 min); a concurrent run is a no-op (the
   on-demand trigger's 429 checks the same lock).
2. **read-tasks** — paged M2M reads of project-management `GET
   /projectTask?status=open` + `?status=inProgress`, client-side filtered for
   non-null `dueDate`.
3. **per-task** — **UTC day boundary (pinned)**: `task-due` matches when
   `today ≤ due_date ≤ today + sweepWindowDays` (inclusive both ends);
   `overdue` when `due_date < today`. Checkpoint point-lookup
   `(task_id, category, due_date)` — present → skip (plus stranded-pending
   recovery, above); absent → the **same** rule-evaluation/resolution/commit
   machinery as the event path with the deterministic synthetic source id
   `sweep:<taskId>:<category>:<dueDate>` — notification rows + checkpoint row
   + outbox rows in **one transaction per task**. The checkpoint is written
   **only when the task notified someone** — an owner assigned later gets
   notified on the next sweep. Restarts never re-notify; a **due-date change
   is a new key and re-opens notification** with no invalidation logic.
4. **finish** — release the lock; emit run metrics (`SweepDuration`,
   `SweepTasksNotified` — distinct tasks, not (task, rule) pairs).

A project-management outage fails the run; nothing is lost (checkpoints exist
only for committed tasks).

**Retention** (daily mode): bounded `DELETE ... LIMIT 1000` loops over
`notification`, `notification_delivery_attempt` and
`notification_unresolved_resolution` only (180 days,
`GALAXY_NOTIFICATION_RETENTION_DAYS`). **`deadline_sweep_checkpoint` is
excluded from age-based deletion entirely** (TM-3) — retired **solely** by
the closed-task freshness leg — so a 12-month order never re-notifies and a
future-window due-date checkpoint survives. The DynamoDB dedup marker
self-reclaims via its 7-day TTL.

## Email transport (ADR-0028)

`GALAXY_EMAIL_TRANSPORT` (`ses` | `capture`) — **fixed stack configuration,
never rule- or user-editable, so no SSRF surface** (rule data can never
influence an outbound destination):

- **`ses`** — SES v2 `SendEmail` through the consumer's execution role (no
  keys, no secret; verified sender `GALAXY_EMAIL_FROM_ADDRESS`).
- **`capture`** (dev/demo default) — HTTPS POST to
  `GALAXY_EMAIL_CAPTURE_URL/v1/emails` with the shared `X-Api-Key` from
  Secrets Manager (`GALAXY_EMAIL_CAPTURE_API_KEY_SECRET` →
  `galaxy/dev/email-capture-simulator/api-key`). The URL is validated
  **absolute-https at startup**. The simulator is
  [`simulators/email-capture/`](../../simulators/email-capture/README.md).

Both transports are **plain-text only** (no HTML path exists — event-derived
values can never inject markup) and **strip CR/LF** from the rendered subject
and the `to`/`from` addresses before send (header-injection defense, TM-5).
Retry/recovery semantics: bounded 3 in-invocation attempts → `failed` + last
error; **stranded-pending recovery** on the three stranding paths (above);
**audited operations resend** (`POST /notificationDelivery/{id}/resend` —
`kind: resend` attempt row with operator + time; a transport failure on
resend returns 200 with the record still `failed` + the new error recorded;
success → `sent` + a `NotificationStateChangeEvent`). There is **no email
queue** (§2.4 forbids retrying in two layers — the consumer's SQS redrive
already owns event-delivery retries).

## Read side (owner-scoped)

`GET /notification` returns the caller's own notifications newest first
(both channels; the in-app row carries the `emailDelivery` summary —
`state`/`lastError`/`updatedAt` — read from the in-app row's own delivery
mirror, RC-N1). `GET /notification/unreadCount` is the owner-keyed unread
aggregate. `POST /notification/{id}/read` is an **idempotent state set**: an
already-`read` row publishes no event and changes nothing; the transition
writes the `NotificationStateChangeEvent` outbox row in the same transaction.
Reading another user's notification is a 404 with no content — the scoping
holds by construction (the recipient is always the token subject).

## Events

**Consumed** (seven — six existing producers plus
`PlanItemAtRiskRaisedEvent`, whose producer ownership remains with
`add-four-date-model`; the service changes no contract — listener
registrations are component-scoped: `notifications-po`, `notifications-orch`,
`notifications-pm`):

| CloudEvents `type` | Purpose |
|---|---|
| `galaxy.product-ordering.ProductOrderCreateEvent` | PO-sent: order accepted from CPQ |
| `galaxy.product-ordering.ProductOrderStateChangeEvent` | PO-sent: accepting state changes |
| `galaxy.orchestration.PlanJeopardyRaisedEvent` | jeopardy |
| `galaxy.orchestration.PlanMilestoneReachedEvent` | milestone-reached |
| `galaxy.orchestration.PlanItemAtRiskRaisedEvent` | at-risk (enabled seed rule; producer owned by `add-four-date-model`) |
| `galaxy.project-management.MilestoneStateChangeEvent` | milestone-reached (state leg) |
| `galaxy.project-management.ProjectTaskStateChangeEvent` | sweep freshness leg only (retire closed tasks' checkpoints — never notifies) |

**Produced** (`contracts/asyncapi/notifications.yaml`):
`NotificationCreateEvent` (subject = notification id, one per recipient) and
`NotificationStateChangeEvent` (changed fields only — read transition,
delivery-outcome transition), via the transactional outbox
(`notification_outbox`, rows written in the **same DSQL transaction** as
every notification insert and state change) + the shared outbox sweeper
(`notification_outbox` joins the event-hub sweeper's `GALAXY_OUTBOX_TABLES`
registry). Envelope: `type = galaxy.notifications.<EventType>`,
`source = urn:galaxy:notifications`, extension `correlationid` populated;
`orderid` omitted (orderId travels in `data.event`). **Announced payloads
never carry email addresses** — the asyncapi `AnnouncedNotification` schema
has no email field (structural, not procedural).

## Async command entry (rule commands)

`notifications.command_consumer.handler` — queue
`notifications-rule-commands` + DLQ (`maxReceiveCount` 5), closed envelope
`{command, payload, idempotencyKey, correlationId, principal}` (the
project-management command-consumer pattern verbatim): the handler rebuilds
the acting context from `principal` and runs the **same** command handlers as
the REST router through the **shared** IdempotencyGateway and makes the
**same** Cedar decision (no shortcut). Permanent failures ack; transient
failures redeliver → DLQ. No response queue — the rule resource is the
observable result. The other commands are deliberately excluded with
rationale (mark-read is an idempotent state set; the sweep trigger's
idempotency is the checkpoint table + run lock).

## Listener registration (reconciled, not static)

Deploy-time CR `notifications.registration.lambda_handler` registers the
three **component-scoped** hub registrations (201 / 409 `AlreadyRegistered`
→ done; deterministic `Idempotency-Key` per consumerId; retire-superseded for
a legacy registration). At runtime, every rule write whose resulting
enabled-rule event-type set changed re-checks the registrations — a failed
reconcile is logged + metric'd and retried on the next rule write; it never
blocks or rolls back the commit. **Recorded limitation:** an event type from
a component **not** in the three registrations needs a deploy (new queue +
ESM cannot be created at runtime).

## MCP tool (scoped read)

The single tool **`list_my_notifications`** maps to `GET /notification`
(gateway-forwarded caller token; recipient = token subject) — inputs
`unread`, `category`, `orderId`, `offset`/`limit`. Scoping is **structural**:
a filter naming another user can only ever return the caller's rows. No
side-effecting operation is exposed (mark-read, rule management, resend and
sweep trigger stay behind human-authenticated, Cedar-authorized endpoints;
`/notification/unreadCount` is deliberately not a tool). **Status:** the
AgentCore Gateway baseline and the consuming agents (project-status,
`galaxy-copilot`) are **not built yet** — the gateway-target registration
(allowlist = exactly `GET /notification`) and the five eval cases carry to
roadmap #8 `add-agent-runtime-and-mcp-gateway` / #13
`add-project-status-agent` (design D9; board decision).

## Data model

Aurora DSQL, migrations `0001–0018` (`services/notifications/migrations/`,
one DDL statement per file, applied by `galaxy_common.db.migrate` at deploy):
`notification_rule` (unique `name`), `notification` (unique
`(source_event_id, recipient_user_id, channel)` = the authoritative dedup;
owner-keyed list/unread indexes; typed `task_due_date date`),
`notification_delivery_attempt` (resend rows require `operator_user_id` — DB
CHECK), `deadline_sweep_checkpoint` (unique `(task_id, category, due_date)` =
the once-per-due-date guarantee), `notification_unresolved_resolution`,
`notification_outbox` (statement-for-statement py-common `OUTBOX_DDL`,
parity-tested). DynamoDB: `galaxy-notifications-consumed-events` (PK
`event_id`, TTL 7 d) + `galaxy-notifications-run-lock`. All SQL parameterized;
OCC retry via `galaxy_common.db.transaction()` (jittered backoff ≤ 5 on
`40001`/`OC000`; UniqueViolation/FK violations non-retryable).

## Configuration (per-function env split)

The m-1254 lesson applied up front — every function names its own upstream
URLs; nothing relies on a sibling function's env.

| Variable | api | consumer | sweep | command-consumer | Purpose |
|---|---|---|---|---|---|
| `GALAXY_ENV` / DSQL wiring | ● | ● | ● | ● | platform standard (IAM auth, no passwords) |
| `GALAXY_AUTH_ISSUER` / `GALAXY_AUTH_JWKS_URL` / `GALAXY_AUTH_AUDIENCE` | ● | — | — | ● | JWT verification (command-consumer verifies the **envelope principal's** token) |
| `GALAXY_VP_POLICY_STORE_ID` | ● | — | — | ● | Cedar fail-closed decisions |
| `IDEMPOTENCY_TABLE_NAME` | ● | — | — | ● | shared `galaxy-idempotency` gateway (five verbs) |
| `GALAXY_M2M_CLIENT_ID` / `GALAXY_M2M_SECRET_ARN` | — | ● | ● | — | the notifications M2M identity (hub publish, upstream reads) |
| `GALAXY_HUB_PUBLISH_URL` | — | ● | ● | — | hub-boundary publish (ADR-0001) |
| `GALAXY_HUB_API_URL` | ● | — | — | — | listener reconcile (`GET/POST /tmf-api/event/v4/hub`) |
| `GALAXY_PRODUCT_ORDERING_API_URL` | — | ● | — | — | `projectPm` chain (order read; fixed — no SSRF) |
| `GALAXY_PROJECT_MANAGEMENT_API_URL` | — | — | ● | — | sweep task reads |
| `GALAXY_IDENTITY_ACCESS_API_URL` | — | ● | — | — | role holders, user emails, customerAssignment |
| `GALAXY_EMAIL_TRANSPORT` (`ses`\|`capture`) | — | ● | — | — | fixed stack config — never rule/user-editable |
| `GALAXY_EMAIL_CAPTURE_URL` | — | ● | — | — | required when transport=capture; validated absolute-https at startup |
| `GALAXY_EMAIL_CAPTURE_API_KEY_SECRET` | — | ● | — | — | Secrets Manager reference (TM-1); value never an env value |
| `GALAXY_EMAIL_FROM_ADDRESS` | — | ● | — | — | verified SES sender / capture sender identity |
| `GALAXY_APPSYNC_EVENTS_ENDPOINT` + `GALAXY_APPSYNC_EVENTS_API_KEY_SECRET` | — | ● | — | — | **both optional** — either absent ⇒ live publish is a no-op (D7) |
| `GALAXY_CONSUMED_EVENTS_TABLE` | — | ● | — | — | `galaxy-notifications-consumed-events` |
| `GALAXY_RUN_LOCK_TABLE` | ● | — | ● | — | `galaxy-notifications-run-lock` |
| `GALAXY_SWEEP_FUNCTION_NAME` | ● | — | — | — | the on-demand trigger's async-invoke target (the API role's only `lambda:InvokeFunction`) |
| `GALAXY_SWEEP_DEFAULT_WINDOW_DAYS` (default 3) | — | — | ● | — | fallback `task-due` window |
| `GALAXY_NOTIFICATION_RETENTION_DAYS` (default 180) | — | — | ● | — | retention mode window |

**Secrets** (Secrets Manager only — never env values, never logs, never
announced): `galaxy/dev/notifications/m2m-client-secret` (written by the
ComponentIdentities provisioner), `galaxy/dev/email-capture-simulator/api-key`
(read by the consumer when transport=capture, and by tests/demos reading the
capture inbox), `galaxy/dev/appsync/events-api-key` (optional, read-only).
SES needs **no** secret (execution role). No new SSM parameters.

## Run and test locally

From the repo root (installs every workspace member + the dev tooling):

```bash
uv sync --all-packages
```

From this directory:

```bash
uv run pytest -q                          # unit tests (no AWS: fakes + moto) — 252
uv run ruff check . && uv run ruff format --check .
uv run mypy --strict src
```

The contract suite (Schemathesis against `contracts/openapi/notifications.yaml`
+ the email-capture contract), the security suite (owner-scoping V-1/V-2/V-3,
V-7, Cedar fail-closed, the TM-2 crash-window regression, the TM-7
component-prefix check) and the real-AWS integration suite live at the repo
root:

```bash
uv run --with schemathesis pytest tests/contract/test_notifications_contract.py \
  tests/contract/test_notifications_email_capture_contract.py -q   # 57
uv run pytest tests/security/test_notifications_security.py -q     # 19
# real-AWS integration (deploy-gated — run AFTER the notifications deploy;
# needs the dev stack + credentials; reads secrets from Secrets Manager at run time):
GALAXY_RUN_CLOUD_TESTS=1 uv run pytest tests/integration/test_notifications_dev.py -q
```

The email-capture simulator's own suite: `simulators/email-capture` —
`uv run pytest -q` (22).

Deploy/teardown procedure: `docs/runbooks/deploy-dev.md` (§3q, §5).
Demo notes: `docs/demo/add-notification-service.md`.

## Forward seams (delivered, inert until their owners land)

- **UI screens** — the Studio/Portal bell + notification list, the admin
  rules screen and the operations worklist belong to the owning Studio/Portal
  changes. The pinned contract they build on (design › UI): generated client
  from `contracts/openapi/notifications.yaml`; **plain-text bodies — never
  `dangerouslySetInnerHTML`** (TM-5); `data-testid` hooks
  (`notification-bell`, `notification-badge-count`, `notification-item-<id>`,
  `notification-mark-read`, `rule-enabled-toggle-<id>`,
  `delivery-resend-<id>`); live updates via AppSync Events
  `/users/{userId}/notifications` — the **per-user subscription-side auth**
  (Cognito JWT authorizer enforcing token `sub` == path `userId`; the shared
  events API key is publish-side/Lambda only) is a **hard precondition** of
  the owning UI change (TM-6, board m-1628/m-1630).
- **MCP gateway registration + eval cases** — roadmap #8/#13 (above).
- **At-risk producer** — the `at-risk-placeholder` rule is seeded enabled on
  `PlanItemAtRiskRaisedEvent` (covered by the orchestration registration);
  `add-four-date-model` remains the event's producer (its event type must
  come from orchestration or project-management, or a new registration — the
  recorded listener limitation).

## Links

- Spec: [`specs/notifications`](../../openspec/changes/archive/2026-12-25-add-notification-service/specs/notifications/spec.md)
- Design (HLD + LLD): [`design.md`](../../openspec/changes/archive/2026-12-25-add-notification-service/design.md)
- API contract: [`contracts/openapi/notifications.yaml`](../../contracts/openapi/notifications.yaml)
- Event contract: [`contracts/asyncapi/notifications.yaml`](../../contracts/asyncapi/notifications.yaml)
- Simulator contract: [`contracts/openapi/simulators/email-capture.yaml`](../../contracts/openapi/simulators/email-capture.yaml)
- Threat model: [`factory/threat-model.md`](../../openspec/changes/archive/2026-12-25-add-notification-service/factory/threat-model.md)
- Runbook: [`docs/runbooks/deploy-dev.md`](../../docs/runbooks/deploy-dev.md)
- Demo: [`docs/demo/add-notification-service.md`](../../docs/demo/add-notification-service.md)
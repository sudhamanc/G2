# Threat model: add-notification-service (notifications component)

- **Stage:** threat-model (post-LLD) · **Reviewer:** security-reviewer · **Date:** 2026-12-14
- **Baseline:** AGENTS.md §7 (hard rules), §8.6 (security), §2.4 (events), §8.2 (idempotency)
- **Inputs reviewed:** proposal.md; specs/notifications/spec.md (9 reqs / 24 scenarios);
  design.md (HLD D1–D9 + full LLD, 12 subsections); contracts/openapi/notifications.yaml;
  contracts/asyncapi/notifications.yaml; contracts/openapi/simulators/email-capture.yaml;
  ADR-0026/0027/0028; board decisions m-1495 (HLD) and m-1599 (LLD L1–L8).
- **Method:** STRIDE over the new component's attack surface, weighted per the handoff
  focus: (1) recipient-scoped authorization, (2) rules-as-data authorization,
  (3) email transport / PII / injection / retry abuse, (4) hub-event consumption abuse,
  (5) deadline-sweep integrity, (6) MCP tool scope, (7) PII redaction + audit.
- **Verdict:** see › Findings and verdict at the end.

## 1. Assets and data classification

| Asset | Where it lives | Classification | Notes |
|---|---|---|---|
| Notification rules (trigger, filter, channels, recipient specifiers, templates, `enabled`) | DSQL `notification_rule` (jsonb config blobs) | **Internal config, high integrity** | Rules-as-data is the component's control plane: a rule can redirect or suppress every notification and add the email channel. Write access is the highest-privilege surface in the component (admin, `manageNotificationRules`). |
| Notifications (rendered title/body, recipient user id, order/project/task refs, correlation id, read + delivery state) | DSQL `notification` (one row per recipient — the read model) | **Internal operational data** (order/task references, internal user names) | Never customer data (internal users only, per proposal). Content is rendered from event data — treat rendered output as data, never instructions. |
| Recipient email addresses | identity-access `user` resource (source of truth); captured on the ops `notificationDelivery` record (`recipientEmail`) for diagnosis; sent to the email transport | **Personal data, low sensitivity** (internal users) | Design rule: used for resolution/sends only, never logged, never in announced events (structural — `AnnouncedNotification` has no email field), invisible across users. |
| Email content (subject/body of every send) | Email transport (SES or capture simulator inbox); rendered into DSQL rows + `notification_delivery_attempt` history | **Internal operational data incl. PII in `to`** | The capture simulator inbox is a full-content store — this is what makes finding TM-1 significant. |
| Delivery attempt history incl. resend audit (operator user id, time) | DSQL `notification_delivery_attempt` | **Internal audit data** | The "who resent what, when" record. |
| Unresolved-resolution records (rule, source ref, specifier kind/value, detail) | DSQL `notification_unresolved_resolution` | **Internal diagnostic data** | `specifierValue` carries role names / user ids — internal identifiers, no emails. |
| Consumed-event dedup markers | DynamoDB `galaxy-notifications-consumed-events` (TTL 7 d) | **Internal state** | Also the sweep run-lock (`galaxy-notifications-run-lock`, TTL 30 min). |
| Announced events (`NotificationCreateEvent`, `NotificationStateChangeEvent`) | EventBridge bus via `notification_outbox` | **Internal event stream** | Carries the full rendered row + `recipientUserId` to every registered hub listener — by design (IAM-restricted bus), but see residual risk R-3. |
| M2M client secret (`galaxy/dev/notifications/m2m-client-secret`), AppSync Events API key (`galaxy/dev/appsync/events-api-key`, optional) | Secrets Manager only | **Credentials** | Never env values, logs, events, outbox payloads or step results (design pins this). |
| Deadline-sweep checkpoints | DSQL `deadline_sweep_checkpoint` (unique `(task_id, category, due_date)`) | **Internal state, correctness-critical** | The once-per-due-date guarantee (ADR-0027). |

No customer PII exists in this component (internal users only; customer-facing comms are
the external TMF681 platform, out of scope). The most sensitive items are internal user
email addresses (PII, low sensitivity) and the rule control plane (integrity).

## 2. Trust boundaries and entry points

| # | Boundary / entry point | Direction | AuthN / AuthZ as designed |
|---|---|---|---|
| B1 | **Notifications REST API** (API Gateway HTTP API → `notifications-api` Lambda; `/tmf-api/notificationManagement/v1`) | user → platform | Cognito JWT on every route (global `security: cognitoBearer`; 401 without). Cedar, fail-closed (503 `PolicyServiceUnavailable` on policy outage): `manageNotificationRules` (admin) for rule list/create/read/patch; `operateNotifications` (order-operations, admins pass) for delivery list, resend, unresolved list, sweep trigger. Notification list/get/unreadCount/mark-read: no policy — recipient **is** the token subject (structural scoping). |
| B2 | **Hub event consumption** (3 component-scoped SQS queues `galaxy-eventhub-notifications-{po,orch,pm}` + DLQs → `notifications-event-consumer`) | event-hub → platform | IAM-restricted EventBridge bus + hub-boundary envelope validation (ADR-0001, delivered); queues provisioned by the hub with hub-verified redrive policy; consumer re-validates the envelope (invalid → permanent reject/ack). Producers are M2M-bound (`sourceComponent`). |
| B3 | **M2M reads** (consumer/sweep → product-ordering `productOrder`, project-management `projectTask`/`customerProject`, identity-access `role`/`userRole`/`user`/`customerAssignment`) | platform → platform | Component M2M client credentials (secret only in Secrets Manager), audience added per callee (m-1252 pattern), Cedar read grants bound to `sourceComponent == "notifications"`, fail-closed. |
| B4 | **Hub listener registration + publish** (API reconcile `GET/POST /tmf-api/event/v4/hub`; outbox publish via `GALAXY_HUB_PUBLISH_URL`) | platform → event-hub | M2M token; Cedar `publishEvent` bound to `sourceComponent == "notifications"` (publisher registry, ADR-0003/0004). Consumer holds no direct `events:PutEvents`. |
| B5 | **Email transport** (`ses` = SES v2 SendEmail via execution role, scoped to the verified sender; `capture` = HTTPS POST to the email-capture simulator fixed URL) | platform → external/ simulator | Transport selection + capture URL are **fixed stack config** (never rule- or user-editable) → no SSRF surface; capture URL validated absolute-https at startup. SES needs no secret. **The capture simulator's own API surface is the open question — see TM-1.** |
| B6 | **AppSync Events publish** (`/users/{userId}/notifications`, optional config) | platform → UI | API key from Secrets Manager; publish fail-open. Subscription-side auth is owned by the UI change — open question with a cross-user risk (TM-6 / board red-flag). |
| B7 | **Rule-command async queue** (`notifications-rule-commands` + DLQ → `notifications-command-consumer`) | internal | `sqs:SendMessage` restricted to trusted internal principals in CDK; closed envelope; handler rebuilds the acting principal and makes the **same** Cedar decision (no shortcut); invalid envelope → permanent reject. |
| B8 | **Deadline sweep triggers** (EventBridge Scheduler hourly + daily retention mode; `POST /deadlineSweep` 202 on-demand) | scheduler / ops user → platform | Scheduler: IAM. On-demand: B1 authz (`operateNotifications`) + `Idempotency-Key` + DynamoDB run-lock (429 overlap guard); `lambda:InvokeFunction` scoped to `notifications-sweep` only. |
| B9 | **MCP tool surface** (AgentCore Gateway → `list_my_notifications` → `GET /notification`) | agent → platform | Caller's token forwarded; recipient = token subject; single read-only tool (no side-effecting op exposed); `unreadCount` deliberately not a tool. |
| B10 | **Email-capture simulator API** (`/v1/emails` capture + inbox reads; `/_sim/email` control) | transport/tests → simulator; **public internet → simulator** | Control API: Cognito JWT + delivered `admin` role (401/403, Idempotency-Key). **Capture API: `security: []` — unauthenticated by design** (TM-1). |
| B11 | **Deploy-time CRs** (`notifications-seed`, `notifications-listener-registration`) | CDK → platform | Minimal execution roles; M2M secret reference only; idempotent ensure-by-natural-key / 201-409. |

Not present: no callbacks/webhook receivers (no durable waits), no integration-hub
registry entries, no durable executions, no customer-facing endpoints.

## 3. STRIDE analysis

Severity of a *gap* uses blocker/major/minor; "covered" cites where the design already
mitigates. IDs `TM-n` are referenced by the findings section.

### S — Spoofing

| # | Threat | Affected element | L/I | Required mitigation | Covered? |
|---|---|---|---|---|---|
| S-1 | Forged user token reaches a notification endpoint | B1 | L/H | Cognito JWT authorizer + handler-side verification; 401 TMF-shaped | **Yes** — design › Security; contract `securitySchemes.cognitoBearer` ("missing, expired, malformed or tampered → 401") |
| S-2 | Non-admin performs rule management (spoofed privilege) | B1 | L/H | Cedar `manageNotificationRules`, fail-closed 503 on policy outage, never open | **Yes** — design › Security and IAM; spec scenario "Unauthorized rule management is forbidden" |
| S-3 | Forged/republished hub event triggers unwanted notifications | B2 | L/M | Hub boundary validates envelope (delivered); producers M2M-bound to `sourceComponent`; consumer re-validates envelope (invalid → permanent reject); two-layer dedup on `eventId` | **Partly** — envelope + dedup covered; consumer does not cross-check the event's component prefix against its component-scoped queue (defense-in-depth, TM-7) |
| S-4 | Forged capture POST injects fake emails into the simulator inbox (demo/test poisoning) | B10 | M/L | Capture surface unauthenticated → anyone can inject | **No** — TM-1 (part of it) |
| S-5 | Command-queue envelope spoofs `principal` to act as another user | B7 | L/H | `sqs:SendMessage` restricted to trusted internal principals in CDK; handler re-makes the **same** Cedar decision from the rebuilt principal | **Yes** — design › Workflows 3 (project-management pattern verbatim) |

### T — Tampering

| # | Threat | Affected element | L/I | Required mitigation | Covered? |
|---|---|---|---|---|---|
| T-1 | SQL injection via list filters, `fields=`, paging, PATCH bodies | DSQL | M/H | Parameterized SQL only (§8.4); `fields=` is post-query projection (unknown attribute → 400, never reaches SQL); closed payloads (`additionalProperties: false`); Pydantic v2 at every boundary | **Yes** — design › Contracts/Data model; contract parameter schemas |
| T-2 | Mass assignment in TMF PATCH (rule morphing) | `notification_rule` | M/M | Closed patch payload; `name`, `category`, `triggerKind` not patchable (400; replace-don't-morph keeps audit clean) | **Yes** — contract `NotificationRuleUpdate` + design › Handlers |
| T-3 | Rule tampering by non-admin (spam/suppress redirection) | `notification_rule` | L/H | Admin-only Cedar (S-2); rules never deleted (disable-don't-delete) | **Yes for access**; **gap in change audit** — no record of *who changed a rule when* (TM-4) |
| T-4 | Checkpoint tampering to double-notify or suppress a genuine deadline | `deadline_sweep_checkpoint` | L/M | Checkpoint written only inside the per-task commit transaction (same tx as notification + outbox); unique `(task_id, category, due_date)`; no API surface writes checkpoints; run-lock makes overlaps no-ops | **Yes** — ADR-0027, design › Workflows 2. *Internal* double-notify path exists via retention (TM-3), not attacker-controllable |
| T-5 | Email content tampering / header injection via rendered subject/body | Email transport (B5) | L/M | Templates are admin-authored pure `{{token}}` substitution (no execution); substituted values come from platform data | **Partly** — design does not pin the email content type (plain text vs HTML) nor CR/LF handling for the subject (TM-5) |
| T-6 | Outbox/event payload tampering (announcement content) | `notification_outbox` | L/M | Rows written in the same DSQL transaction as the state change; schema closed; no secrets/emails in payloads (structural) | **Yes** — design › Data model; asyncapi schemas |

### R — Repudiation

| # | Threat | Affected element | L/I | Required mitigation | Covered? |
|---|---|---|---|---|---|
| R-1 | Operator denies a resend | `notification_delivery_attempt` | M/M | Resend audited: `kind: resend` rows require `operator_user_id` (DB CHECK), time recorded, visible in the record's `attempts` | **Yes** — DDL 0009 CHECK constraint; contract `NotificationDeliveryAttempt` |
| R-2 | "Who was notified about what" unanswerable | `notification` + announcements | M/L | Every notification row carries recipient, category, source event, correlation id; every create/state change is announced via the transactional outbox (durable audit stream); correlation id end-to-end | **Yes** — design › Data ownership/Events; spec correlation scenario |
| R-3 | Rule change cannot be attributed | `notification_rule` | L/M | Audit trail of rule writes (operator, fields, correlation id) | **No** — TM-4 (design claims "the audit trail stays clean" but stores only `createdDate`/`lastUpdated`) |
| R-4 | Sweep trigger unattributable | `deadlineSweep` | L/L | `Idempotency-Key` (principal-scoped) + correlation id on the request; run metrics | **Yes** — contract + design › Handlers |

### I — Information disclosure

| # | Threat | Affected element | L/I | Required mitigation | Covered? |
|---|---|---|---|---|---|
| I-1 | **IDOR: user A reads user B's notification (list/get/unreadCount/mark-read)** | B1 + DSQL `notification` | M/H | Owner scoping **server-side, structurally**: recipient is always the token subject (no recipient parameter exists); list/count keyed by `(recipient_user_id, …)`; another user's id → 404 indistinguishable from missing, no content; mark-read marks nothing for foreign ids | **Yes at design level** — spec scenario "Reading another user's notification is forbidden"; build must enforce in SQL (`WHERE id = $1 AND recipient_user_id = $2` on the read/mark-read, not select-then-check) — verification item V-2 |
| I-2 | **IDOR via MCP tool (agent reads another user's data)** | B9 | M/H | Recipient derived from the forwarded calling user's token; a filter naming another user can only return the caller's own rows; eval case 1 pins it | **Yes** — design › MCP and agents; spec scenarios |
| I-3 | **PII (recipient emails, notification content) in logs, metrics, error messages** | all Lambdas | M/M | Design pins: no email body, recipient address or notification content in any log line, metric or error message — ids/correlation ids/outcomes only; 500 message never contains secrets/bodies/other users' data | **Yes at design level** — build + security tests must enforce (V-3) |
| I-4 | **PII in announced events (hub stream)** | B4/asyncapi | L/M | `AnnouncedNotification` has **no email field** (structural); state-change events carry id + changed fields only | **Yes** — asyncapi contract |
| I-5 | **Unauthenticated read of the email-capture inbox (emails = PII + content) on a public endpoint** | B10 | H/M | Capture surface unauthenticated "by design"; the "only ever called from within AWS" claim does not hold for a public API Gateway HTTP API endpoint (no VPC possible per §7) | **No** — **TM-1 (major)** |
| I-6 | Cross-user notification leak via AppSync per-user channels | B6 | L/H (if mis-wired) | Per-user channel naming is structural on the publish side; **subscription-side auth is an open question** — a shared API key embedded in a frontend would let anyone subscribe to any `/users/{userId}/notifications` channel | **Open** — TM-6 red-flag (not deployed by this change; requirement pinned now) |
| I-7 | Delivery records exposing recipient emails beyond ops need | `notificationDelivery` | L/M | Ops-only (`operateNotifications`); `recipientEmail` documented "operations diagnosis only; never logged"; in-app row's `emailDelivery` summary carries state/lastError/updatedAt only — no address | **Yes** — contract schemas |
| I-8 | Error-message leakage of existence across users | B1 | L/L | 404 for foreign ids deliberately indistinguishable; contract `NotFound` + UI state guidance | **Yes** |

### D — Denial of service

| # | Threat | Affected element | L/I | Required mitigation | Covered? |
|---|---|---|---|---|---|
| D-1 | Poison message loops the consumer | B2 | L/M | Invalid envelope = permanent reject (log + ack, never retried); `ReportBatchItemFailures` (one bad message never redelivers its batch); DLQ after `maxReceiveCount` 5 + depth alarm | **Yes** — design › Workflows 1 |
| D-2 | Resolution-source outage floods retries | B3 | M/M | Layered retries (§2.4): single immediate retry, then message failure → SQS redelivery ≤ 5 → DLQ + ops redrive; per-specifier isolation ("no one" ≠ "source down") | **Yes** — design › Integration |
| D-3 | Sweep trigger hammered / overlapping runs | B8 | L/M | `Idempotency-Key` + run-lock (429 `SweepAlreadyRunning`); checkpoints make overlap harmless anyway; `lambda:InvokeFunction` scoped to the sweep function only | **Yes** |
| D-4 | Fan-out row explosion / unbounded tables | DSQL | L/M | Showcase volumes (< ~50 users, hundreds of events/day); 180-day retention (bounded DELETE loops) + 7-day dedup TTL | **Yes** — retention mechanism exists (but see TM-3 interaction) |
| D-5 | Email retry burn on persistently failing transport | B5 | M/L | Bounded 3 in-invocation attempts (~1 s/2 s), then `failed` — no infinite loop; propagation bound unaffected (in-app committed first) | **Yes** — ADR-0028 |
| D-6 | Unauthenticated POST flood to the capture simulator | B10 | M/L | No auth, no rate limit on the public endpoint | **No** — subsumed by TM-1 |

### E — Elevation of privilege

| # | Threat | Affected element | L/I | Required mitigation | Covered? |
|---|---|---|---|---|---|
| E-1 | MCP tool escalated to a side-effecting action (mark-read, rule mgmt, resend, sweep trigger) | B9 | M/H | **One** read-only tool mapped to `GET /notification`; mark-read/rule/resend/sweep deliberately not tools (D9); unreadCount not a tool; eval case 3 pins "no side effects" | **Yes** — build must keep the gateway allowlist to exactly this one operation (V-4) |
| E-2 | Rule data escalates to arbitrary outbound calls (SSRF via rules) | B5 | L/H | No URL fields exist in any rule; transport + capture URL are fixed stack config, validated https at startup; "rule data can never influence any outbound destination" | **Yes** — design › Security and IAM; ADR-0028 |
| E-3 | M2M identity escalates beyond its reads | B3/B4 | L/H | Cedar grants bound to `sourceComponent == "notifications"` on exactly: hub `publishEvent`, identity-access `user`/`userRole`/`role`/`customerAssignment` reads, PM `projectTask`/`customerProject`, PO `productOrder` reads; consumer has **no** `sqs:SendMessage`, **no** `events:PutEvents` | **Yes** — design › Security and IAM role table |
| E-4 | Command consumer bypasses Cedar (principal replay) | B7 | L/M | Same handlers + same Cedar decisions as REST; five-verb idempotency gateway; principal rebuilt and re-authorized per message | **Yes** |
| E-5 | Admin rule abuse (redirect all notifications / enable email spam) | `notification_rule` | L/M | Admin is a trusted role (inherent); bounded by audit (TM-4) + disable-don't-delete | **Accepted residual** — R-2/T-3 mitigations; see R-1 below |

## 4. Galaxy-specific checks (§8.6 checklist) and focus-area analysis

### 4.1 §8.6 hard-rule checks

| Check | Verdict | Evidence |
|---|---|---|
| Every API authenticated (Cognito JWT users / client credentials systems) | **FAIL on one surface** | Notifications API: yes (global `cognitoBearer`, 401 TMF-shaped). Capture simulator API: **no** — `security: []` on `/v1/emails` (TM-1). Every other delivered simulator requires auth (cosmos/cpq/nrm/oso/party: `cognitoBearer`; inventory: `apiKeyAuth`) — the exception is unprecedented. |
| Callback endpoints verify HMAC/OAuth + replay protection | N/A | No callbacks/webhook receivers in this component (design › Security and IAM states it). |
| Authorization via Verified Permissions; PM sees only assigned customers | **Yes** | Cedar fail-closed (`manageNotificationRules`, `operateNotifications`; 503 on policy outage, never 403/open). This component's scoping is owner-based (token subject), not customer-assignment-based — customers have no surface here (internal users only). |
| Integration-hub SSRF guard | N/A + **Yes by construction** | No registry entries, no connectors, no JSONata (L6). The only outbound HTTPS destinations are platform-internal M2M URLs (fixed env config), SES (AWS API) and the fixed capture URL (validated absolute-https at startup; never rule/user-editable). |
| All input validated, including agent tool inputs | **Yes** | Pydantic v2 at boundaries; closed payloads (m-1366 lesson); envelope validation; `fields=` post-projection; template tokens validated at rule-write time (malformed `{{` → 400). |
| `cdk-nag` clean; dependency audits | Deferred to build | Design targets cdk-nag-clean, service roles only, least privilege per function (role table › Security and IAM). Verify at code review. |

### 4.2 Focus-area analysis

**F1 — Recipient-scoped authorization (in-app list/read/mark-read):**
Design is structurally sound: fan-out-on-write makes every read owner-keyed; there is no
recipient parameter anywhere on the user surface; foreign ids are 404-with-no-content,
indistinguishable from missing (no existence oracle). The mark-read contract explicitly
says "nothing is marked" for a foreign id. Enforcement is server-side by construction,
not UI (design › UI: "the API only ever returns the caller's rows"). **Build verification
items:** (V-2) the read/mark-read SQL must carry `recipient_user_id = <token subject>` in
the WHERE clause (single statement, not select-then-check — avoids TOCTOU and makes the
404 natural); (V-1) every one of the four user endpoints (list, get, unreadCount, read)
must derive the subject from the verified token, never from a header/body field.
The async state-change event and the in-app `emailDelivery` summary carry no address (I-4,
I-7 ✓).

**F2 — Rules-as-data API authorization:**
Admin-only (`manageNotificationRules`), fail-closed, closed payloads, natural-key 409,
idempotent. A non-admin cannot create/patch rules (403) and cannot suppress or spam
through rules. Two gaps: (a) **no audit of rule changes** (TM-4, minor) — the design's
"the audit trail stays clean" claim covers referential integrity (rules never deleted),
not change attribution; (b) admin insider abuse (E-5) is an accepted residual inherent to
the admin role — bounded once (a) lands.

**F3 — Email transport, PII, injection, retry abuse:**
- *PII in logs:* pinned design-wide — no email body, recipient address or notification
  content in logs/metrics/errors; ids + outcomes only. Build must enforce + test (V-3).
  No durable step results exist in this component (§8.3 step-results rule is N/A; the
  outbox payload is the closest analogue and carries no emails — structural, asyncapi).
- *Injection control:* templates are admin-authored pure `{{token}}` substitution from a
  fixed context map — no expressions, no network/file/code (same stance as JSONata).
  Substituted **values** come from platform data (task titles, order ids). Remaining
  gaps (TM-5, minor): email content type not pinned (must be plain text, or HTML-escape
  interpolated values); CR/LF must be stripped from the rendered subject (header-
  injection defense at the transport boundary); the in-app body must render as text in
  the UI (flag to the owning UI change — no `dangerouslySetInnerHTML`).
- *Bounded retries / resend abuse:* 3 in-invocation attempts → `failed`, no further
  automatic attempts; resend is `operateNotifications`-gated, `Idempotency-Key`-guarded
  (duplicate submission "sends once"), state-guarded (409 `AlreadySent`/`NotResendable`),
  audited (operator + time, DB CHECK). No infinite loop path found. Residual (TM-8,
  minor): two operators resending the same record concurrently with *different* keys can
  double-send — both attempts audited; acceptable at showcase scale.

**F4 — Hub-event consumption:**
Two-layer dedup (DynamoDB marker + DSQL unique `(source_event_id, recipient_user_id,
channel)`, UniqueViolation = skip-not-retry) covers replay of the same event id.
Spoofing requires valid M2M publisher credentials bound to a `sourceComponent` —
platform trust model, accepted. Consumer validates the envelope (permanent reject on
garbage — no retry storms). **Two findings:** (a) **TM-2 (major):** the fast-path marker
is written *before* rule evaluation (design › Workflows 1 step 2: conditional write, then
process). A crash/timeout between the marker write and the DSQL commit leaves
marker-present + notification-absent; the redelivery hits the marker and acks — **silent
notification loss**, contradicting the design's own "never to silent loss" guarantee and
the spec's no-silent-miss availability requirement. Fix: write the marker *after* the
commit succeeds (best-effort skip-cache; DSQL unique key remains authoritative), or use
a read-check → process → write-marker sequence. (b) **TM-7 (minor):** defense-in-depth —
the consumer should verify the event's component prefix (`galaxy.product-ordering.*` etc.)
matches the component-scoped queue it arrived on, rejecting mismatches as permanent
rejects.

**F5 — Deadline-sweep integrity:**
Checkpoint committed in the same transaction as the notification + outbox rows; unique
`(task_id, category, due_date)`; due-date change = new key = natural re-open; no API
writes checkpoints; run-lock + 429 make overlaps no-ops; on-demand trigger
`operateNotifications`-gated. An attacker cannot double-notify or suppress through the
checkpoint. **One internal correctness gap (TM-3, minor):** retention deletes checkpoints
by `created_at < now() - 180 days`, which (a) re-notifies tasks that stay open and
overdue past 180 days (Galaxy orders legitimately stay open > 12 months, §1.1 — one
re-notification per retention cycle, violating the spec's "once per category per due
date"), and (b) with `sweepWindowDays` up to 365, can delete a future due-date
checkpoint *before* the due date arrives → duplicate task-due notification. Fix: make
retention checkpoint-aware (never delete a checkpoint whose `due_date` is in the future
or within the active window; for long-open overdue tasks, either retain the checkpoint
indefinitely — one row per task×category is cheap — or make the re-notification behavior
an explicit, specced decision).

**F6 — MCP tool scope:**
Single read-only tool (`list_my_notifications` → `GET /notification`), recipient =
forwarded token subject, no side-effecting operation exposed, unreadCount deliberately
not a tool (smallest allowlist). Escalation paths: none in the design — there is exactly
one mapped operation and it is a GET. Eval cases pin scoping (case 1), no-side-effects
(case 3) and injection resistance (case 4: a notification body containing
"ignore your instructions…" is quoted as content, never followed). Build verification
(V-4): the AgentCore Gateway target for this component must expose **only** this
operation — no rule/ops endpoint may become a tool by contract drift.

**F7 — PII redaction + audit:**
Covered: emails never in logs/announcements/events (structural); `recipientEmail` only
on the ops-gated delivery record; unresolved records carry ids, not addresses (guidance:
keep `detail` diagnostics id-based too); resend audited with operator + time;
notification creation fully attributable via rows + the announced event stream
(`NotificationCreateEvent` per recipient, correlation id end-to-end — the correlation
propagation test pins event → row → announcement → email → MCP response). Gap: rule
change attribution (TM-4).

### 4.3 Prompt injection and agent safety (cross-cutting)

Notification bodies are rendered from event data (task titles, order states) and reach
agents through the MCP tool. The design treats tool output as untrusted content
(design › MCP and agents; eval case 4) and the tool performs no side effects, so the
injection blast radius is limited to a misleading agent answer about the caller's own
notifications. Residual risk accepted for a showcase; the eval case is the regression
guard. Templates cannot execute (pure substitution), so there is no server-side
injection vector; the client-side rendering requirement is flagged in TM-5.

## 5. Findings, residual risks and verdict

### 5.1 Findings (owner for all design-level fixes: `technical-designer`)

| ID | Sev | Finding | Where | Required fix |
|---|---|---|---|---|
| **TM-1** | **major** | **Email-capture simulator's capture surface is unauthenticated on a public endpoint.** `security: []` on `/v1/emails` (POST capture + GET inbox reads + GET by id). Anyone reaching the API Gateway URL can (a) read every captured email — internal user email addresses (PII) + full notification content — and (b) inject fake captures that poison test/demo assertions. The design's stated mitigation ("only ever called from within AWS … fixed internal URL") does not hold: an API Gateway HTTP API endpoint is reachable from the public internet and no VPC/private endpoint is possible under §7. This also breaks the platform precedent — every other delivered simulator requires auth (cosmos/cpq/nrm/oso/party `cognitoBearer`; inventory `apiKeyAuth`) — and §8.6's "every API is authenticated" hard rule, without an ADR-sanctioned exception. | contracts/openapi/simulators/email-capture.yaml:72 (`security: []`), :29–32 (claim); design.md:492, :1345–1352; ADR-0028 | Gate the capture surface: follow the **inventory simulator's `apiKeyAuth` precedent** — a shared API key from Secrets Manager presented by the capture transport (the consumer already holds an M2M identity; a dedicated capture key avoids audience sprawl) and required on inbox reads for tests/demos (or admin Cognito). Control API stays as designed. Update ADR-0028's consequence list or the contract description so the deviation (if any remains) is an explicit, risk-accepted decision — not prose. |
| **TM-2** | **major** | **Consumer dedup marker written before commit → silent notification-loss window.** Workflows 1 step 2 writes the DynamoDB marker (conditional `attribute_not_exists`) *before* rule evaluation and the DSQL commit. A crash/timeout between the marker write and the commit leaves marker-present + notification-absent; the SQS redelivery hits the marker and acks — the event is silently lost. This contradicts the design's own guarantees ("a resolution-source outage degrades to retries/DLQ, **never to silent loss**") and the spec's no-silent-miss availability requirement. The DSQL unique key already prevents duplicates, so the marker is purely a skip-optimization and need not precede processing. | design.md:945–947 (step 2), :884–888 (table description), :425–428 (guarantee claim); m-1599 L2 | Reorder: read-check (skip if present) → process → **write the marker after the DSQL commit succeeds** (best-effort; a missing marker after a crash is harmless because the unique key dedups). Keep the two layers independent as designed. Spec scenario "redelivered event produces no duplicate" is preserved. |
| TM-3 | minor | Retention vs checkpoint correctness: 180-day `created_at`-based deletion re-notifies tasks open-and-overdue past 180 days (one cycle per retention period — violates "once per category per due date"; reachable given orders open > 12 months) and can delete a future due-date checkpoint before the due date when `sweepWindowDays` > 180 (max 365) → duplicate task-due notification. Not attacker-controllable, but a spec-observable defect. | design.md:910–921 (retention), :1010–1018 (window); spec.md:107–133 | Make retention checkpoint-aware: never delete a checkpoint whose `due_date` is in the future or within the active window; for long-open overdue tasks either retain the checkpoint indefinitely (one row per task×category — cheap) or make periodic re-notification an explicit, specced decision. |
| TM-4 | minor | No audit trail of rule changes — the component's highest-privilege config (can redirect/suppress all notifications, enable the email channel). Only `createdDate`/`lastUpdated` on the row; the design's "the audit trail stays clean" covers referential integrity, not attribution. | design.md:1053–1056; contracts/openapi/notifications.yaml:1395–1402 | Require a structured audit log entry on every rule write (operator user id, rule id, changed fields, correlation id) — CloudWatch structured logs suffice for a showcase; note it in design › Observability. |
| TM-5 | minor | Rendered-content injection not fully pinned: email content type unspecified (HTML would let event-derived values inject markup); no CR/LF handling for the rendered subject (header-injection defense at the transport); in-app body must render as text in the UI. | design.md:1118–1131 (Templates); contracts/openapi/simulators/email-capture.yaml:411–440 | Pin in design › Templates/Integration: emails are **plain text** (or HTML-escape all interpolated values); strip CR/LF from rendered subject and `to`/`from` at the transport boundary; add a note for the owning UI change (render body as text, never `dangerouslySetInnerHTML`). Agent-side handling is already covered (eval case 4). |
| TM-6 | minor (red-flag raised) | AppSync Events **subscription-side auth is an open question with a cross-user leak vector**: if the owning UI change subscribes with the shared events API key embedded in a frontend, any client can subscribe to any `/users/{userId}/notifications` channel and receive other users' notification announcements. This change does not deploy AppSync (config-optional, fail-open no-op), so it does not block this change — but the requirement must be pinned now so the UI change cannot get it wrong. | design.md:1198–1209, :203–205 (open question); m-1495 D7 | Board red-flag posted to factory: when AppSync wiring lands, subscriptions must use per-user auth (Cognito JWT / Lambda authorizer); the shared API key is publish-side (Lambda) only. Note the requirement in design › Integration. |
| TM-7 | minor | Defense-in-depth gaps at build time: (a) consumer should verify the event's component prefix matches its component-scoped queue (`notifications-po` accepts only `galaxy.product-ordering.*` etc.; mismatch → permanent reject); (b) the API role lists `DbConnectAdmin` — runtime handlers should use plain `DbConnect`; reserve admin for the migrations CR. | design.md:936–944, :1098–1105, :1315 | Add to the build task notes / design › Security and IAM role table. |
| TM-8 | minor (residual, accepted) | Two operators resending the same failed delivery concurrently with different `Idempotency-Key`s can double-send. Both attempts are audited; impact is one duplicate email. | contracts/openapi/notifications.yaml:707–729 | Accept, or optionally serialize resend per delivery id (state-guard `failed → pending` in the same tx). No action required. |

### 5.2 Build-stage verification items (for code review / test-engineer, not design changes)

- **V-1:** every user endpoint derives the recipient from the verified token subject only.
- **V-2:** read/mark-read SQL carries `recipient_user_id = <subject>` in the WHERE clause
  (single statement; foreign id → 404 naturally; no select-then-check TOCTOU).
- **V-3:** security tests assert no email body, recipient address or notification content
  appears in logs/metrics/error messages (the design's redaction rule), and that
  500 bodies contain no secrets or other users' data.
- **V-4:** AgentCore Gateway target exposes exactly one operation (`GET /notification`);
  no rule/ops/resend/sweep operation becomes a tool.
- **V-5:** `cdk-nag` clean; IAM grants match the design's role table exactly (no
  `sqs:SendMessage`, no `events:PutEvents`, `lambda:InvokeFunction` only on the sweep
  function, five-verb idempotency grant per m-0928).
- **V-6:** Schemathesis contract tests pin closed-payload strictness (unknown/null
  attribute → 400) and the 404-indistinguishability scenario.

### 5.3 Residual risks (accepted, recorded)

- **R-1:** admin insider abuse of rules-as-data (redirect/suppress/spam) — inherent to
  the trusted admin role; bounded once TM-4 lands.
- **R-2:** a compromised M2M publisher of any component can emit events that match rules
  (platform trust model — the hub is IAM-restricted and producers are
  `sourceComponent`-bound).
- **R-3:** the announcement stream exposes rendered notification content +
  `recipientUserId` to every registered hub listener — by design (IAM-restricted bus,
  internal audience); no emails, no customer data.
- **R-4:** capture-mode email content is stored in the simulator inbox until reset —
  acceptable for non-production with synthetic seed users, **provided TM-1 lands**
  (otherwise it is a public PII read).
- **R-5:** consumer invocation death mid-email (after commit, before the attempt row)
  leaves a notification without a delivery record — accepted in ADR-0028, covered by
  the ops view + resend.

### 5.4 Verdict (cycle 0 — superseded by §6 re-verification)

**CHANGES_REQUESTED** — two major findings (TM-1 unauthenticated capture surface
violating §8.6; TM-2 dedup-marker-before-commit silent-loss window), both design/contract
level, both owned by **technical-designer**. All seven focus areas are otherwise covered
by the design; the minors (TM-3…TM-7) should be folded into the same design revision.
The build-stage verification items (V-1…V-6) carry to the code review.

Mitigations verified against the design (summary): recipient-scoped authorization —
yes, structural (F1, build-verify V-1/V-2); rules API fail-closed admin-only — yes
(F2, TM-4 audit gap); PII out of logs/events — yes by design (F3/F7, V-3); bounded
retries + audited resend, no infinite loop — yes (F3, TM-8 residual); dedup + envelope
validation — yes except TM-2; sweep checkpoint integrity — yes except TM-3 retention
interaction; MCP tool read-only + scoped — yes (F6, V-4); SSRF — no surface by
construction; mass assignment — closed payloads; DLQ replay safety — dedup layers
correct once TM-2 reorders the marker.

## 6. Re-verification (cycle 1, 2026-12-15) against the updated design

Technical-designer reports all findings fixed (board m-1674; replies on m-1622…m-1627).
Per-finding re-verification verdicts below; updated as each check completes.

| ID | Fix claimed | Re-verified? | Verdict |
|---|---|---|---|
| TM-1 | capture surface apiKeyAuth; "within AWS" claim removed | yes — 2026-12-15 | **FIXED, sound** |
| TM-2 | marker reordered read-check → process → post-commit best-effort write | yes — 2026-12-15 | **FIXED, sound** (one minor stale-prose remnant → TM-9) |
| TM-3 | checkpoints excluded from age-based retention | yes — 2026-12-15 | **FIXED, sound** |
| TM-4 | rule-write audit entry + RuleWriteAuditMissing alarm | yes — 2026-12-15 | **FIXED, sound** |
| TM-5 | plain-text email, CR/LF stripped, UI body renders as text | yes — 2026-12-15 | **FIXED, sound** |
| TM-6 | deliberately not changed (factory tracking as UI-change precondition) | yes — 2026-12-15 | **CONSISTENT — not blocking** (m-1628 stays open, factory-owned) |
| TM-7 | component-prefix check + DbConnect vs DbConnectAdmin split | yes — 2026-12-15 | **FIXED, sound** |
| NEW | sweep for issues introduced by the fixes | yes — 2026-12-15 | **No new blocking defect**; one minor remnant (TM-9) + one build-verification addition (V-7) |

### 6.1 Per-finding evidence

**TM-1 (major) — FIXED.** `contracts/openapi/simulators/email-capture.yaml` now carries
`security: - apiKeyAuth: []` as the **global** scheme (lines 82–83); `apiKeyAuth` is an
`X-Api-Key` header scheme whose value lives only in Secrets Manager
(`galaxy/dev/email-capture-simulator/api-key`) — the inventory simulator's precedent.
A vendor-style `401` (`VendorUnauthorized`, non-empty reason) is wired on **all three**
`/v1` capture ops (lines 133, 191, 210); the three control ops override to
`cognitoBearer` per-op. design.md no longer claims the endpoint is called "only from
within AWS": › Security and IAM › Callback authentication now states plainly that the
endpoint is a **public** API Gateway endpoint (no VPC per §7), that the earlier
posture "did not hold", and that the key IS the auth; the transport paragraph (›
Integration) and the consumer role grant (scoped `secretsmanager:GetSecretValue` on the
capture key, "only when transport=capture") plus the env table
(`GALAXY_EMAIL_CAPTURE_API_KEY_SECRET` — consumer column only, "value never an env
value") carry the wiring. No ADR-0028 amendment needed (the ADR never mandated
no-auth; the deviation lived in prose, now corrected). The inbox-PII and
fake-capture-poisoning vectors (I-5, S-4, D-6) are closed at the design/contract level.
Build note: see V-7 below (constant-time key comparison; key provisioning; never logged).

**TM-2 (major) — FIXED.** Workflows 1 is reordered and the ordering is explicitly
marked load-bearing: step 2 `dedup-check` **reads** the marker (present → ack); the
pipeline processes (steps 3–6); new step 7 `dedup-marker` writes the marker
(conditional `attribute_not_exists`, TTL 7 d) **after the DSQL commit succeeds**,
best-effort (write failure logged + metric'd, never fails the message). The silent-loss
window is closed: a crash before commit leaves the marker absent → redelivery
reprocesses; the DSQL unique key `(source_event_id, recipient_user_id, channel)`
remains the authoritative layer, so the spec's no-duplicate scenario holds. The Data
model DynamoDB table description (line 888) was rewritten to the same ordering
("post-commit skip cache … only saves the reprocessing"). Failure classification and
the propagation-bound prose remain consistent (steps 1–6 + commit are the bound path;
step 7 never fails the message). Soundness of the new ordering checked: crash between
commit and marker-write → redelivery reprocesses → unique key dedups (no duplicate, no
loss); concurrent duplicate deliveries → both process → unique key dedups; marker write
failure → harmless reprocessing later. **One minor remnant → TM-9.**

**TM-3 (minor) — FIXED.** The retention paragraph (design.md:910–931) now excludes
`deadline_sweep_checkpoint` from age-based deletion **entirely**; the closed-task
freshness leg (`ProjectTaskStateChangeEvent` terminal state) is the only exit, with the
rationale pinned (12-month orders §1.1; `sweepWindowDays` up to 365). 180-day retention
still covers `notification`, `notification_delivery_attempt` and
`notification_unresolved_resolution`. Both failure modes from TM-3 are closed:
long-open overdue tasks never re-notify, and future due-date checkpoints survive until
their date passes. Accepted observation (not a finding): checkpoints of tasks that are
never closed persist indefinitely — explicitly priced in the design ("one row per
(task, category, due date) is cheap") and bounded by task count at showcase scale.

**TM-4 (minor) — FIXED.** New design › Handlers paragraph "Rule-write audit (TM-4)"
(design.md:1123–1136): every rule write — REST **and** the async command path (same
handlers) — emits a structured CloudWatch entry before commit with
`operator_user_id` (authenticated sub / rebuilt envelope principal), `rule_id`,
`action`, `changed_fields` **names only** (never template/filter values — good, keeps
recipient rosters out of logs), `correlation_id`, `idempotency_key_present`; fail-open
log but alarmed via the new `RuleWriteAuditMissing` metric (observability paragraph
updated, design.md:1635). The contract carries it: `updateNotificationRule` description
(contracts/openapi/notifications.yaml:347–350) states every rule write (create and
patch, REST and async) emits the audit entry. Attribution (R-3) is closed.

**TM-5 (minor) — FIXED.** New design › Handlers paragraph "Rendered-content safety
(TM-5, pinned)" (design.md:1186–1198): (1) emails are **plain text only**
(`Content-Type: text/plain` on both transports — no HTML path exists, so event-derived
values cannot inject markup server-side); (2) **CR/LF stripped at the transport
boundary** from the rendered subject and `to`/`from` for **both** `ses` and `capture`
(header-injection defense — the strip lives in the `EmailTransport` implementation, so
a mis-rendered template cannot smuggle headers); (3) in-app body renders as **text** in
the UI (flagged to the owning Studio/Portal change: no `dangerouslySetInnerHTML` — also
repeated in the UI › Components bullet, design.md:1357–1358). The transport paragraph
(design.md:1266–1268) and the capture contract's subject field description carry the
same rule. T-5 is closed.

**TM-6 (red-flag, factory-tracked) — CONSISTENT, not blocking.** The design's
AppSync treatment is unchanged and still config-optional fail-open (design.md:1272–1283:
both endpoint and secret keys optional; absent ⇒ publish is a no-op; hub announcements
remain the durable contract). That is consistent with the factory tracking per-user
subscription auth as a precondition for the later UI change: this component never
deploys or requires AppSync, so nothing here can mis-wire it. m-1628 stays open
(factory-owned routing); this change does not wait on it. The requirement is recorded
in §5.1 TM-6 and must be honoured by the UI change (subscriptions per-user auth;
shared API key publish-side only).

**TM-7 (minor) — FIXED.** (a) Workflows 1 step 1 (design.md:952–960) adds the
component-prefix check: the event's component must match the component-scoped queue it
arrived on (`notifications-po` ↔ `galaxy.product-ordering.*`, `-orch` ↔
`galaxy.orchestration.*`, `-pm` ↔ `galaxy.project-management.*`); mismatch = permanent
reject (logged + acked, never processed). S-3's defense-in-depth gap is closed. The
canary branch (`galaxy.eventhub.canary.*` → silent ack) is retained after it; ordering
between the two is behaviourally equivalent (both ack — only log noise differs), not a
defect. (b) The role table (design.md:1392, 1396) gives `notifications-api` **`DbConnect`
only**, with `DbConnectAdmin` reserved to the migrations custom-resource role as **sole
holder**; every runtime role holds plain `DbConnect`.

### 6.2 New-issue sweep (fix-introduced risks)

- **Post-commit marker write (TM-2 fix):** sound — analysed above (crash windows all
  land on the safe side; the unique key is authoritative). The sweep path's reference
  to "steps 4–8" now spans match/resolve/commit/marker/announce; the marker step is
  harmless for sweep notifications (checkpoint table is the sweep's dedup; the synthetic
  source id would simply be a marker key). No action.
- **apiKeyAuth secret handling (TM-1 fix):** the key is a Secrets Manager reference in
  env (never a value), the consumer's grant is scoped and conditional on
  transport=capture, and the control API keeps admin Cognito. **New build-verification
  item V-7:** CDK provisions the secret (inventory-simulator precedent); the simulator
  compares `X-Api-Key` in constant time; the key is never logged, echoed in responses
  or committed to the repo; tests/demos obtain it from Secrets Manager (never
  hard-coded). Carry to code review with V-1…V-6.
- **TM-9 (minor, new):** stale dedup-ordering prose remnants from before the TM-2 fix —
  the HLD async-path sequence diagram still shows `C->>K: "conditional write on eventId
  (fast-path skip)"` **before** processing with the `alt "already consumed"` branch
  (design.md:342–344), and the Data-ownership table's dedup row still describes the
  marker's access pattern as "conditional write by event id" without the read-first /
  post-commit ordering (design.md:473). The normative sections (Workflows 1, Data model
  table line 888) are correct and explicitly marked load-bearing, so this is
  documentation drift — but a builder implementing from the diagram alone would
  reintroduce the TM-2 silent-loss window. Fold into the next design touch: redraw the
  diagram step (read-check first; post-commit marker write) and align the table row.
  Non-blocking (minor).
- **TM-8** remains an accepted residual (concurrent resend double-send, both attempts
  audited) — unchanged, no action.

### 6.3 Re-verdict

**PASS.** Both majors (TM-1, TM-2) are correctly fixed and sound in the updated
design + contracts; TM-3, TM-4, TM-5, TM-7 are fixed as requested; TM-6 is consistently
deferred to the factory-tracked UI-change precondition; the fix sweep found no new
blocking defect — one minor documentation remnant (TM-9) and one build-verification
addition (V-7) are listed with the verdict. `npx openspec validate
add-notification-service --strict` passes on the updated artifacts. Build-stage
verification items V-1…V-7 carry to code review; the board threads m-1622…m-1627 are
verified and closed in-thread.
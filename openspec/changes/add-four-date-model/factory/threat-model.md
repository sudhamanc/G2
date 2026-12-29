# Threat model: add-four-date-model

| Item | Value |
|---|---|
| Change | `add-four-date-model` |
| Stage | `threat-model` (after detailed design) |
| Author | `security-reviewer` |
| Run | `ea232e14-e1e5-4767-a994-35d5ae747c32` (attempt 1) |
| Date | 2026-12-26 |
| Inputs | `proposal.md`, `design.md` (HLD + LLD), `specs/{orchestration,project-management,product-ordering}/spec.md`, `contracts/openapi/{product-ordering,orchestration,project-management}.yaml`, `contracts/asyncapi/{product-ordering,orchestration,project-management}.yaml`, `docs/adr/0034..0038`, delivered code in `services/{orchestration,project-management,product-ordering}`, `services/event-hub`, `packages/py-common`, `infra/lib/{identity,project-management}-stack.ts` |
| Verdict | **PASS** — every required mitigation is present in the design (four minor advisories, see §9) |

**Method.** Read the design and the six contracts; verified each mitigation the design claims against the delivered baseline code and contracts it builds on (file:line references throughout). No code is changed by this change at this stage; mitigations marked "covered" are checked as *specified*, and the code-stage checklist (§8) names what the implementation review must confirm.

**Scale.** Likelihood: Low / Medium / High given the showcase deployment (Cognito users with four roles, internal M2M clients, no anonymous surface except API authentication). Impact: Low (noise, local confusion) / Medium (a customer's dates corrupted, cross-customer disclosure) / High (cross-tenant write, privilege escalation, audit loss).

---

## 1. Assets and data classification

| Asset | Where it lives | Classification | Notes for this change |
|---|---|---|---|
| Product order dates (`requestedCompletionDate`, `expectedCompletionDate`/FOC, `creationDate`) | `product-ordering` DSQL (`product_order`) | Customer-confidential (business dates tied to a customer order) | `expected_completion_date` is new; `creationDate` is the acceptance anchor |
| Plan-item four dates, SLA basis + source, derived status, at-risk/overdue, jeopardy sources | `orchestration` DSQL (`orchestration_plan_item`, `orchestration_plan`) | Customer-confidential; read via TMF701 | New typed columns; reads are projections |
| Project dates, SLA basis, derived status, forecast override (date, **reason**, actor, time) | `project-management` DSQL (`project_order`, `project_order_item`, `project_milestone`, `project_site`) | Customer-confidential; override reason is untrusted free text (may contain PII) | New typed columns; override reason is the only new free-text store |
| Audit records (order `update` with old/new FOC; override `set`/`clear` with reason, actor, target) | each component's audit table | Audit/forensic, customer-confidential | Reuses delivered `project_audit_record` entity types; no CHECK change |
| Identity and roles (`orderOperations`, `customerProjectManager`, `admin`), assignments (PM↔customer) | Cognito, `identity-access` policy store (Verified Permissions) | Security-sensitive | New Cedar action `setProductOrderCommitmentDate` + grant |
| Scheduling defaults (`defaultLeadTimeDays`, `atRiskWindowDays`) | SSM `/galaxy/<env>/platform/scheduling-defaults` | Configuration, non-secret | New parameter; bounds 1..365 / 0..365 |
| Model API keys / M2M secrets | AWS Secrets Manager (`GALAXY_M2M_SECRET_NAME`, etc.) | Secret | **No new secret in this change**; read at runtime only |
| Event envelopes and payloads (`ProductOrderAttributeValueChangeEvent`, `PlanItemDateChangeEvent`, `PlanItemAtRisk*`, `PlanJeopardy*`, `SiteStateChangeEvent`, `MilestoneStateChangeEvent`) | EventBridge bus, per-consumer SQS + DLQ, outbox tables | Customer-confidential identifiers and dates | Verified: no override reason and no secrets in any event body (see §6) |
| Durable execution step results (`complete-item`) | Lambda Durable Functions execution state | Customer-confidential (actual date) | No secret/PII added (AGENTS.md §8.3) |

Nothing in this change adds a new secret, a new credential, a new PII category or a new external system. Data classification is unchanged from the delivered baseline; the only new free-text field is the PM override reason (bounded, untrusted).

---

## 2. Entry points and trust boundaries

| # | Boundary / entry point | Surface | Authentication | Authorization | Status in this change |
|---|---|---|---|---|---|
| B1 | Callers → API Gateway HTTP API → component routers | `PATCH /productOrder/{id}` (product-ordering); orchestration `GET /processFlow*`, `/job` reads; project-management `GET /milestone*`, `/projectSite*`, `PUT`/`DELETE /milestone/{id}/forecastOverride`, `PUT`/`DELETE /siteService/{id}/forecastOverride` | Cognito JWT, verified handler-side in `tmf_handler` before dispatch (RS256 + cached JWKS) → 401 | Verified Permissions, fail closed (deny → 403, policy outage → 503) | **Modified**: PATCH gains `expectedCompletionDate` + field-scoped Cedar action; four new override routes; reads gain derived fields |
| B2 | Event hub publish boundary (`POST` publish) | Component → EventBridge custom bus | Component M2M client credentials | Cedar publish binding pinned to the claimed `sourceComponent` (`services/event-hub/src/event_hub/publish.py:293`); `assert_no_secrets` on every envelope (`:203`) | **Modified**: product-ordering publishes one new event type; orchestration publishes three new types; project-management publishes `SiteStateChangeEvent` and an expanded milestone payload |
| B3 | EventBridge bus → SQS → consumers (IAM-only boundary; consumers run no JWT/Cedar) | `orchestration-po` (+existing queues), project-management `galaxy-eventhub-project-management` (existing) and **new** `galaxy-eventhub-project-management-orch` + DLQ | Queue policy (EventBridge `sqs:SendMessage`, `aws:SourceAccount`, TLS-only deny) — `infra/lib/project-management-stack.ts:745-770` | Coordinator validates queue-component=source, type∈`KNOWN_EVENT_SOURCES`, `eventId` present, fail closed (`services/orchestration/src/orchestration/coordinator.py:203-245`, `:88-96`); PM consumer validates source + known type set on the new branch | **Modified**: new event type on `orchestration-po`; new PM registration (`component=orchestration`) + queue + DLQ + ESM; new consumer branch |
| B4 | Outbound calls: product-ordering read (M2M), SSM `GetParameter`, Verified Permissions `IsAuthorized`, hub publish | orchestration coordinator/sweeper, project-management API/consumer/evaluator | M2M client credentials (existing secret); execution role IAM | `ssm:GetParameter` exact ARN; hub publish binding | **Modified**: orchestration sweeper reads the order for reconciliation; coordinator and PM consumer read the order on the date-change trigger; new evaluator publishes to the hub and reads SSM |
| B5 | Background jobs: orchestration sweeper (5-min schedule, existing), project-management evaluator (**new** 5-min schedule), durable execution `complete-item` step, outbox sweeper | EventBridge Scheduler → Lambda (IAM invoke only); no HTTP route, event payload ignored | Schedule is the boundary; no Cedar step | Least-privilege execution roles (DSQL connect, secret read, scoped SSM, hub publish; no VP/SQS/idempotency table on the evaluator) | **Modified**: sweeper gains reconciliation + derived-date pass; new evaluator; `complete-item` step writes actual date and events |
| B6 | Callbacks / webhooks (`POST /callbacks/{systemId}`, hub HTTP listeners) | integration-hub callback receiver, TMF688 `/hub` | HMAC (`X-Galaxy-Signature`, 5-min replay window) or OAuth bearer; hub registration | Delivered; not touched | **No change** — no new callback endpoint, no new HMAC/OAuth surface; hub still rejects `https:` callbacks (`services/event-hub/src/event_hub/provisioning.py:181-186`), so the new registration uses only `sqs:<consumerId>` |
| B7 | Configuration: SSM parameter `/galaxy/<env>/platform/scheduling-defaults` | Seeded create-once by a custom resource; read by coordinator/sweeper/evaluator/PM API/PM consumer | Execution role IAM for read; operator IAM for write | Scoped `GetParameter` on the exact ARN; validated bounds; invalid/missing → shipped defaults | **New** |
| B8 | Deploy-time: Cedar schema/policy (identity-access), hub registration CR, migrations, new queue/DLQ/ESM/schedule | CDK deploy | Deploy pipeline | Policy text reviewed and tested; `cdk-nag` clean | **Modified** |
| B9 | AI tools / MCP / agents / UIs | None | — | — | **No change**: no agent, gateway, model profile or UI route in this change. The new fields (including the free-text override reason) become readable by future agent tools and the portal; see forward constraints in §5 and advisory A-3 |

No other network exposure is added: no new API route beyond the four override commands on the existing project-management HTTP API, no function URL, no public bucket, no VPC.

---

## 3. Attacker capabilities and abuse goals

| Attacker | Capability | Abuse goals in scope |
|---|---|---|
| A1 — Assigned PM (customer X) | Valid Cognito token with `customerProjectManager`; reads/writes only assigned customers (Verified Permissions) | Read another customer's project/milestone dates or reasons; override another customer's forecast; read orchestration plan data; inject derived values via payload; inject text into the override `reason` |
| A2 — Unassigned PM | Valid token, no customer assignment | Override / read a target that is not assigned; probe existence of milestone/site-service ids |
| A3 — Internal role without orderOperations/admin (e.g. catalogManager, integrationEngineer) | Valid token | Set/extend the FOC to conceal slippage; patch other order fields; read orchestration plans |
| A4 — orderOperations user (legitimate FOC setter) | Valid token with `orderOperations`, no `manageProductOrder` | Write other order fields via a mixed patch; change `requestedCompletionDate`; set derived/actual/forecast dates; backdate/retroactively edit; bypass the Cedar decision with a malformed body |
| A5 — Unauthenticated / expired-token caller | Network access, no valid token | Any write or read; learn order existence |
| A6 — Compromised or misconfigured component M2M client | Publish binding for its own source component | Forge another component's event type; publish a malformed/poison event; replay an event; vary payload identifiers to touch another order's rows |
| A7 — Operator with `ssm:PutParameter` (or stolen AWS credentials) | AWS SSM write | Tamper with lead time/at-risk window to game SLA/at-risk/notification output |
| A8 — Poison-message injector (requires queue IAM) | Enqueue arbitrary SQS message bodies | Malformed envelope, unknown type/source, huge or hostile field values, duplicate delivery |
| A9 — Replay attacker | Replay captured HTTP requests / redelivered SQS messages | Duplicate side effects, double events, stale projection |
| A10 — Future agent-mediated user (out of scope here) | Prompt content ingested by a future agent tool | Prompt injection via the free-text override reason or document text — **no agent in this change**; recorded as a forward constraint |

---

## 4. STRIDE analysis

`Covered` is `Yes` when the design specifies the mitigation (with the location), `Partial` when a residual risk remains and is advisory (§9), `No` for a missing required mitigation (none found).

### 4.1 Spoofing

| ID | Threat | Affected element | L / I | Required mitigation | Covered |
|---|---|---|---|---|---|
| S-1 | A component publishes a forged `galaxy.product-ordering.ProductOrderAttributeValueChangeEvent` (or an orchestration event) with another order's id, changing committed/requested dates across components | Bus, queues, coordinator date-refresh branch, PM consumer | Low / High | Hub publish binding pins the M2M client to its `sourceComponent`; queue policy accepts sends only from EventBridge in this account over TLS; coordinator validates queue-component = `detail.source` and `type ∈ KNOWN_EVENT_SOURCES`; PM consumer validates `detail.source == urn:galaxy:orchestration` and a known type set; unknown/mismatched → permanent ack, no write, no event | **Yes** — design §Security 5; LLD Workflows (coordinator/consumer); delivered `coordinator.py:88-96, 203-245`, `publish.py:293`, `project-management-stack.ts:745-770` |
| S-2 | Caller spoofs identity/role (missing, expired or forged JWT; role taken from a header) | All API entry points | Low / High | JWT verified handler-side before dispatch (`tmf_handler`); principal and roles come from verified claims (`galaxy_common.idempotency.resolve_principal`, `current_caller`); no caller-writable header is trusted | **Yes** — design trust boundary 1; LLD §Handlers/§Security; delivered router + `tmf_handler` pattern |
| S-3 | New hub registration is pointed at an attacker-controlled callback URL (SSRF/exfiltration) | TMF688 hub registration | Low / High | The only new registration is the deploy-time CR with the fixed `sqs:project-management-orch` callback; the hub rejects `https:` callbacks and derives the queue name from `sqs:<consumerId>` | **Yes** — LLD Integration (third registration CR); `provisioning.py:181-186` |
| S-4 | Override or audit `actor` supplied by the payload rather than the verified caller | Override row, audit record | Low / Medium | `actor` = verified caller subject; the closed `ForecastOverrideSet` rejects unknown keys (an `actor` key is 400) | **Yes** — LLD Workflows (override sequence), LLD Security; contract `ForecastOverrideSet` (`contracts/openapi/project-management.yaml:6637-6655`) |
| S-5 | Spoofed identifiers in a trusted component's event (`orderid`, `productOrderItemId`, `siteId`) cause a write to another order/project's rows | Coordinator order read; PM consumer mapping | Low / Medium | Event is a **trigger, not a data source** (ADR-0015): consumers read the current order over M2M by id; the order client refuses non-UUID ids and URL-encodes path segments (`order_client.py`, `upstream_client.py:127,162`); mapping by the `(orderid, productOrderItemId)` pair; malformed → permanent ack | **Yes** — LLD Workflows; code-stage check C-5 pins the pair join |

### 4.2 Tampering

| ID | Threat | Affected element | L / I | Required mitigation | Covered |
|---|---|---|---|---|---|
| T-1 | orderOperations writes a field other than `expectedCompletionDate` (e.g. `requestedCompletionDate`, `description`, `place`) through PATCH | product-ordering PATCH | Medium / High | Dedicated Cedar action `setProductOrderCommitmentDate` for the date field only; a mixed patch needs **both** actions; `requestedCompletionDate` stays under `manageProductOrder`; closed `ProductOrderUpdate` allowlist | **Yes** — D5, ADR-0036, LLD Security; contract `ProductOrderUpdate` (`contracts/openapi/product-ordering.yaml:3021-3060`); delivered `orders.py:494-540` |
| T-2 | Authorization bypass through body shape (non-object body, JSON-patch array, case-variant/duplicate keys, `null`) | product-ordering PATCH | Medium / High | Field presence read from raw JSON keys before the load; non-object body → `manageProductOrder` path; closed Pydantic model rejects unknown keys 400; `null` rejected 400; payload validation runs **after** authorization so an unwritten field can never be smuggled past the decision | **Yes** — D5, LLD Security, ADR-0036; contract (`null` rejected); delivered null check `orders.py:535-540` |
| T-3 | Mass assignment of server-derived fields (`forecastDate`, `actualDate`, `slaBasisDate`, `derivedStatus`, `atRisk`, `overdue`, `jeopardy`, `jeopardySources`, `committedDate`/`requestedDate` on PM resources) | product-ordering PATCH, project-management resources, orchestration plan | Medium / High | Closed payloads; derived fields excluded from every patch allowlist; **no PATCH route exists on milestone or siteService** and orchestration adds no command accepting dates; override is a closed two-field payload touching only `forecast_override_*`; unknown keys → 400 | **Yes** — contracts (`ProductOrderUpdate`, `ForecastOverrideSet`, `Milestone`/`SiteService` have no write schema); LLD Contracts table ("no new command" for orchestration); specs "Direct date entry is refused" |
| T-4 | Tampering with scheduling defaults (lead time / at-risk window) to suppress or manufacture At-Risk/Overdue/notifications | SSM parameter | Low / Medium | Scoped `GetParameter` only, exact ARN; closed model with bounds (1..365 / 0..365); missing/invalid → shipped defaults (14, 0) + warning metric; lead time snapshotted per plan/order so later changes do not rewrite in-flight plans; write access is operator IAM only | **Yes** — D3, ADR-0034, LLD Configuration/§Security 7; advisory A-2 (write accountability via AWS CloudTrail) |
| T-5 | Corrupted persisted dates/derived status via redelivered, replayed or out-of-order events | outbox, SQS delivery, projections | Medium / Medium | Dedupe claim on `eventId` (7-day TTL, coordinator claim-before-work/released on transient; PM consumer claim-after-commit RC-2); pure diff evaluation writing only changed values; events only on transition; idempotent redelivery | **Yes** — D4/D6/D7/D8, LLD Outbox/§DynamoDB; delivered coordinator dedupe/`_claim_or_skip` and PM consumer pattern |
| T-6 | Missing or mutable audit trail for the FOC change, the override and refused attempts | audit tables | Low / Medium | Audit row written in the same DSQL transaction as the change; actor from verified caller; `redact → assert_no_secrets → parameterized INSERT`; denials and policy 503s audited by the shared helper; refused command stores nothing and audits nothing-as-change | **Yes** — LLD Workflows/Data model, §Security; `packages/py-common/src/galaxy_common/audit.py:486` |
| T-7 | SQL injection through the new `derivedStatus` filter, `fields=` selection, sort or identifier composition | project-management and orchestration reads; all new writes | Low / High | Parameterized SQL only; the filter is a closed enum (`MilestoneDerivedStatusFilter`); identifiers composed from static maps (ADR-0033); `fields=` validated against an explicit allowlist, never bypassing scoping | **Yes** — LLD §Data model ("parameterized SQL only"), §Security 9; ADR-0033 |

### 4.3 Repudiation

| ID | Threat | Affected element | L / I | Required mitigation | Covered |
|---|---|---|---|---|---|
| R-1 | A user denies having set/extended the FOC or overridden a forecast | product-ordering audit, project-management audit | Low / Medium | Actor, timestamp, old/new values, correlation id recorded; override audit carries the mandatory reason, target type/id and action; denials recorded | **Yes** — D5, LLD Workflows/Data model ("forecast override is audited … actor, old/new, reason"), §Security 2/3 |
| R-2 | Attribution confusion between the order-level date and the PM override that drove a derived status | override row + read model | Low / Low | `forecast_override_actor`/`_at`/`_reason` persist on the row; read exposes `forecastOverridden`, `forecastOverride{...}`; `computedForecastDate` is never rewritten by an override so the derived status can be explained | **Yes** — LLD Data model/Workflows; contracts `Milestone`/`SiteService` |

### 4.4 Information disclosure

| ID | Threat | Affected element | L / I | Required mitigation | Covered |
|---|---|---|---|---|---|
| I-1 | Unauthorized caller learns whether an order exists from `PATCH` response ordering | product-ordering PATCH | Medium / Medium | Order of checks: authenticate (401) → `fields=` (400) → **authorization (403/503)** → load (404) → state guard (409) → validation (400); authorization is decided before the load | **Yes** — D5, ADR-0036, LLD §Error model; contract `updateProductOrder` description |
| I-2 | Assigned PM reads another customer's milestone/site data through the new `derivedStatus` filter, `fields=` or the site × service view | project-management reads | Medium / High | Delivered row filter + per-item `readProjectData` decision with the project's `customer_external_id` as `target_customer`; filters and `fields=` never bypass scoping; deny → 403 with no item data | **Yes** — LLD §Security 4 ("Filters and `fields=` never bypass scoping"), LLD Reads/Handlers; test criterion §Authorization; delivered `reads.authorize_item`, `writes._authorize_write` |
| I-3 | Authenticated unassigned PM distinguishes existing from nonexistent milestone/site-service ids (404 before 403) | override route target load | Low / Low | None required beyond UUIDv4 unguessability; LLD order is load(404) → authorize(403) — identical to delivered `patch_customer_project` (`writes.py:380-402`) | **Partial** — accepted residual, advisory A-1 |
| I-4 | PM-role caller reads orchestration plan/job dates through the new read fields | orchestration reads | Medium / Medium | `viewOrchestrationData` decision; PM-only caller → 403 with no dates in the error body; unauthenticated → 401 | **Yes** — LLD §Security 4; spec scenario; delivered orchestration router |
| I-5 | Secrets or PII in logs, event payloads, persisted state or durable step results | envelopes, logs, outbox, step results | Low / High | No new secret; `assert_no_secrets` on every envelope (`events.py:315`, `publish.py:203`) and audit (`audit.py:486`); logs carry identifiers and correlation id only; step result carries the actual date only; SSM parameter is non-secret | **Yes** — LLD §Security 8, §AWS fit, §Observability; delivered guards |
| I-6 | The free-text override `reason` (may contain PII) leaks through events or logs | events, logs, reads | Medium / Medium | Excluded from `MilestoneStateChangeEventBody` / `SiteStateChangeEventBody` (verified in the AsyncAPI contract: only `forecastOverridden` is emitted); bounded (≤ 500, control characters rejected, stripped non-empty); visible only on authorized reads; never logged | **Yes** — verified `contracts/asyncapi/project-management.yaml:2137-2215, 2509-2567`; LLD §Security ("never logged with PII"); advisory A-3 for future portal/agent rendering |
| I-7 | Error bodies echo request input or internal state | all error responses | Low / Medium | TMF `Error` schema only; validation errors name field/location and the message, not the value (`writes.py:175-181`); denied responses carry no change and no data | **Yes** — LLD §Error model; delivered error helper |
| I-8 | Order dates disclosed to a hub listener not entitled to them | event hub subscriptions | — | Hub subscriptions are unchanged, registration-gated and component-scoped; the new event carries only order id and dates (no customer, no items), same data class as the existing order create/state events | **Yes** — event-hub unchanged; payload review (`contracts/asyncapi/product-ordering.yaml:799-840`) |

### 4.5 Denial of service

| ID | Threat | Affected element | L / I | Required mitigation | Covered |
|---|---|---|---|---|---|
| D-1 | Event amplification: widening the at-risk window or repeated date toggles produce a burst of transition events (one per affected item/site/milestone) and notification load | outbox, bus, notifications | Medium / Low | One event per transition only; recomputation and redelivery publish nothing; volume bounded by the order's own items; DSQL transaction is plan/order-scoped; API Gateway throttling bounds write rate | **Yes** — D7/D8, HLD Risks ("burst of transition events … accepted"), LLD Sweeper/Evaluator metrics |
| D-2 | Sweeper/evaluator fan-out and reconciliation reads grow with active orders/items | scheduled Lambdas, product-ordering read API, DSQL | Medium / Low | Pagination (plan page 50, evaluator order page 100, keyset), 60 s/512 MB budget, one order read per active plan per sweep, bounded showcase volumes (≤100 orders, ≤5,000 items); failures absorbed per order/plan and retried next pass | **Yes** — LLD NFRs/Workflows |
| D-3 | Poison message blocks a whole SQS batch | PM consumer, coordinator | Medium / Medium | `ReportBatchItemFailures`, batch 10; malformed/unknown → logged + acked with no partial write and no event; transient → redelivery then DLQ after 5 | **Yes** — LLD Workflows/Error model; delivered consumer pattern |
| D-4 | OCC hot-spot retry storm on the plan row when a date-change event updates many items | DSQL | Medium / Low | Plan row kept out of item evaluation transactions; plan/order-scoped bounded transactions; `db.transaction` retries 40001/OC000 ≤5 with jittered backoff; conflict rolls back outbox rows (no duplicate events) | **Yes** — LLD §Outbox, DynamoDB and consistency |
| D-5 | Unbounded or hostile field sizes (`reason`, reason strings, payloads) | override payload, persisted columns, API bodies | Low / Medium | Closed payloads; `reason` minLength 1/maxLength 500 with control characters rejected; typed dates; the new orchestration branch must reuse the delivered `domain._normalize_jeopardy_reason` cap/strip for `jeopardyReason` | **Yes** — contract `ForecastOverrideSet`, LLD Workflows; delivered `domain/__init__.py:513-522` (S-1); code-stage check C-6 |

### 4.6 Elevation of privilege

| ID | Threat | Affected element | L / I | Required mitigation | Covered |
|---|---|---|---|---|---|
| E-1 | orderOperations escalates to broad order write (intake/management authority) | Cedar policy store | Low / High | Dedicated least-privilege action, not `manageProductOrder`; only `orderOperations` and the delivered `adminFullAccess` blanket hold it; no other permit changed | **Yes** — D5, ADR-0036 ("Alternatives rejected" records the least-privilege choice), LLD §Security and IAM |
| E-2 | Unassigned PM overrides / clears another customer's forecast (IDOR) | override routes | Medium / High | Per-target `manageProjectData` with `target_customer` resolved from the target's owning project, `assignedCustomers` context, fail closed (deny → 403, VP error → 503, no token → 401) before any write; audit on deny | **Yes** — LLD §Security 3/Workflows override; delivered `writes.py:256-263`, `reads.py:314-321`; test criterion §Authorization |
| E-3 | PM-role caller gains plan read access via a field or filter | orchestration reads | Low / Medium | Same `viewOrchestrationData` decision on the read path; no new route; error body carries no data | **Yes** — LLD §Security 4 |
| E-4 | Queue/schedule-driven Lambdas (coordinator, consumer, sweeper, evaluator) bypass Cedar; a compromised function or forged schedule identity gains DSQL write | execution roles, queues, schedules | Low / High | Least-privilege per-function roles with exact ARNs (no wildcard; evaluator has no VP/SQS/idempotency-table grant); queues are IAM-only with EventBridge principal + `aws:SourceAccount` + TLS-only deny; schedule is the only invoker; `cdk-nag` clean; no HTTP route for these functions | **Yes** — LLD §Security/IAM; delivered queue policy `project-management-stack.ts:745-770`; advisory A-4 asks for CDK assertions on the new queue |
| E-5 | Cedar schema validation disabled (reference-only) lets a mistyped policy silently deny (outage) or mis-permit | identity-access policy store | Low / Medium | Policy text reviewed in ADR/LLD; authorization tests assert allow for orderOperations/admin and deny for every other role; store policy tests keep the action and schema aligned | **Yes** — ADR-0036 ("schema entry is reference-only … caught by policy/store tests"), test criterion §Authorization |
| E-6 | Future agent/MCP tools expose the new fields (including untrusted free text) and a prompt-injection could drive an agent to an override or read | agents/MCP | — | No agent, gateway or model-profile change in this change; the override is an ordinary REST command requiring JWT + Cedar, which a future gateway tool would still require | **Yes** — LLD §MCP and agents; forward constraint A-3 |

---

## 5. Galaxy-specific checks

| Check | Finding | Evidence |
|---|---|---|
| **SSRF via registry URLs** (allowlist; block private/link-local/metadata) | **No new SSRF surface.** The integration-hub registry, connectors, mappings and simulators are untouched. The only outbound call added is the product-order read over M2M `GET {PRODUCT_ORDERING_BASE_URL}/…/productOrder/{id}`; the base URL is fixed environment configuration (never request/event derived), the order id is UUID-validated and path-encoded, and no user-influenced URL exists. The hub rejects `https:` callbacks. | LLD Integration ("fixed `PRODUCT_ORDERING_BASE_URL` … no SSRF surface"); `project-management/order_client.py`; `orchestration/upstream_client.py:127,162`; `provisioning.py:181-186` |
| **Callback spoofing and replay** | **No change.** No callback or webhook endpoint is added or altered; the new hub registration uses an SQS callback, not HTTP. Existing callbacks keep HMAC (timestamped, 5-min replay window) / OAuth bearer. | Design §Security ("No callback endpoint is added or changed"); B6 |
| **IDOR and tenant isolation** (a PM sees only assigned customers, enforced by Verified Permissions) | **Enforced for every new read and write.** The four override routes resolve the target's project customer and decide `manageProjectData` with `assignedCustomers`; milestone/site reads keep the delivered row filter + per-item decision; the `derivedStatus` filter and `fields=` never bypass scoping; orchestration reads require `viewOrchestrationData`; the internal read-back is M2M-only. | LLD §Security 3/4; delivered `writes.py:256-263`, `reads.py:314-321`; advisory A-1 (404-before-403 oracle) |
| **Prompt injection through tool outputs and documents; agent tool overreach** | **No agent, MCP tool or gateway in this change**, so no new prompt-injection path exists. Forward constraint: the override `reason` and `jeopardyReason` are untrusted free text; they are bounded and stored, excluded from events, and a future agent tool must treat them (and all tool output) as untrusted per AGENTS.md §2.5. | LLD §MCP and agents; AGENTS.md §2.5/§8.6; advisory A-3 |
| **Secrets in durable step results, logs or events** | **None.** The modified `complete-item` step writes dates and state into the checkpointed step result and one transaction; no secret or PII. Events carry identifiers and dates only. `assert_no_secrets` fails closed before any outbox row and on hub publish; audit inserts are redacted. No new secret is introduced; the M2M secret is read at runtime only. | LLD Workflows (`complete-item`), §Security 8, §AWS fit; `events.py:315`, `audit.py:486`, `publish.py:203`; verified AsyncAPI bodies (no override reason) |
| **Mass assignment in TMF PATCH** | **Closed.** `ProductOrderUpdate` is `additionalProperties: false` against the explicit allowlist that gains only `expectedCompletionDate`; `null` values are rejected; derived fields are in no patch allowlist; milestone/siteService have no PATCH operation; the override payload is closed to `{forecastDate, reason}`. | Contracts (`product-ordering.yaml:3021-3060`, `project-management.yaml:6637-6655`, no milestone/siteService PATCH); LLD |
| **DLQ replay safety (idempotency)** | **Yes.** Every command is idempotent (override requires `Idempotency-Key`, principal-scoped effective key; PATCH replay returns the original and publishes nothing; a failed command does not consume its key). Every consumer dedupes on `eventId` (7-day TTL) with the delivered claim discipline; projection work is a pure diff so a post-commit crash reprocesses safely; DLQ redrive after 5 attempts is effect-free. | LLD Outbox/DynamoDB, Error model; `galaxy_common/idempotency.py:103, 145-160`; delivered consumer dedupe |
| **Unsafe deserialization / injection** | **No eval, exec or template evaluation of untrusted input.** JSON only (`json.loads`) + closed Pydantic v2 models; JSONata mappings untouched by this change; SQL parameterized (ADR-0033); no command or template surface added. | LLD §Security 9; contracts |
| **Least-privilege IAM (`cdk-nag`, scoped ARNs)** | **Specified.** Exact-ARN `ssm:GetParameter` for the two components' roles; evaluator role limited to DSQL connect, secret read, SSM get, hub publish over HTTPS; new queue/DLQ policy restricted to EventBridge + source account + TLS; seed CR limited to Get/Put/Delete on the exact parameter ARN. Code stage must run `npx cdk synth` and read the `cdk-nag` output. | LLD §Security and IAM; delivered queue policy and SSM-seed precedent (`project-management-stack.ts:500-535, 745-770`) |

---

## 6. Verified facts (checked against contracts/code, not summaries)

- `ProductOrderUpdate` is closed, includes `expectedCompletionDate` in the allowlist, and rejects `null` — `contracts/openapi/product-ordering.yaml:3021-3060`; existing null rejection in `orders.py:535-540`.
- The PATCH check order (fields → authorize → load → state guard → closed payload → null check → apply) is delivered at `orders.py:494-540`; the design adds the field-scoped Cedar decision in the authorization step (before the load).
- `orderOperations` currently holds `orchestrationCommand`, `viewOrchestrationData`, `operateNotifications`, `viewProductOrderData` and **not** `manageProductOrder`; admin rides `adminFullAccess` — `infra/lib/identity-stack.ts:246-364` (role-keyed permits) as recorded in the design.
- Override contracts: `setMilestoneForecastOverride`, `clearMilestoneForecastOverride`, `setSiteServiceForecastOverride`, `clearSiteServiceForecastOverride` with 400/401/403/404/503 responses and `Idempotency-Key`; `ForecastOverrideSet` closed, `forecastDate` + `reason` required, `reason` 1..500 — `contracts/openapi/project-management.yaml:779-960, 6637-6655`.
- No PATCH operation exists for `milestone` or `siteService`; orchestration adds no command operation that accepts dates — contract operation lists.
- `ForecastOverrideSet` has no `actor` field, so actor attribution cannot be supplied by the caller.
- Override `reason` is **not** in any event body: `MilestoneStateChangeEventBody` carries `forecastOverridden` only; `SiteStateChangeEventBody` carries no override fields — `contracts/asyncapi/project-management.yaml:2137-2215, 2509-2567`.
- `ProductOrderAttributeValueChangeEventBody` carries `id`, both dates, `changedFields` only — `contracts/asyncapi/product-ordering.yaml:799-840`.
- Orchestration jeopardy `reason` is a documented vocabulary string (`due-date-arrived` etc.) in `PlanJeopardyEventBody` (`contracts/asyncapi/orchestration.yaml:1493-1536`); the PM consumer's stored `jeopardy_reason` is capped and control-character-stripped by `domain._normalize_jeopardy_reason` (S-1) at `services/project-management/src/project_management/domain/__init__.py:513-522`.
- Coordinator validates `source` against the consuming queue's component and `type` against `KNOWN_EVENT_SOURCES`, and `eventId` present, fail closed — `coordinator.py:88-96, 203-245`.
- Hub publish enforces the claimed `sourceComponent` and runs `assert_no_secrets` — `services/event-hub/src/event_hub/publish.py:203, 293`.
- Hub rejects non-`sqs:` callbacks — `services/event-hub/src/event_hub/provisioning.py:181-186`.
- The new PM registration reuses the delivered deploy-time CR pattern; the delivered queue policy (EventBridge principal, `aws:SourceAccount`, TLS-only deny) is at `infra/lib/project-management-stack.ts:745-770`; the SSM create-once seed precedent is at `:500-535`.
- Idempotency treats GET/HEAD/OPTIONS as read-only only; PUT and DELETE run through `IdempotencyGateway` with a principal-scoped effective key — `packages/py-common/src/galaxy_common/idempotency.py:103, 145-160, 300-330`.
- Project-management write authorization resolves the target's project `customer_external_id` and decides `manageProjectData` before writing; the delivered order is load→authorize (404 before 403) — `writes.py:256-263, 380-402`.
- Product-order read clients refuse non-UUID ids and URL-encode path segments — `project-management/order_client.py`, `orchestration/upstream_client.py:127,162`.
- Audit writes redact and `assert_no_secrets` before a parameterized INSERT — `packages/py-common/src/galaxy_common/audit.py:486`; outbox envelopes run `assert_no_secrets` — `packages/py-common/src/galaxy_common/events.py:315`.
- Validation errors name the field/location and the message, not the input value — `writes.py:175-181`.
- `PlanItemDateChangeEventBody` types ids as `uuid` — `contracts/asyncapi/orchestration.yaml:1567-1612`.

---

## 7. Exit-criteria coverage map

| Exit criterion | Where covered |
|---|---|
| New PATCH authorized date field and `ProductOrderAttributeValueChangeEvent` (actor orderOperations/admin, Cedar `setProductOrderCommitmentDate`, fail-closed, audit) | S-2, T-1, T-2, I-1, R-1, E-1; § 4.2, § 4.6; contract/orders citations § 6 |
| PM forecast override (reason mandatory, authorization, scoping, audit) | S-4, T-3, D-5, I-5, I-6, R-1, R-2, E-2; A-1, A-3 |
| Consumer branches and new `component=orchestration` hub registration (untrusted event payloads, dedupe/idempotency, scope) | S-1, S-5, T-5, I-2, D-3, E-4; § 5 DLQ replay safety; A-4 |
| Scheduled evaluator/sweeper | D-1, D-2, D-4, T-5, E-4; § 4.5 |
| SSM scheduling-defaults parameter | T-4, D-1; § 5 SSRF (no URL surface) ; A-2 |
| Derived field mass-assignment | T-3; § 5 mass assignment |

---

## 8. Code-stage verification checklist (review-security)

The implementation review claims these as verified at the code stage; each is derivable from the design above.

| # | Check |
|---|---|
| C-1 | PATCH: field-scoped Cedar composition in the order `authenticate → fields → authorize(setProductOrderCommitmentDate if present, manageProductOrder if another field or non-object body) → load → state guard → validation`; 401/403/503 leave state, audit-as-change and outbox untouched; deny/503 audited |
| C-2 | PATCH emits exactly one `ProductOrderAttributeValueChangeEvent` only on a date change, in the same transaction; no event on no-date/rejected/Idempotency-Key replay |
| C-3 | `KNOWN_EVENT_SOURCES` gains `ProductOrderAttributeValueChangeEvent → urn:galaxy:product-ordering`; the date-refresh branch reads the current order (not the payload) and writes one event per changed item |
| C-4 | PM consumer: new `project-management-orch` registration uses `sqs:project-management-orch`, queue + DLQ (`maxReceiveCount` 5), ESM, source-prefix rule `urn:galaxy:orchestration`; branch selected by the consuming queue's component and validates `detail.source` + known type set; malformed/unknown → permanent ack |
| C-5 | PM orchestration branch maps by the `(orderid, productOrderItemId)` pair only; unknown item → permanent ack; order-not-linked → transient; `actual_date = max(existing, payload.actualDate)` |
| C-6 | `jeopardy_reason` from orchestration events is normalized through `domain._normalize_jeopardy_reason` (≤500, control chars stripped), never stored verbatim |
| C-7 | Override routes: `Idempotency-Key` required (PUT and DELETE are not read-only); 401 → load → resolve target customer → `manageProjectData` (403/503 fail closed) → closed payload validation (400; reason stripped non-empty ≤500, control chars rejected, unknown keys named) → single transaction with override columns, audit, recompute, diff, one event |
| C-8 | Override `actor` from the verified caller; no payload-supplied actor; audit `context` carries `targetType`, `targetId`, `oldValue`, `newValue`, `reason`, `overrideAction` |
| C-9 | New `derivedStatus` filter is a closed enum, parameterized SQL, applied after/with the customer-scoped row filter; unknown `fields=` → 400; no data in 403 bodies |
| C-10 | Scheduling defaults reader: closed Pydantic model, integer bounds, boolean rejection, TTL ≤30 s monotonic cache, invalid/missing → (14, 0), warning metric; grants are exact-ARN `ssm:GetParameter` only; seed CR `Get/Put` without overwrite |
| C-11 | Read paths never write and recompute derived status with the shared pure module; persisted `derived_status` is only written by mutations/sweeps in the same transaction as the outbox rows |
| C-12 | CDK: `npx cdk synth`, read `cdk-nag` output; assert us-east-2, no VPC/NAT, no hourly-charged resource, new queue policy (EventBridge principal + `SourceAccount` + TLS-only deny), exact SSM ARNs, evaluator minimal grants, tags |
| C-13 | `npm audit --omit=dev` and `uvx pip-audit` for the changed packages; no high/critical findings |
| C-14 | Logs for PATCH, override, consumer, sweeper, evaluator carry identifiers and correlation id only; no override reason, no payload bodies, no secrets |

---

## 9. Findings and advisories

**No blocker or major finding.** Every required mitigation is present in the design or in the delivered baseline it reuses. The following are minor, advisory-only items; they do not block the design and are recorded as board messages for the owning roles.

| ID | Severity | Disposition | Owner | Finding | Guidance |
|---|---|---|---|---|---|
| A-1 | minor | advisory | technical-designer | Override target load happens before authorization, so an authenticated unassigned PM gets 404 for a nonexistent id and 403 for an existing one — a milestone/site-service id existence oracle (`design.md` §LLD override sequence). Same as the delivered `patch_customer_project` pattern; UUIDv4 ids make enumeration impractical. | Keep the delivered order; state the accepted residual in the LLD/tests and ensure the 403 body carries no item data. No design change required. |
| A-2 | minor | advisory | technical-designer | Write-side accountability for the scheduling-defaults SSM parameter relies on AWS IAM and CloudTrail (`ssm:PutParameter`), not on an application audit record; the design covers read scoping, bounds and fallback only. | Document in the LLD operator procedure that parameter changes are CloudTrail-audited by AWS and confirm no project execution role (only the seed CR) holds `ssm:PutParameter` on the parameter ARN. |
| A-3 | minor | advisory | technical-designer | The override `reason` is untrusted free text (may contain PII) stored on the row and in the audit `context` and returned on reads; it is verified excluded from events, but the portal that renders it and future agent tools that may read it are outside this change. | Record the cross-change constraint on the portal change (render escaped) and on the future agent-tool change (treat override reason and jeopardy reason as untrusted content per AGENTS.md §2.5; no agent tool may act on instructions in them). |
| A-4 | minor | advisory | backend-developer | The new `component=orchestration` consumer branch and queue are built in this change; the design states "queue policy" and source validation but does not pin the CDK assertions or the join key in the LLD. | At build: assert the new queue policy mirrors the delivered pattern (events.amazonaws.com principal, `aws:SourceAccount`, TLS-only deny); select the orchestration branch by the consuming queue's component in addition to `detail.source` + known type set; map by the `(orderid, productOrderItemId)` pair; reuse `_normalize_jeopardy_reason`. (Checks C-4..C-6.) |

**Residual risk accepted by the design (not findings).** Stored derived status, the milestone filter and transition announcements can trail a time boundary by up to one 5-minute sweep interval (single-resource reads are exact); a widened at-risk window can produce a bounded burst of transition events; the SSM last-known-good cache can delay a tightening only until the cache TTL (ADR-0023 caveat); per-product lead times await roadmap #2 (only the 14-day platform default is exercised).

---

## 10. Verdict

**PASS.** The design covers all assets, trust boundaries and STRIDE categories required by the exit criteria; the mitigations for the new PATCH date field and its authorization, the PM forecast override, the event consumers and the new `component=orchestration` registration, the scheduled evaluator/sweeper, the SSM scheduling-defaults parameter and derived-field mass assignment are present and traceable to the design/contracts. No design change is requested; four minor advisories (A-1..A-4) are posted for the owning roles.

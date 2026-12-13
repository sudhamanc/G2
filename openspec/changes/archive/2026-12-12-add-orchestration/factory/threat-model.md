# Threat model — add-orchestration (orchestration)

- **Stage:** threat-model (after LLD; **re-run cycle 1 — final state**) · **Author:** security-reviewer · **Date:** 2026-12-12
- **Inputs:** `proposal.md`, `design.md` (HLD D1–D14 + full LLD, fix cycle), `specs/orchestration/spec.md`,
  `contracts/openapi/orchestration.yaml`, `contracts/asyncapi/orchestration.yaml`,
  ADR-0020 (+ addendum), AGENTS.md §2.2/§2.4/§2.5/§8.6, board decisions m-1100/m-1102/m-1104/m-1117/
  m-1118/m-1119/m-1129 and the m-0919/m-1106 producer-trust invariant; skills `galaxy-orchestration`,
  `galaxy-tmf-apis`, `galaxy-adk-agents`.
- **Verdict (initial, 2026-12-12):** CHANGES_REQUESTED — 2 major (TM-ORCH-01, TM-ORCH-02),
  4 minor (TM-ORCH-03…06). Board threads m-1121…m-1126 posted, one per finding, addressed to the owner.
- **Verdict (re-run, final):** **PASS** — all six findings verified fixed against the delivered
  artifacts (threads m-1121…m-1126 verified + closed by the raiser); the new surface introduced by
  the fix cycle (D14 rewrite, control-callback rule table, envelope validation, cross-stack grant
  pinning, named-Client report grants, redaction path, contract updates) re-reviewed with **no new
  blocker/major findings** — one non-blocking observation (OBS-1, §5.1). See §7.

---

## 1. Assets and data classification

| Asset | Classification | Where it lives | Notes |
|---|---|---|---|
| Orchestration plans / plan items / dependency graphs | **Business-confidential, customer-scoped** (order ids, site ids, pattern versions, jeopardy, PONR positions) | DSQL `orchestration_plan`, `orchestration_plan_item`; served by TMF701 reads | Customer references are ids, no PII bodies — but cross-customer readability is the TM-ORCH-01 finding |
| Fallout tasks (failure reason, attempts, redacted payloads) | **Business-confidential** | DSQL `orchestration_fallout_task`; `payload` redacted at write (`assert_no_secrets`) | Failure reasons can name target systems and errors — redaction required |
| Order-status roll-up projections | Business-confidential | DSQL `orchestration_order_status` | Read by UIs (#8b) and future agents |
| M2M client secret (`orchestration`) | **Secret** | Secrets Manager only (`galaxy/dev/orchestration/m2m-client-secret`) | Never in code, env, logs, events, step results |
| Hub/system auth secrets | **Secret** (hub-owned) | Secrets Manager, registry ARNs only | Orchestration never touches them — all system calls go through the hub |
| Control-callback / result payloads on durable waits | **Integrity-critical** | Lambda Durable Functions checkpoints (SDK-persisted) | Must carry no secrets/PII; a forged or mis-sequenced control command corrupts plan state |
| `external_refs`, callback result `data` | Business-confidential, external-origin | `orchestration_plan_item.external_refs` (jsonb); step results | Opaque system refs — redaction path pinned (TM-ORCH-06 resolved, m-1126: `assert_no_secrets` before persist/log; hub mapping is the data-only control) |
| Revision diffs / rejection reports (audit) | **Integrity-critical** | DSQL `orchestration_plan_revision` | Auditable record of amendments; unique `(plan_id, revision_ref)` |
| Events (seven `galaxy.orchestration.*`) | Integrity-critical | `orchestration_outbox` → hub → bus → consumer queues | Outbox-committed; consumers dedupe on `eventId` |
| Correlation ids / idempotency keys | Low sensitivity | Logs, DynamoDB | Substituted, never echoed raw; principal-scoped gateway |

No PII bodies in this change's data paths. No model API keys in scope (no agents delivered).

## 2. Trust boundaries and entry points

| # | Boundary | Entry points | Authentication / authorization |
|---|---|---|---|
| B1 | Users/test harness → orchestration API | `/tmf-api/processFlowManagement/v4/*` (reads + commands) | Cognito JWT (RS256, JWKS, handler-side); commands: Cedar `orchestrationCommand`; reads: Cedar `viewOrchestrationData` (TM-ORCH-01 resolved, m-1129); both fail closed (503 on outage) |
| B2 | Hub delivery queue → coordinator | SQS ESM over `galaxy-eventhub-orchestration` (+DLQ) | Queue is IAM-only: `sqs:SendMessage` only to EventBridge (hub bus-rule target), TLS + explicit non-TLS Deny (m-0919/m-1106 invariant, m-1119); consumer fails closed (dedupe + state guards + OCC; malformed envelope = permanent reject) |
| B3 | External systems → integration hub → durable waits | Hub callback receiver (HMAC, 5-min replay window — delivered); hub durable completion via `callbackId` (ADR-0017) | Hub authenticates system callbacks (HMAC/OAuth); orchestration never exposes a public callback endpoint. Control callbacks are internal (`SendDurableExecutionCallback*`, Lambda IAM) — **no public endpoint** |
| B4 | Orchestration → integration hub | `POST /invoke`, `POST /poll` (`hub_caller` row, `mode='durable'`) | M2M bearer; hub applies its SSRF guard, rate limits, mappings; orchestration holds **no endpoint configuration of its own** |
| B5 | Orchestration → service-ordering / product-ordering / service-catalog | `fulfillmentStatusReport` (M2M), service-order reads, pattern reads | M2M client + Cedar report grants pinned as named-Client permits (TM-ORCH-05 resolved, m-1125) |
| B6 | Orchestration → AWS data planes | DSQL (IAM auth token), DynamoDB (idempotency/dedupe), Secrets Manager, Verified Permissions, Cognito JWKS, Lambda invoke/callback | Least-privilege per function (§ design › Security and IAM); `cdk-nag` clean |
| B7 | EventBridge Scheduler → sweeper | rate(5 min) | Scheduler invoke scoped to the sweeper function |
| B8 | Bus → consumer queues (event spoofing surface) | Three TMF688 registrations → one queue; coordinator branches on `detail.type` | Publish only via hub boundary with the dedicated `orchestration` publisher bound to `sourceComponent == "orchestration"`; events are **triggers, not data sources** (ADR-0015) — consumers re-read state from DSQL/service-ordering |

No agents/MCP tools in this change (roadmap #10); the TMF701 + extension contract is kept
conformant so the future orchestration/fallout agent's tools are gated by the same
`orchestrationCommand` action with confirmation for side-effecting tools (carry-forward).

## 3. STRIDE analysis

Threat ids `TM-ORCH-nn`. "Covered" cites the design element; gaps are carried into §5.

### Spoofing

| ID | Threat | Element | L/I | Mitigation | Covered? |
|---|---|---|---|---|---|
| TM-ORCH-01 | **Any authenticated user (incl. a customer PM) reads every customer's plans, jobs, fallout tasks and order status** — cross-customer business-confidential disclosure | B1 reads | M/M | Original design pinned token-only reads (D14 + spec scenario "Any authenticated caller can read"); the Cognito pool is shared with the Project Portal PKCE client | **Resolved (TM-ORCH-01, m-1121/m-1129)** — D14 rewritten: reads gated by the new `viewOrchestrationData` Cedar action (order-operations/admin/internal, **not** customerProjectManager, fail closed); spec requirement renamed with 403/200 scenarios; Portal status served from project-management projections row-filtered by assignment. Verified in design.md D14 + Cedar seeds, spec delta, proposal.md, openapi contract |
| TM-ORCH-02 | Forged command-queue message impersonates an upstream trigger | B2 | L/H | Queue IAM-only (EventBridge-only `SendMessage`, TLS + Deny); consumer fails closed; events are triggers — state re-read from DSQL/service-ordering before any transition | **Yes** (m-1119, m-0919/m-1106 invariant) |
| TM-ORCH-03 | Forged/replayed system callback completes a wait | B3 | M/H | Hub-owned: HMAC over `<timestamp>.<raw body>`, 5-min window, exactly-once correlation store (delivered, ADR-0016/0017); orchestration never touches the correlation store | **Yes** (delivered) |
| TM-ORCH-04 | Forged control callback (`{kind: control}`) drives cancel/amend/retry/skip | B3 internal | L/H | Control callbacks are internal-only (`SendDurableExecutionCallback*` granted to router/coordinator on the plan-item ARN; no public endpoint); payloads validated against closed Pydantic models; first completion wins | **Yes** — the *phase/PONR validity* of a control command was the TM-ORCH-02 gap; now closed by the pinned control-callback validation rule table (execution re-validates every control callback against its own phase + PONR position on receipt; invalid = no-op + audit) |

### Tampering

| ID | Threat | Element | L/I | Mitigation | Covered? |
|---|---|---|---|---|---|
| TM-ORCH-05 | **Control callback races PONR**: coordinator pre-checks item state, but the item completes and crosses PONR before the callback lands → execution runs a cancel/amend saga past PONR | wait-for-completion / wait-for-operator | M/H | Design relies on "the coordinator checks item state before sending a control callback and treats a lost race as a no-op" — a TOCTOU; `past_ponr` is monotonic precisely because the fact is irreversible | **Resolved (TM-ORCH-02, m-1122)** — design.md › Workflows › "Control-callback validation (TM-ORCH-02 — the PONR TOCTOU rule, pinned)": the execution re-validates every control callback against its own phase + PONR position on receipt (rule table: cancel/compensate/amend rejected at/past PONR or terminal; retry only in wait-for-operator; skip only in wait-for-operator or pre-PONR wait-for-completion; invalid = no-op + audit + fresh callback id, never a state change); coordinator pre-check demoted to optimization; ADR-0020 addendum records the clarification; steps 4/9 and the coordinator branches reference the rule; local test coverage adds invalid-control-command cases |
| TM-ORCH-06 | Plan/item state tampering via event payload (spoofed "completed") | B8 | L/H | Events are triggers only: the coordinator computes ready items from DSQL state (conditional `UPDATE … WHERE state='pending'`), never from event data; dedupe on `eventId` before any side effect | **Yes** — and the rule is now pinned for the coordinator's *own* events too (TM-ORCH-04, m-1124): design.md › Plan coordinator › "Envelope validation" — `source` checked against the expected component per registration, `type` against the known contracted set, unknown/malformed = permanent reject (logged + acked, never executed, never retried); own `PlanItemStateChangeEvent`/`PlanItemFalloutEvent` treated as triggers only (state re-read from DSQL); pinned in design › Integration and in all five AsyncAPI consume operations |
| TM-ORCH-07 | Amendment double-application / generation corruption | D8, revision branch | M/M | `last_applied_revision_ref` guard + unique `(plan_id, revision_ref)` + OCC-guarded `generation + 1`; sync/async share one result; duplicate notification changes nothing | **Yes** |
| TM-ORCH-08 | Mass assignment via TMF commands | B1 commands | M/M | No PATCH surface; every command body is a closed schema (`additionalProperties: false`); `fields=` is post-query projection only | **Yes** (contract) |
| TM-ORCH-09 | SQL injection via filters / `{id}` / paging | B1 reads | M/H | Parameterized SQL only (design › Security); UUID path params; `limit` ≤ 100 bounded in contract | **Yes** — verify in code review |

### Repudiation

| ID | Threat | Element | L/I | Mitigation | Covered? |
|---|---|---|---|---|---|
| TM-ORCH-10 | Unattributed fallout actions / amendments | Audit | M/M | Fallout actions carry `Idempotency-Key` + `action_comment` (audited); revision diffs stored in `orchestration_plan_revision` (actor-implicit via correlation id); every event carries `correlationid` | **Yes** |

### Information disclosure

| ID | Threat | Element | L/I | Mitigation | Covered? |
|---|---|---|---|---|---|
| TM-ORCH-11 | Secrets in step results / callback payloads / logs / events | Durable executions, outbox | M/Critical | Design: no secrets or PII in step results or callback payloads; payloads mapped by the hub, fetched inside steps; fallout payload redacted (`assert_no_secrets` before insert); M2M secret in Secrets Manager only; contained 500s; `X-Correlation-Id` substituted, never echoed raw | **Yes** — residual closed (TM-ORCH-06, m-1126): design.md › Security and IAM › "External-origin data redaction (TM-ORCH-06, pinned)" — `assert_no_secrets` runs before `external_refs` is persisted (invoke-system step) and before any callback/result payload is logged (wait-for-completion step); the hub mapping (data-only evaluation) is the control keeping secrets out of result `data` |
| TM-ORCH-12 | Model API keys returned by any API | — | — | No agents, no model profiles in this change | **N/A** |
| TM-ORCH-13 | Error responses leaking internals | B1 | L/M | TMF `Error` schema; no field carries exception text; contained 500 | **Yes** |

### Denial of service

| ID | Threat | Element | L/I | Mitigation | Covered? |
|---|---|---|---|---|---|
| TM-ORCH-14 | Flood of commands / reads | B1 | M/M | Cognito JWT required (unauthenticated requests rejected at the handler); `limit` ≤ 100; commands gated by Cedar (fail closed). No API Gateway throttling specified — same minor class as hub F-07; accepted at showcase scale behind auth | **Yes (accepted)** |
| TM-ORCH-15 | Poison message loops the coordinator | B2 | L/M | Malformed envelope = permanent reject (logged + acked); `maxReceiveCount` 5 → DLQ; dedupe claim released on transient failure | **Yes** |
| TM-ORCH-16 | Retry storms / doubled retries | Retry layering | M/M | Layered retries, never doubled (ADR-0020 §5): step retries inside the execution → SQS redelivery → fallout; a failure is retried in exactly one layer | **Yes** |

### Elevation of privilege

| ID | Threat | Element | L/I | Mitigation | Covered? |
|---|---|---|---|---|---|
| TM-ORCH-17 | SSRF via plan-item system calls | B4 | M/Critical | All outbound system traffic passes the hub's delivered SSRF guard (registered-host pinning, private/link-local/metadata ranges blocked, no redirects); orchestration holds no endpoint configuration of its own | **Yes** (delivered hub) |
| TM-ORCH-18 | Over-privileged execution roles | B6 | M/M | Per-function grants pinned (router/coordinator/plan-item/sweeper/migrations); plan-item has self-invoke on itself only and **no** `SendDurableExecutionCallback*` (it is the waiter); `cdk-nag` clean required | **Yes** — residual closed (TM-ORCH-03, m-1123): the hub's durable-completion grant is pinned in design.md › Security and IAM › "Cross-stack grant (TM-ORCH-03, pinned)" + Migration Plan step 5 — hub execution role gets `SendDurableExecutionCallbackSuccess/Failure` on the orchestration plan-item function ARN **only** (no wildcard, no other function, no `lambda:InvokeFunction`), additive IntegrationHub-stack entry, `cdk-nag` clean, deploy smoke exercises one hub-completed durable wait |
| TM-ORCH-19 | Report grants too broad / inherited by another M2M client | B5 | L/M | Design grants `manageServiceOrder`/`manageProductOrder` to the orchestration M2M client | **Resolved (TM-ORCH-05, m-1125)** — design.md › Cedar seeds: grants pinned as **named-Client** permits (`permit(principal == Client::<orchestration m2m client id>, action == …)`, never a blanket `principal is Client`; project-management T14 precedent, test-pinned); action breadth recorded — `manageServiceOrder`/`manageProductOrder` are the narrowest *delivered* actions covering `fulfillmentStatusReport` (delivered handlers gate it under the same command action), a narrower action would be an out-of-scope identity-access change |
| TM-ORCH-20 | Prompt injection / agent tool overreach | Future agent | — | No agent in this change; the future orchestration/fallout agent's side-effecting tools (retry/skip/compensate) are gated by the same `orchestrationCommand` Cedar action with confirmation turns; tool output treated as untrusted input | **Yes for this change; carry forward to the agent change** |
| TM-ORCH-21 | Event payload spoofing on the bus | B8 | M/M | Publish only through the hub boundary with the dedicated publisher bound to `sourceComponent == "orchestration"` (Cedar); consumers dedupe on `eventId`; queue producers IAM-only | **Yes** |
| TM-ORCH-22 | DLQ replay / redelivery safety | B2, own events | M/M | Dedupe on `eventId` (7-day TTL) + state guards + OCC make redelivery effect-free; execution names (`<planItemId>-g<gen>-a<attempt>`) and hub idempotency keys (`<planItemId>-a<attempt>`) make duplicate starts/completions no-ops; sweeper re-invokes are idempotent | **Yes** |
| TM-ORCH-23 | IDOR — PM sees only assigned customers | B1 | M/M | Enforced nowhere in this change's reads (token-only) | **Resolved (TM-ORCH-01, m-1121/m-1129)** — orchestration reads are no longer token-only: `viewOrchestrationData` is not granted to customerProjectManager, so a PM cannot read any orchestration plan/item/projection/fallout data; customer-scoped status is served from project-management projections row-filtered by assignment (`add-vertical-slice-ui`) |

## 4. Galaxy-specific checks (AGENTS.md §8.6)

| Check | Result |
|---|---|
| **Command-queue producer trust (m-0919 invariant)** | **Yes.** `galaxy-eventhub-orchestration` is IAM-only — `sqs:SendMessage` only to EventBridge (hub bus-rule target) from this account over TLS with an explicit non-TLS Deny; no user-facing or cross-service principal can produce; the consumer fails closed (dedupe + state guards + OCC; malformed envelope = permanent reject). Carried forward from m-1106 arbitration; honored in design › Integration and m-1119. |
| **Callback endpoint authentication (HMAC/OAuth per §8.6)** | **Yes.** System callbacks are authenticated and correlated by the hub (HMAC-SHA256, 5-minute replay window — delivered). Orchestration exposes **no** public callback endpoint; control callbacks are internal Lambda IAM (`SendDurableExecutionCallback*`). The hub's grant on the plan-item ARN is now pinned (TM-ORCH-03, m-1123 — ARN-only, no wildcard, no `InvokeFunction`). |
| **Cedar authorization for `orchestrationCommand` + fallout actions** | **Yes.** Commands (plan-build trigger, amendment, cancellation, hold/unhold, fallout actions) require the new `orchestrationCommand` action, fail closed (503 on policy outage, never access), 401/403 TMF-shaped with no state change; rejected commands publish nothing. **Reads are gated by the distinct `viewOrchestrationData` action (TM-ORCH-01, m-1121/m-1129 — resolved):** granted to order-operations/admin/internal, **not** customerProjectManager, fail closed exactly like commands. |
| **Idempotency-key scoping** | **Yes.** Shared `IdempotencyGateway`, principal-scoped (m-0015 pattern: `{handler}#{principal}#{hash(key)}` — a principal cannot retrieve another's cached result); plan building additionally keyed on the service-order id (natural key); upstream reports carry `<planId>-<signal>-<generation>` keys. |
| **Amendment/cancellation races vs PONR** | **Yes (TM-ORCH-02, m-1122 — resolved).** PONR discipline is designed in (monotonic `past_ponr`, first-completion-wins, post-PONR reported not cancelled) **and** the execution re-validates every control callback against its own phase + PONR position on receipt (pinned rule table, design › Workflows › Control-callback validation); the coordinator pre-check is an optimization, not the guarantee. The TOCTOU is closed. |
| **Prompt-injection surface (agent tool exposure)** | **Yes for this change** (no agents delivered; future tool surface gated by `orchestrationCommand` + confirmation turns + untrusted-output rule). Carry forward to the agent change (#10). |
| **Secrets in step results / logs / events** | **Yes.** No secrets or PII in step results or callback payloads; hub-mapped payloads fetched inside steps; fallout payload redacted (`assert_no_secrets`); M2M secret Secrets-Manager-only. Residual closed (TM-ORCH-06, m-1126): `assert_no_secrets` before persisting `external_refs` and before logging any callback/result payload; hub mapping is the data-only control (design › External-origin data redaction). |
| **SSRF via integration-hub calls** | **Yes.** All outbound system traffic passes the hub's delivered guard; orchestration holds no endpoint configuration. |
| **Event payload spoofing on the bus** | **Yes.** Dedicated publisher bound to `sourceComponent == "orchestration"`; events are triggers, not data sources; consumers dedupe and re-read state. Envelope validation pinned (TM-ORCH-04, m-1124): `source` vs expected component per registration + `type` vs known contracted set, unknown = permanent reject; own item events trigger-only. |
| **Mass assignment in TMF PATCH** | **N/A/Yes.** No PATCH surface; all command bodies are closed schemas (`additionalProperties: false`). |
| **DLQ replay safety (idempotency)** | **Yes.** Dedupe + state guards + OCC + idempotent execution names + hub idempotency keys make any replay effect-free. |

## 5. Findings and required fixes

| ID | Severity | Owner | Finding | Required fix | Status (re-run) |
|---|---|---|---|---|---|
| **TM-ORCH-01** (m-1121) | **major** | **product-analyst** (spec delta; design follow-up technical-designer) | Token-only reads (D14 + spec scenario "Any authenticated caller can read") let any authenticated user — including a customer PM from the shared Cognito pool — list/read every customer's plans, jobs, fallout tasks and order-status projections. Contradicts §8.6 "PM sees only assigned customers"; repeats integration-hub F-01. | Gate reads with a Cedar read action (e.g. `viewOrchestrationData`, granted to order-operations/admin/internal roles, **not** customerProjectManager) and update the spec requirement + scenario; if the Portal status screens (8b) need customer-scoped status, serve them from project-management projections (row-filtered by assignment) rather than raw orchestration reads — or record an explicit acceptance with rationale. | **RESOLVED** (m-1128, decision m-1129): spec requirement renamed "Orchestration commands and reads require orchestration authorization" with scenarios "Caller without read authorization cannot read" (403, no data) / "Caller authorized for reads can read" (200); proposal.md Authorization bullet (Portal status from project-management projections, `add-vertical-slice-ui`); design D14 rewritten + Cedar seeds `viewOrchestrationData` bullet + Migration Plan step 2; openapi contract Authorization paragraph + bearerJWT scheme + read-operation descriptions updated. Verified 2026-12-12; thread closed |
| **TM-ORCH-02** (m-1122) | **major** | technical-designer | PONR TOCTOU: the design's only defense against a cancel/amend control callback landing after the item crossed PONR is the coordinator's pre-send state check — a race the monotonic `past_ponr` fact exists to prevent. The execution would run a saga past PONR, violating the spec's "items past PONR MUST NOT be changed in place". | State in design.md (D4/ADR-0020 note) that the execution re-validates every control callback against its own phase and PONR position on receipt: `cancel`/`compensate`/`amend` rejected when at/past PONR or already completed; `retry`/`skip` accepted only in the applicable wait phase; invalid command = no-op + audit, never a state change. The coordinator pre-check stays an optimization, not the guarantee. | **RESOLVED** (m-1130): design › Workflows › "Control-callback validation (TM-ORCH-02 — the PONR TOCTOU rule, pinned)" with the rule table (cancel/compensate/amend rejected at/past PONR or terminal; retry only in wait-for-operator; skip only in wait-for-operator or pre-PONR wait-for-completion; invalid = no-op + audit + re-enter wait with fresh callback id); Risks › Callback vs control race; steps 4/9 and coordinator amendment/cancellation branches reference it; local test coverage adds invalid-control-command cases; ADR-0020 addendum. Verified 2026-12-12; thread closed |
| **TM-ORCH-03** (m-1123) | minor | technical-designer (design) → devops-engineer (CDK) | The hub's durable completion (ADR-0017 durable mode) requires the hub execution role to hold `lambda:SendDurableExecutionCallbackSuccess/Failure` on the orchestration plan-item function ARN — a cross-stack grant pinned nowhere in the Migration Plan or IAM table. | Pin the grant in the design (hub role → `SendDurableExecutionCallback*` on the plan-item function ARN only, as an additive IntegrationHub entry) so it is implemented `cdk-nag`-clean and scoped to that one ARN. | **RESOLVED** (m-1131): design › Migration Plan step 5 + Security and IAM › "Cross-stack grant (TM-ORCH-03, pinned)" — hub execution role, `SendDurableExecutionCallbackSuccess` + `Failure` on the orchestration plan-item function ARN only (no wildcard, no other function, no `lambda:InvokeFunction`), additive IntegrationHub-stack entry, `cdk-nag` clean, deploy smoke exercises one hub-completed durable wait. Verified 2026-12-12; thread closed |
| **TM-ORCH-04** (m-1124) | minor | technical-designer (design) → backend-developer (implementation) | "Malformed envelope = permanent reject" is stated but the validation rule is not pinned: `source` vs the expected component per registration, `type` vs the known set; and the trigger-only rule (re-read state from DSQL, never trust event payload data) is stated for service orders but not for the coordinator's own item events. | Pin both rules in design › Integration: validate `source` + known `type`, unknown → permanent reject (logged + acked, never executed); the coordinator treats its own `PlanItemStateChangeEvent`/`PlanItemFalloutEvent` as triggers only. | **RESOLVED** (m-1132): design › Plan coordinator › "Envelope validation (TM-ORCH-04, pinned)" (source vs expected component per registration — `urn:galaxy:service-ordering` / `urn:galaxy:product-ordering` / `urn:galaxy:orchestration`; type vs known contracted set; unknown/malformed = permanent reject, never executed, never retried) + trigger-only rule extended to own events; same rule in design › Integration; all five AsyncAPI consume operations carry the wording. Verified 2026-12-12; thread closed |
| **TM-ORCH-05** (m-1125) | minor | technical-designer | Report grants `manageServiceOrder`/`manageProductOrder` are broad management actions and are not pinned to a named client. | Use the narrowest delivered action that covers `fulfillmentStatusReport` (or record why the broad action is minimal), and pin the grants as **named-Client** permits bound to the orchestration M2M client id (project-management T14 precedent — never a blanket `principal is Client`). | **RESOLVED** (m-1133): design › Cedar seeds › "Report grants (TM-ORCH-05, pinned)" — named-Client permits `permit(principal == Client::<orchestration m2m client id>, action == …)`, never a blanket `principal is Client` (T14 precedent, test-pinned); action breadth recorded — `manageServiceOrder`/`manageProductOrder` are the narrowest *delivered* actions covering the report path (delivered handlers gate `fulfillmentStatusReport` under the same command action); Migration Plan step 2 carries the wording. Verified 2026-12-12; thread closed |
| **TM-ORCH-06** (m-1126) | minor | technical-designer (design) → backend-developer (implementation) | The no-secrets rule covers step results and fallout payloads, but `orchestration_plan_item.external_refs` (jsonb, written from hub/external-system callback data) and the checkpointed `{kind: result, data, error}` payload are not explicitly covered by a redaction check. | State that `assert_no_secrets` runs before persisting `external_refs` and before logging any callback/result payload; the hub mapping (data-only evaluation) is the control keeping secrets out of result data. | **RESOLVED** (m-1134): design › Security and IAM › "External-origin data redaction (TM-ORCH-06, pinned)" — `assert_no_secrets` before the item row is updated with hub-returned refs (invoke-system step) and before any callback/result payload is logged (wait-for-completion step); hub mapping (data-only evaluation) is the control keeping secrets out of result `data`. Verified 2026-12-12; thread closed |

### Mitigations verified as sufficient (no action)

- Producer-trust invariant on the delivery queue (m-0919/m-1106/m-1119): IAM-only, EventBridge-only `SendMessage`, TLS + explicit Deny, fail-closed consumer.
- Callback authentication: hub-owned HMAC + 5-min replay window + exactly-once correlation store; control callbacks internal-only, closed Pydantic validation, first-completion-wins.
- `orchestrationCommand` Cedar gate on all commands, fail closed; rejected commands publish nothing.
- Idempotency: principal-scoped gateway, natural keys (service order id, `<planItemId>-a<attempt>`, `<planId>-<signal>-<generation>`), idempotent execution names, idempotent upstream reports (409 → redelivery, never fatal).
- PONR discipline at the coordinator level (monotonic `past_ponr`, post-PONR reported not cancelled, follow-on items or TMF-shaped rejection) — and now at the execution level too (TM-ORCH-02 resolved: the control-callback validation rule table makes the execution the guarantee).
- SSRF: hub guard only; orchestration holds no endpoint configuration.
- Secrets: Secrets-Manager-only M2M secret; no secrets in step results/callback payloads; fallout redaction; contained errors; correlation ids substituted.
- Event spoofing: dedicated publisher bound to `sourceComponent == "orchestration"`; events as triggers; dedupe on `eventId`.
- DLQ/redrive safety: dedupe + state guards + OCC + idempotent names/keys.
- Mass assignment: no PATCH; closed command schemas.
- Retry layering: never doubled (ADR-0020 §5).

## 6. Verdict

**PASS (re-run, final).** All six findings (TM-ORCH-01…06; board threads m-1121…m-1126) are
verified fixed against the delivered artifacts and the threads are verified + closed by the
raiser. The re-review of the fix cycle's new surface (§7) found no new blocker or major issue —
one non-blocking observation (OBS-1). The initial verdict of 2026-12-12 was CHANGES_REQUESTED
(2 major, 4 minor); it is superseded by this section.

## 7. Re-review of the fix cycle's new surface (2026-12-12)

The remediations introduced new design surface; each was reviewed as new input, not just the
six fixes:

1. **D14 rewrite (`viewOrchestrationData`)** — sound. The read gate covers *every* read on the
   TMF701 surface and the `falloutTask` resource (design D14 + Cedar seeds + Migration Plan
   step 2); the OpenAPI contract carries a global `security: bearerJWT` (no unauthenticated
   endpoint exists in the contract — checked all 14 paths) and the bearerJWT scheme description
   plus the read-operation descriptions state the Cedar requirement; fail-closed semantics
   (VP outage → 503, never access) match the command gate. The spec requirement is normative
   over all reads, so the gate cannot be narrowed by an individual operation description.
2. **Control-callback validation rule table** — sound. The execution is the authoritative state
   machine; every command class has an explicit accept-window and reject condition; invalid =
   no-op + audit + re-enter the same wait with a fresh callback id (no state change, item keeps
   waiting). "At PONR" is checkable in-execution (current step is the PONR-flagged step, from
   `load-context`); "past PONR" is the monotonic fact. The re-enter-with-fresh-callback-id path
   is internal-only (control callbacks require `SendDurableExecutionCallback*`, held only by
   router/coordinator on the plan-item ARN), so it is not an attacker-reachable DoS vector.
   Note (non-security, fail-closed by design): `amend` is accepted only in pre-PONR
   wait-for-completion, so an amendment landing while an item is in fallout is rejected as a
   no-op — safe (never a saga past PONR); the functional handling of amendments against
   fallout items is the coordinator's concern, not a threat.
3. **Envelope validation + trigger-only own events** — sound. Source URNs match the AsyncAPI
   contract (`urn:galaxy:service-ordering` / `urn:galaxy:product-ordering` /
   `urn:galaxy:orchestration`); permanent reject is logged + acked, never retried (no DLQ
   loop); the trigger-only rule now covers the coordinator's own events, closing the
   self-event spoofing surface on the shared delivery queue on top of the m-0919/m-1106
   producer-trust invariant.
4. **Cross-stack grant pinning (TM-ORCH-03)** — sound. ARN-only, no wildcard, no
   `lambda:InvokeFunction`, additive IntegrationHub-stack entry, `cdk-nag` clean required,
   deploy smoke proves the grant. devops-engineer implements; verify at code/deploy review.
5. **Named-Client report grants (TM-ORCH-05)** — sound. Named-Client permits per the T14
   precedent with a test pinning the form; the action-breadth rationale (narrowest *delivered*
   action) is recorded and honest about scope.
6. **Redaction path (TM-ORCH-06)** — sound. `assert_no_secrets` before persisting
   `external_refs` and before logging any callback/result payload; the hub's data-only mapping
   is the upstream control. backend-developer implements; verify at code review.
7. **Contract updates** — `contracts/openapi/orchestration.yaml` (Authorization paragraph,
   bearerJWT scheme, read-operation descriptions) and `contracts/asyncapi/orchestration.yaml`
   (all five consume operations carry the validation + permanent-reject wording; own-event
   channels carry the trigger-only rule) are consistent with the design.
   `npx openspec validate add-orchestration --strict` passes (re-run 2026-12-12).

### OBS-1 (non-blocking observation, no board thread)

Four read operations (`retrieveProcessFlow`, `listJob`, `retrieveJob`, `retrieveFalloutTask`)
do not repeat the `viewOrchestrationData` requirement in their own operation descriptions
(only `listProcessFlow`, `listFalloutTask` and `retrieveOrderStatus` do; the bearerJWT scheme
description and the global spec requirement cover the rest). This is a documentation-consistency
nit, not a security gap — the normative sources (spec requirement, design D14, scheme
description) unambiguously gate **all** reads. backend-developer may align the remaining
operation descriptions during implementation; no fix required for this stage.

Also noted: design.md › UI carries a small wording typo ("reads reads gated by") — cosmetic,
no action.
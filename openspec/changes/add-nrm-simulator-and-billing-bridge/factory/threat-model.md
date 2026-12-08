# Threat model: add-nrm-simulator-and-billing-bridge (FULL STRIDE — post-build)

Mode: `threat-model` (post-build expansion of the lean pre-build sketch, per the
fast track). This file supersedes the 11-threat lean sketch (kept below in
summary form as the provenance of the STRIDE rows). Inputs: `design.md`
(combined HLD+LLD, D1–D13, §11), `proposal.md`, `specs/billing-bridge/spec.md`
(28 scenarios), `specs/simulators/spec.md` (16 scenarios), AGENTS.md §7/§8.6,
`galaxy-integration-hub` skill. Precedents: inventory-sync (TM-IS-01…04
split-secret topology), CPQ simulator (TM-CPQ-01 `url_guard`, m-0329 queue
trust), m-0778 (billingAccountId verbatim audit).

Companion artifact: `factory/review-security.md` (the security code review of
the delivered build against this model).

## 1. Assets and data classification

| Asset | Classification | Where | Notes |
|---|---|---|---|
| Billing instructions (charge start/stop, order-item + billing-account refs) | Business-confidential | DSQL `billing_instruction` | No PII in the walking skeleton; audit-relevant (no TTL) |
| Billing-state projection + fallout queue | Business-confidential | DSQL `billing_state`, `billing_fallout` | Ops-visible; fallout `reason` carries classified hub errors only |
| Charge state in the billing system | **Money-affecting** | NRM (simulator now; live later) | A double charge or a missed stop is a revenue defect — the change's core integrity property |
| NRM connector API key | Secret — Secrets Manager only | `galaxy/dev/nrm-simulator/api-key` + hub-managed mirror `galaxy/dev/integration-hub/registry/nrm-simulator/api-key` | ARN references only; hub reads it to authenticate; simulator reads its own copy |
| Receiver callback HMAC secret | Secret — Secrets Manager only | `galaxy/dev/billing-bridge/callback-hmac` | **TM-IS-01:** held only by the hub (signs) and the API function (verifies) |
| Registry-entry callback HMAC secret | Secret — Secrets Manager only | `galaxy/dev/integration-hub/registry/nrm-simulator/callback-hmac` | The simulator signs its callback to the hub with this; it NEVER holds the receiver secret |
| M2M client secret | Secret — Secrets Manager only | `galaxy/dev/billing-bridge/m2m-client-secret` | Read by API + consumer + sweeper roles (scoped); never logged/cached/returned |
| Events (`BillingInstructionStateChangeEvent`, `CustomerBillStateChangeEvent`) | Business-confidential | EventBridge bus via `billing_bridge_outbox` | `assert_no_secrets` (py-common `OutboxWriter`) before every row; TMF resource shape only |
| Simulator run state (charges, history, idempotency records) | Ephemeral, demo-only | DynamoDB `nrm-simulator-state` (TTL 7 d on charge/record rows) | Simulator-owned; nobody else reads it; NOT a production path |

## 2. Trust boundaries and entry points

| Boundary / entry point | AuthN | AuthZ | Notes |
|---|---|---|---|
| `POST /tmf-api/billingBridgeManagement/v5/billingInstruction` (sync create) | Cognito JWT (handler-side; audience = PKCE web client + submitter client id) | Cedar `submitBillingInstruction` (fail-closed) + `Idempotency-Key` required | Order-operations users + the pinned submitter system client |
| `POST …/{id}/cancel` | JWT | Cedar `manageBillingInstruction` | Guarded `accepted → cancelled` only |
| `POST …/{id}/retry` | JWT | Cedar `manageBillingInstruction` **+ user principal with order-operations** (handler-side `cognito:groups`) | A machine never retries a failed instruction |
| `GET …/billingInstruction|billingState|billingFallout` | JWT | auth-only (no Cedar) | Customer scoping arrives with changes 19–23 — recorded residual |
| `POST /callbacks/billing-bridge` (callback receiver) | **HMAC-SHA256** over `"<timestamp>.<body>"`, 5-min replay window, constant-time compare | — | The one deliberately JWT-free route; the HMAC is its authentication |
| SQS intake queue (async entry) | **IAM-only** — `sqs:SendMessage` from the dedicated submitter role (trust = account root) | none on the message (no caller token) | Accepted trust gap (threat T-10 below); queue policy scoped to the queue ARN |
| Hub seam `POST {GALAXY_HUB_URL}/invoke` + `/poll` + registry read | M2M bearer (dedicated client; three Cedar bindings) | `viewIntegrationSystem` (read), `publishEvent` (pinned to `sourceComponent == "billing-bridge"`) | Fixed stack-config URL — no caller-supplied URL |
| Product-catalog read | M2M bearer | auth-only read | Fixed stack-config URL |
| Event publish (hub boundary) | M2M bearer | publish binding | ADR-0001: the only write path to the bus |
| NRM simulator data API `/v1/...` | `X-Api-Key` (constant-time compare vs Secrets Manager value) | — | The registry entry's key; vendor-style 401 on miss |
| NRM simulator control API `/_sim/nrm/...` | Cognito JWT (PKCE audience) | delivered `admin` role (handler-side, fail-closed) | Scenario switching, reset, seed, charge history — demo-only surface |
| Simulator → hub callback receiver | HMAC with the **registry entry's** callback secret | — | Exactly like a real system would |
| Reconciliation sweeper (Scheduler → Lambda) | function ARN invocation | acts on committed state; no JWT/VP/SQS | Guarded transitions only; never creates or cancels |

Out of scope for this change (seams noted): no UI, no agents/MCP tools, no
durable executions (D6 — plain Lambdas + sweeper), no PATCH surface (no
mass-assignment vector), no customer-scoped reads yet.

## 3. STRIDE table

Likelihood/impact: L = low, M = medium, H = high (showcase deployment, dev
environment, no real customer data yet). "Design covers" = the design already
specifies the mitigation (with the design.md ref); verified-in-build is
recorded in `review-security.md`.

| # | Threat (STRIDE) | Affected element | L/I | Required mitigation | Design covers |
|---|---|---|---|---|---|
| T-1 | **S** — Unauthorized charge start/stop: any token holder creating or cancelling instructions | create/cancel/retry routes | M/H | Handler-side JWT + fail-closed Cedar `submitBillingInstruction` / `manageBillingInstruction` (deny → 403 + audit; VP down → 503, never allow); retry additionally requires a user principal (handler-side `cognito:groups` — a machine never retries); reads auth-only | Yes — D10, §5.1, §11 |
| T-2 | **T** — Double-charge on retry/redelivery: same instruction submitted twice (sync + async under different principals), sweeper re-dispatch, redelivered confirmation applied twice | accept handler, hub seam, simulator | M/**H** | Three layers, all required: (a) DSQL `UNIQUE(idempotency_key)` cross-entry/cross-principal guard; (b) hub principal-scoped idempotency wrap (failed results do not consume the key); (c) billing-system idempotency (simulator `IDEM#` records + `CHARGEIDX#orderitem#` duplicate-start guard). Confirmations idempotent by construction: guarded `UPDATE … WHERE state='sent'`, `rows_affected=0` → no-op. **Retries never use a new key** | Yes — D3, D7, §2, §3.4, §9.3 |
| T-3 | **T** — PONR violation: charge mutation past dispatch (cancelling a dispatched instruction, mutating a confirmed charge) | cancel route, confirmation path | M/H | PONR is dispatch: cancel is a guarded `accepted → cancelled` only; `sent`/`confirmed`/`failed` → 409 `PastPointOfNoReturn`, instruction unchanged; post-confirmation cancellation is a **new charge-stop instruction** (its own key); charge-stop requires an `active` billing state (else 409 `StateConflict`) | Yes — D8, §3.2 step 4 |
| T-4 | **S** — Callback spoofing: forged confirmations to `POST /callbacks/billing-bridge` | callback receiver | M/**H** | HMAC-SHA256 over `"<timestamp>.<body>"`, 5-minute replay window, constant-time compare, closed payload model, unknown external ref → 404 + log. **Split-secret topology (TM-IS-01):** receiver secret read only by the API function's role (TM-IS-04 — not on consumer/sweeper); the simulator signs to the hub's receiver with the registry entry's callback secret and never holds the receiver secret — no external system can forge a confirmation | Yes — D11, §5.4, §11, §10 IAM |
| T-5 | **T** — Callback replay: a captured valid confirmation re-sent | callback receiver | L/M | 5-minute replay window (±300 s); redelivery past the window → 401; even inside the window the guarded transition makes a replay a no-op (already `confirmed`) | Yes — §5.4, §3.4 |
| T-6 | **I** — Tampering with instruction state outside the state machine | repository transitions | L/H | Every state change is one atomic guarded `UPDATE … WHERE id = %s AND state = <expected>`; a lost race is a clean no-op or 409 — never a double projection change or double event; parameterized SQL only | Yes — §2, §3.1 |
| T-7 | **R** — Repudiation: who started/stopped a charge | instruction rows, events | M/M | Audit: `system_id` stamped at dispatch, `billingAccountId` recorded **verbatim** (m-0778), `confirmation_id`, timestamps, one event per committed transition with correlation id; TMF630 resource carries the full audit shape | Yes — §2, D9, m-0778 |
| T-8 | **D** — Denial of service on the billing edge | API, queue, sweeper | M/M | Stage throttle (100 rps / 50 burst); bounded pages (sweeper batch 50, limit ≤ 1000); bounded retry policy (5 attempts, backoff cap 5 min); DLQ after 5 receives; fail-closed 503 on hub/VP unavailability (no instruction, no partial state) | Yes — §10, §3.3, §7 |
| T-9 | **E** — Elevation of privilege: machine retries a failed instruction; a non-order-operations user cancels | retry/cancel routes | M/M | Retry requires a **user principal** holding order-operations (handler-side check — Cedar alone would admit the submitter client); cancel gated by `manageBillingInstruction`; VP deny → 403 + audit, VP down → 503 | Yes — D10, §5.1 |
| T-10 | **S** — Async channel trust gap: a principal with `sqs:SendMessage` submits instructions under any idempotency key (no caller token on messages) | intake queue, consumer | L/M | **Accepted for the showcase** (design Risks; inventory-sync m-0329 precedent): the queue policy is the control — `SendMessage` only from the dedicated submitter execution role, scoped to the queue ARN (never a wildcard); consumer role Receive/Delete only; SSL-only on the queue. Submitter role trust = account root (dev harness) — **change 6 revisits the trust scope**. Recorded so this model re-examines it: accepted residual, not a build defect | Yes (accepted) — Risks, §6, §11 |
| T-11 | **I/E** — SSRF: outbound NRM calls, the simulator's admin-configurable `callbackUrl`, any caller-supplied URL | hub seam, simulator | M/H | The bridge fetches **no caller-supplied URL** — the only outbound calls are fixed hub/publish/catalog URLs from stack config; the hub's delivered SSRF guard covers the simulator/live target (invoke + poll status path). The simulator's `callbackUrl` uses the CPQ `url_guard` pattern at **config-write AND every send** (https-only; private/loopback/link-local/metadata/unique-local rejected; redirects not followed; resolution failure fails closed). Residual DNS TOCTOU bounded by the admin-only surface (TM-CPQ-01 residual) | Yes — §11, §9.3, Risks |
| T-12 | **I** — Secret leakage: credentials in code, env files, logs, events, error bodies, step results, the repo | all functions | M/**H** | Secrets Manager ARNs only; `assert_no_secrets` on every outbox envelope before the row is written; M2M token/secret never logged, cached or returned (error paths name only the exception type); `last_error`/fallout `reason` carry classified hub errors, never raw payloads; `X-Correlation-Id` substituted, never echoed raw; secrets grep clean at review | Yes — §8, §11, §12 |
| T-13 | **T** — Input validation / mass assignment on TMF666/678 bodies | all boundaries | M/M | Closed Pydantic models (`extra=forbid`) at every boundary; contract `additionalProperties: false` (Schemathesis exercises it); `kind` enum; per-kind required-field rules (charge-start needs billingAccount + chargeStartDate + productSpecification; `externalChargeRef` never accepted on charge-start); parameterized SQL only; no `eval`/`exec`; JSONata mappings run data-only with a time limit (delivered hub); no PATCH surface in this change | Yes — §3.2, §13, §4.3 |
| T-14 | **S** — Billing-account reference integrity: a submitter charges against an account party-account does not know | accept handler | M/M | **Decision (m-0778, resolved in this model): option (b) — accepted showcase risk.** party-account is the source of truth; Galaxy does not own the account. The build records the submitted `billingAccountId` **verbatim** for audit (never invented, normalized or mutated — verified in `accept.py`, `instruction_to_resource`, event bodies). The submitter is a trusted, Cedar-gated system caller. Option (a) (verify via a party-account read at submission) is **deferred**: it adds a dependency + failure mode for a showcase whose submitter is trusted; revisit when a UI/agent surface makes the submitter less trusted (changes 19–23). The build must not invent or mutate the reference — verified | Yes (decision recorded) — Risks, m-0778 |
| T-15 | **E** — Simulator becomes a production path: the admin control API (scenario switching, reset, seed) or resettable charge history reachable in a real flow | NRM simulator | L/H | Control API `/_sim/nrm/*` admin-Cognito-JWT protected (delivered `admin` role, no new Cedar policy); data API behind the registry `X-Api-Key`; simulator deployed only to dev; registry `mode: simulator` — the live swap is the demo moment, configuration-only; the simulator shares no state table with the bridge; it publishes no hub events and holds no M2M client | Yes — D11, §9.1, §9.3 |
| T-16 | **T** — Least-privilege IAM breach: one function's role reading another's secrets or resources | all roles | M/H | Three functions with different secret scopes: API fn (receiver secret + M2M secret + idempotency table), consumer (M2M secret only), sweeper (M2M secret only), migration (DSQL only), hub_caller seed (DSQL only), simulator (its API key + registry callback secret only — never the receiver secret). `cdk-nag` clean; no wildcard secret/queue/table scopes (trailing wildcards confined to the two secret paths, acknowledged) | Yes — §10 IAM grants (TM-IS-04) |
| T-17 | **D** — Sweeper/queue abuse: DLQ redrive or sweeper re-run double-applying effects | sweeper, DLQ | L/M | The sweeper is idempotent by construction: every action is a guarded transition or an idempotent hub call (same key); it never creates or cancels instructions; DLQ redrive re-runs the same accept handler under the UNIQUE guard; consumers dedupe on `eventId` | Yes — §7, §2.4 |
| T-18 | **I** — Event payload leakage: secrets or PII in event bodies | outbox, bus | L/M | `assert_no_secrets` before every outbox row; event bodies are the contract's TMF resource shape only (ids, states, refs, timestamps); `failed` announced through the instruction event carrying the classified reason | Yes — D9, §8 |
| T-19 | **S** — Registry-resolution spoofing: a hostile registry entry redirecting dispatch | D4 resolution | L/M | Resolution goes through the hub management API (save-time validation + audit trail — a hand-written DSQL insert would bypass both); the `viewIntegrationSystem` grant is a named-Client read-only permit; zero/ambiguous entries fail closed (400, no instruction); the resolution result (`system_id`) is stamped on the instruction at dispatch so a later registry switch cannot redirect an in-flight instruction | Yes — D4, §4.2 |
| T-20 | **T** — Prompt injection / agent tool overreach | none in this change | — | No agents, no MCP tools, no UI in this change (seams noted: the instruction API is the future tool surface; the billing agent lands with roadmap #12). When that change lands, tool outputs/documents must be treated as untrusted and side-effecting tools permission-gated through identity-access | N/A — recorded seam |

## 4. Galaxy-specific checks

| Check | Result |
|---|---|
| **SSRF via registry URLs** (allowlist; block private, link-local, metadata ranges) | The bridge fetches no caller-supplied URL (fixed stack-config targets only); the hub's delivered SSRF guard covers the registry-resolved target; the simulator's `url_guard` blocks 127/8, 10/8, 172.16/12, 192.168/16, 169.254/16 (IMDS), fc00::/7, ::1, fe80::/10 at config-write AND every send, https-only, redirects not followed, resolution failure fails closed. Residual DNS TOCTOU bounded by the admin-only surface (recorded, TM-CPQ-01 precedent). Note: CGNAT 100.64.0.0/10 is not in the design's blocked list nor the guard's — consistent with the delivered CPQ precedent; recorded as an accepted residual |
| **Callback spoofing** (HMAC or OAuth, replay protection) | HMAC-SHA256 over `"<timestamp>.<body>"`, ±300 s replay window, `hmac.compare_digest` (constant-time), closed payload model, unknown ref → 404 + log; split-secret topology TM-IS-01/04 as built (IAM assertions in the jest stack tests) |
| **IDOR** (a PM sees only assigned customers, enforced by Verified Permissions) | N/A in this change — no customer-scoped reads yet (reads are auth-only; customer scoping arrives with changes 19–23). Recorded as a revisit point, not a defect |
| **Prompt injection through tool outputs/documents; agent tool overreach** | N/A — no agents/MCP tools in this change (seam recorded, T-20) |
| **Secrets in durable step results, logs or events** | No durable executions in this change (D6); `assert_no_secrets` on every outbox envelope; M2M secret never logged/cached/returned; `last_error` carries classified errors only; secrets grep clean over `services/billing-bridge` + `simulators/nrm` at review |
| **Mass assignment in TMF PATCH** | No PATCH surface in this change; closed Pydantic models (`extra=forbid`) + contract `additionalProperties: false` on every body; `state`/`id`/`attempts` in a create payload are rejected (400 naming the key) |
| **DLQ replay safety (idempotency)** | DLQ redrive re-runs the same accept handler: the `UNIQUE(idempotency_key)` guard makes a replay a duplicate-key no-op (original result returned); the consumer acks permanent rejections and redelivers only transient ones (maxReceiveCount 5 → DLQ); the sweeper's actions are guarded transitions or same-key idempotent hub calls |

## 5. Accepted residuals (recorded, not build defects)

1. **Async channel trust gap (T-10):** the SQS queue is IAM-only; messages
   carry no caller token; the submitter role's trust is account root (dev
   harness). Accepted for the showcase; **change 6 revisits the trust scope**.
2. **billingAccountId unverified against party-account (T-14/m-0778):**
   accepted as an audit-recorded verbatim reference; option (a) deferred to a
   change where the submitter is less trusted.
3. **Reads are auth-only (no customer scoping):** revisit with changes 19–23.
4. **url_guard CGNAT gap + DNS TOCTOU:** consistent with the delivered CPQ
   precedent; bounded by the admin-only surface.
5. **Simulator API-key in-memory cache (300 s TTL):** the value is read from
   Secrets Manager at run time and cached per warm environment (rotation
   picked up within the TTL); never logged or returned. Recorded, accepted
   (the CPQ precedent caches the same way).

## 6. Provenance — the lean pre-build sketch (11 threats)

The pre-build sketch (committed `da8641f`) listed threats 1–11: unauthorized
charge start/stop (→ T-1), double-charge (→ T-2), PONR violation (→ T-3),
callback spoofing/replay (→ T-4/T-5), SSRF (→ T-11), secret leakage (→ T-12),
input validation/mass assignment (→ T-13), billing-account reference
integrity (→ T-14, decision resolved here), simulator-as-production-path
(→ T-15), async channel trust gap (→ T-10, accepted), least-privilege IAM
(→ T-16). Every sketch mitigation is carried into the STRIDE rows above and
verified in the build by `factory/review-security.md`.

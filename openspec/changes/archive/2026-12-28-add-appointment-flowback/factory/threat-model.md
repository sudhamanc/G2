# Threat model — add-appointment-flowback

Stage: threat-model · Agent: security-reviewer · Date: 2026-12-16
Inputs: `proposal.md`, `specs/{project-management,integration-hub}/spec.md`,
`design.md` (HLD + LLD), `contracts/openapi/integration-hub.yaml` (v1.2.0),
`contracts/asyncapi/integration-hub.yaml` (new), `contracts/openapi/project-management.yaml`
(v1.4.0), board m-1744 (LLD D1–D12), m-1523 (HLD), AGENTS.md §7/§8.6.
Baseline: AGENTS.md §7 (AWS constraints) and §8.6 (security).

## 1. Assets and data classification

| Asset | Where it lives | Classification | Notes |
|---|---|---|---|
| Customer project / site references (`projectRef`, `siteRef`) | notification payloads, `hub_outbox.payload`, `project_appointment` | Business-confidential | Internal identifiers; never credentials |
| Appointment data: time windows, place, participants (id, role, **display name**), category | mapped event payloads, `project_appointment` | Business-confidential (same class as delivered appointments) | Display names are the only person-adjacent data; no PII beyond that (design › Security) |
| Per-entry callback HMAC secrets | Secrets Manager `galaxy/dev/integration-hub/registry/<systemId>/callback-hmac` (delivered namespace) | **Secret** | ARN-referenced only; never in code, logs, events, audit rows |
| Hub publisher M2M secret | Secrets Manager `galaxy/dev/integration-hub/m2m-client-secret` (new, additive scope) | **Secret** | Component M2M identity; Secrets Manager only |
| OAuth bearer tokens (oauth-bearer entries) | request headers, transient | **Secret (transient)** | Verified against the pinned token endpoint; never stored, never logged |
| Raw vendor notification bodies | request bodies; **only a SHA-256 `payload_hash` is stored** (`hub_notification`) | Business-confidential | Full bodies are never logged, never enter events or audit rows (delivered hub pattern) |
| Order data | — | n/a | Deliberately decoupled: no `orderid` extension, no jeopardy roll-up, no durable executions in this change |
| Model API keys | — | n/a | No agent/model work in this change |

## 2. Trust boundaries and entry points

| # | Boundary / entry point | Direction | Authentication | New in this change? |
|---|---|---|---|---|
| TB-1 | **`POST /notifications/{systemId}`** (hub API Gateway HTTP API → hub router) | External system → hub | Per-entry callback verification, verbatim from the delivered receiver: HMAC-SHA256 over `"<X-Galaxy-Timestamp>.<raw body>"`, constant-time compare, 5-minute replay window (`REPLAY_WINDOW_S = 300`, absolute — future stamps also rejected, verified in `services/integration-hub/src/integration_hub/receiver.py`), **or** OAuth bearer verified against the entry's pinned `tokenUrl` through the SSRF guard. Never user tokens, never anonymous. | **Yes — the only new inbound surface** |
| TB-2 | Hub → event-hub publish boundary (`POST /publish`) | hub → platform | M2M bearer (dedicated `integration-hub` publisher client) + Cedar `publishEvent` bound to `context.sourceComponent == "integration-hub"`; boundary `SOURCE_RE = ^urn:galaxy:[a-z0-9-]+$` (verified in `services/event-hub/src/event_hub/publish.py`) | Yes — hub becomes a producer for the first time (scoped, ADR-0030) |
| TB-3 | Bus → PM flowback queue (`project-management-flowback` + DLQ) | platform → PM | IAM (bus rule source-prefix match, ESM); consumer dedupes on `data.eventId` | Yes (new queue/consumer; delivered pattern) |
| TB-4 | CPM → PM API (`/tmf-api/projectManagement/v5`) | User → platform | Delivered Cognito JWT + Cedar `readProjectData` / `manageProjectData` row-filter, fail closed | No — unchanged (D11) |
| TB-5 | Integration engineer → hub management API (registry `inbound` declaration, `notification` mapping authoring/activation) | Internal user → hub | Delivered management JWT + Cedar; mapping lifecycle `proposed → active → retired`, human activation | Additive fields only; the actor is a **trusted internal author** — vendor payloads are data, never expressions |

Explicitly **not** a boundary: the notification path makes **no outbound calls**
and fetches **no caller-supplied URL** — the SSRF guard has no surface on TB-1
beyond the delivered OAuth-leg pinning (design D1 / Integration table).

## 3. STRIDE table

Likelihood/impact are showcase-scale judgments (public ingress, no real
external systems wired yet, but the design must hold for live onboarding).
"Covered by design" cites the design.md location that pins the mitigation.

| ID | Threat (STRIDE) | Affected element | L / I | Required mitigation | Covered? |
|---|---|---|---|---|---|
| S-1 | **Forged notification** — attacker without the entry secret posts a booking/reschedule to `/notifications/{systemId}` | TB-1 → hub router | M / M | Per-entry HMAC (constant-time) or pinned OAuth bearer verified **before** any mapping, transaction or publish; failure → 401, nothing mapped/published | **Yes** — D1, LLD Entry 1 step 3, contract `receiveNotification` processing order; fail-closed (absent signature rejected pre-mapping) |
| S-2 | **Replayed captured notification** — a valid signed delivery captured and resent | TB-1 | M / M | Two layers: 5-minute signature window (absolute, future stamps rejected) **and** the dedupe triple `(system_id, external_ref, notification_id)` unique key — a replay inside the window hits the dedupe branch, acks `200 duplicate`, publishes no second event | **Yes** — D4, LLD Entry 1 step 7 dedupe-hit branch; three independent layers incl. consumer `eventId` dedupe (design › Security › Replay) |
| S-3 | **Hub impersonates another component** when publishing (spoofed `source`) | TB-2 | L / H | Cedar `publishEvent` permit binds the hub publisher client to `sourceComponent == "integration-hub"`; boundary `SOURCE_RE` + caller↔component binding (TM-01 pattern, billing-bridge precedent); a component can only publish as its own source | **Yes** — D3, LLD › Security and IAM item 2 (`name/integrationHubPublishBinding`); verified the boundary code enforces both |
| S-4 | **Forged hub event injected on the bus** (bypassing the hub) | TB-2/TB-3 | L / M | Bus writes only through the M2M + Cedar publish boundary (delivered); no other producer path exists | **Yes** — delivered platform; asyncapi contract states events are written only through the boundary |
| S-5 | **User-token substitution** — a Cognito user JWT accepted on the ingress route | TB-1 | L / M | Route uses the callback-receiver auth config, **not** the management JWT/Cedar path; "never user tokens" pinned in contract + design (delivered TM-IH-03 extends to the route) | **Yes** — D1, LLD Entry 1, contract security schemes |
| T-1 | **Payload tampering in transit** | TB-1 | L / M | HTTPS + HMAC covers the raw body (canonical string includes `<raw body>`) | **Yes** — delivered rule reused |
| T-2 | **Forced backward / terminal state transition** on an external appointment (e.g. `completed → confirmed`, reschedule of a completed visit) | PM flowback policy | M / M | Forward-only TMF646 machine; backward → reject `state-transition-not-allowed` + audit; terminal reschedule → reject `terminal-reschedule-not-allowed`; create with terminal initial state → reject `initial-state-not-allowed`; record UNCHANGED, no event, audited in-txn | **Yes** — D7, LLD Handlers › 3 transition table; policy is a pure module re-validated against committed state inside the txn (OCC-safe) |
| T-3 | **Two writers on one record** — native PATCH/cancel mutating an externally sourced appointment | PM PATCH handler | M / M | D8 guard: `source == "external"` → 409 `StateConflict` after the Cedar decision, before any transaction; commits nothing, publishes no event; `source` immutable for the row's lifetime so the probe-read is sound | **Yes (design)** — D8, LLD Handlers › 4. *Minor traceability gap: no ADDED spec requirement (finding tm-1)* |
| T-4 | **Mass assignment** — PATCH setting the additive `source`/`sourceSystemId`/`sourceExternalRef` fields on a native record | PM PATCH handler | L / M | Fields are `readOnly` in the contract; the delivered closed Pydantic patch model governs accepted fields; external records are refused outright (T-3) | **Design-level yes; verify at code review** (finding tm-3) |
| T-5 | **Mapping tampering / rogue mapping** — a `notification` mapping that mis-maps or exfiltrates | TB-5, JSONata | L / M | Mappings are authored/activated only by integration engineers through the delivered management API (JWT + Cedar), versioned `proposed → active → retired`, human activation; JSONata is the delivered compile-validated, **data-only**, time-limited evaluator — vendor payloads are data, never expressions | **Yes** — D2, delivered mapping machinery reused unchanged |
| R-1 | **Repudiation of an accepted/rejected notification** | `hub_notification`, `project_flowback_rejection` | L / M | Append-only audit: every delivery gets a row (accepted / rejected_mapping) with `payload_hash` + correlation id; every PM-side rejection gets an audit row with the closed `reason_code` set + event id + correlation id; unique `event_id` key makes rejections idempotent | **Yes** — migrations 0017/0018, 0119–0121; D9/D10 |
| I-1 | **Unassigned PM reads another customer's external appointments** | PM list/get | M / M | Delivered `readProjectData` row-filter + per-item decisions, fail closed; external rows are ordinary rows in `project_appointment`; zero new policy (D11) | **Yes** — D11; spec scenario "Unassigned PM 403" |
| I-2 | **Secrets in logs, events, audit rows or step results** | all new stores | L / H | `assert_no_secrets` guards every outbox and audit row before write (delivered); full vendor bodies never logged (redacted summary + hash); raw payload never enters the envelope — only the mapped, closed-model-validated shape; no durable steps exist in this change (nothing to leak into step results) | **Yes** — LLD Entry 1 step 7, design › Security › Secrets |
| I-3 | **Customer data leaked via the hub audit table** | `hub_notification` | L / M | Only `payload_hash` stored, never the body; correlation id + refs only | **Yes** — migration 0017 |
| D-1 | **Oversized body / evaluation DoS** on the public ingress | TB-1 | M / L | 256 KB bound checked **before** any evaluation; JSONata evaluator is time-limited (delivered); API Gateway payload limit backstop | **Yes** — LLD Entry 1 step 4 |
| D-2 | **Notification flood** (no per-route rate limit on the new ingress) | TB-1 | L / L | Same posture as the delivered callback receiver (no per-route bucket; rate limiting exists only on the outbound invoke/poll paths — verified in code); API Gateway throttling is the backstop; dedupe/audit make floods observable | **Partially — minor** (finding tm-2; consistent with delivered pattern, acceptable for showcase) |
| D-3 | **Poison message stalls order-event consumption** | PM consumer | L / M | Dedicated flowback queue + DLQ (`maxReceiveCount` 5); delivered consumer untouched (D5 failure isolation) | **Yes** — D5 |
| E-1 | **Hub publishes unauthorized event types** (Cedar permit scoped only by source, not by event type) | TB-2 | L / M | Hub code publishes only the two contracted types from the validated route; the permit follows the delivered billing-bridge precedent (source-scoped, not type-scoped); no consumer exists for any other `galaxy.integration-hub.*` type and the PM consumer dedupes + logs unknown types with no behavior | **Yes (accepted, consistent with delivered precedent)** — noted, not a finding |
| E-2 | **Registered system creates appointments in arbitrary projects** (compromised/malicious entry with a valid secret) | TB-1 → ingestion | L / M | Only registered systems with valid per-entry credentials; `projectRef` must resolve to an existing project and `siteRef` must belong to it (parameterized, in-txn); the feature is inherently system-trusted per registry entry — entries are managed by integration engineers (TB-5) | **Yes (inherent, accepted)** — D11, LLD Entry 2 step 4 |
| E-3 | **Prompt injection / agent tool overreach** | agents, MCP | — | No agents, MCP tools or model work in this change (proposal scope); vendor payloads are untrusted **data**, validated by the closed Pydantic model before any write; JSONata is data-only | **N/A — no surface** |
| E-4 | **Notification abused to affect a durable wait** (correlation-store poisoning) | callback correlation store | L / H | The route performs **no correlation lookup and no correlation-store write** (D1; the route's IAM grants no DynamoDB — "the correlation store is untouched — the route never writes it"); notifications announce facts, they never complete waits | **Yes** — D1, LLD › Security and IAM (hub router grants) |

## 4. Galaxy-specific checks

| Check | Result |
|---|---|
| **SSRF via registry URLs** | **No new surface.** The notification path makes no outbound call and fetches no caller-supplied URL (design D1 / Integration). The only URL the route touches is the OAuth-leg `tokenUrl`, verified per call through the delivered SSRF guard with registered-host pinning (`receiver._verify_oauth_bearer` → `ssrf.validate_url(..., registered_host=...)`, private/loopback/link-local incl. `169.254.169.254` rejected — verified in `ssrf.py`). Off-host token endpoints are rejected at save time (delivered). |
| **Callback spoofing** | Covered: per-entry HMAC (constant-time, canonical string over timestamp + raw body) or pinned OAuth bearer; 5-minute absolute replay window; unregistered/undeclared system → 404 with nothing mapped; all rejections logged with correlation id. One shared helper, two routes — no second auth implementation (LLD Entry 1 step 3). |
| **IDOR / assigned-customer scoping** | Unchanged and sufficient: external rows are ordinary `project_appointment` rows; the delivered `readProjectData` row-filter + per-item decisions + fail-closed policy apply with zero new policy (D11); spec scenario pins the unassigned-PM 403. Ingestion itself makes no Cedar call — it is system-initiated and creates no user-facing access. |
| **Prompt injection / untrusted content** | No agents in this change. Vendor payloads are untrusted data end to end: size-bounded → JSONata (data-only, time-limited) → **closed Pydantic model before publish and before any PM-side write** → parameterized resolution. No templating other than the delivered sandboxed JSONata is reachable from untrusted input. |
| **Secrets in step results, logs or events** | No durable steps exist (nothing to leak into step results). `assert_no_secrets` guards every outbox and audit row (delivered); bodies never logged in full (hash only); the envelope carries only the mapped closed-shape appointment + refs; secrets stay ARN-referenced (registry namespace + the one new component M2M secret). |
| **Mass assignment in TMF PATCH** | External records: refused outright (D8 409 guard, before any transaction). Native records: the three new fields are `readOnly` in the contract and the delivered closed patch model governs accepted fields — **code-review verification item** (tm-3): confirm a merge-patch body carrying `source`/`sourceSystemId`/`sourceExternalRef` cannot alter a native row. |
| **DLQ replay safety (idempotency)** | Three layers: consumer `eventId` dedupe claim (7-day TTL, five-verb grant per m-0928, claim released on transient failure); in-transaction `(source_system_id, source_external_ref)` match (create-else-update); unique-index backstop with OCC-retry convergence. A redrive past the TTL is refused a second rejection row by the unique `event_id` key (0120). Rejections are permanent-acked, never retried into a double effect. |

## 5. Focus-area verdicts (handoff FOCUS 1–7)

1. **Hub ingress authentication (forgery/replay):** PASS. Per-entry secret scoped to the registry namespace; verification precedes mapping/transaction/publish; replay is bounded by the 5-minute absolute window **and** neutralized beyond it by the dedupe triple. Verified the delivered helper's semantics in code (`REPLAY_WINDOW_S = 300`, absolute comparison, constant-time).
2. **Hub-as-producer spoofing:** PASS. The boundary-enforced source `urn:galaxy:integration-hub` is adopted everywhere (design D3, new asyncapi consts, board m-1523 correction); the literal `galaxy.integration-hub` from the proposal would 400 at `SOURCE_RE` and the design explicitly reconciles this. The Cedar permit binds the publisher client to its own `sourceComponent`; the hub cannot publish as another component. Residual (accepted): the permit is source-scoped, not event-type-scoped — consistent with the delivered billing-bridge precedent, and unknown hub types are inert at the consumer.
3. **Exactly-once dedupe integrity:** PASS. The triple is committed in the same DSQL transaction as the outbox row; the dedupe-hit branch (rollback → best-effort republish of the linked unpublished row → unconditional `200 duplicate`) has no loss window (the committed outbox row + sweeper guarantee publication) and no duplication window (conditional `UPDATE … WHERE published_at IS NULL` + consumer `eventId` dedupe). An unstable mapping-derived `notificationId` defeats hub dedupe but cannot double-create (PM match backstop) — documented as the mapping author's contract. Minor operational residual: an outbox row quarantined after 5 sweeper attempts stays unpublished while re-deliveries ack `200 duplicate` (tm-4).
4. **PM ingestion + lifecycle:** PASS. Forward-only table with closed reason set; backward transitions, terminal reschedules and terminal initial states are refused, audited in-transaction, and publish nothing; the policy re-validates against committed state inside the OCC-retried transaction, so a stale notification's rejection is permanent. Native mutation of an external record is refused 409 after the Cedar decision and before any transaction, with `source` immutable — the two-writers split-brain risk is closed. Traceability minor: the refusal has a test hook but no ADDED requirement (tm-1; already flagged to the analyst in D8/m-1522(c) — I concur it deserves an ADDED requirement because it is a security-relevant integrity control).
5. **JSONata mapping as injection vector:** PASS. Expressions are trusted-internal artifacts (management API + Cedar, human activation, versioned); vendor payloads enter only as data; the evaluator is the delivered compile-validated, data-only, time-limited one; mapped output passes a closed Pydantic model before publish and before any write.
6. **No correlation lookup / durable-wait abuse:** PASS. The route never reads or writes the correlation store (and its IAM grants no DynamoDB), so no notification can complete, cancel or perturb a durable wait — the complete-a-wait vs announce-a-fact lifecycles are separated at the route level (D1).
7. **Assigned-customer scoping:** PASS. Unchanged delivered mechanism; external rows inherit the row-filter; ingestion creates no user-facing access and makes no Cedar call. A registered system can only tie appointments to projects/sites that exist and belong together — inherent system-trust, accepted (E-2).

## 6. Findings and verdict

**Verdict: PASS.** Every required mitigation for the new surface (hub ingress
forgery/replay, hub-as-producer spoofing, dedupe integrity, lifecycle/mutation
refusal, scoping, secrets, DLQ replay) is present in the design, and the
delivered mechanisms the design reuses were verified in code
(`receiver.py` verification helpers, `publish.py` `SOURCE_RE` + Cedar binding,
`ssrf.py` guards). No blocker or major finding.

### Findings (all minor — none blocks the stage)

| id | Severity | Finding | file:line | Owner | Fix guidance |
|---|---|---|---|---|---|
| tm-1 | minor | The D8 native-mutation refusal (409 `StateConflict` on external records) is a security-relevant integrity control but has **no ADDED spec requirement** — only a test hook. The traceability matrix (AGENTS.md §8.7 rule 1) cannot cover behavior with no requirement. Already flagged to the analyst in design D8 / m-1522(c); this review **concurs and reinforces**: add an ADDED requirement (e.g. "Native mutations of externally sourced appointments are refused") with a scenario. | `openspec/changes/add-appointment-flowback/specs/project-management/spec.md` (absent requirement); `design.md` D8, Handlers › 4 | product-analyst | Add the ADDED requirement + scenario to the PM delta before plan/build so the test matrix traces it. |
| tm-2 | minor | No per-route rate limit on the public ingress `POST /notifications/{systemId}` — consistent with the delivered callback receiver (rate limiting exists only on the outbound invoke/poll paths; verified: `ratelimit.TokenBucket` used in `invoke.py`/`poll.py` only). API Gateway throttling is the backstop and floods are observable via the audit table. | `services/integration-hub/src/integration_hub/router.py` (new dispatch arm); `design.md` LLD Entry 1 | backend-developer | At build: consider a per-system token bucket on the notifications route or an API Gateway stage throttle; otherwise document the accepted posture. |
| tm-3 | minor | Mass-assignment verification item: the additive `source`/`sourceSystemId`/`sourceExternalRef` fields are `readOnly` in the contract, but the build must confirm the delivered closed Pydantic patch model rejects/ignores them in a merge-patch body on a **native** record (external records are refused by D8 regardless). | `contracts/openapi/project-management.yaml` (Appointment schema); `services/project-management` patch handler | backend-developer | Code review (this reviewer at review-security): assert a PATCH carrying `source: "external"` on a native record changes nothing; add a unit test. |
| tm-4 | minor | An outbox row quarantined after 5 sweeper attempts leaves an accepted notification permanently unpublished while re-deliveries ack `200 duplicate` — the acceptance is durable but the event never reaches the bus. This is the delivered sweeper's operator path; the residual is operational visibility. | `design.md` LLD Entry 1 step 7 / migrations 0019–0020; event-hub sweeper | devops-engineer | At deploy: ensure the sweeper's quarantine alarm/metric covers `hub_outbox` (the delivered per-table containment should already surface it); note the redrive runbook step. |

### Threat-model mitigations verified

- Ingress authn (HMAC/OAuth, replay window, fail-closed order): **yes** (design + delivered code verified).
- Hub-as-producer source binding (Cedar + `SOURCE_RE`, enforced `urn:` form): **yes**.
- Exactly-once dedupe (transactional triple + outbox + consumer `eventId`): **yes**.
- Lifecycle forward-only + mutation refusal (D7/D8): **yes** (tm-1 traceability minor only).
- Scoping unchanged (D11): **yes**.
- Secrets handling (`assert_no_secrets`, hash-only audit, no full-payload logs): **yes**.
- SSRF: no new surface; OAuth leg uses the delivered pinned guard: **yes**.
- DLQ replay safety: **yes**.
- Durable-wait isolation (no correlation lookup/write): **yes**.

Board: findings posted per the reviewer protocol (tm-1 → product-analyst;
tm-2/tm-3 → backend-developer; tm-4 → devops-engineer), severity minor,
non-blocking for this stage.
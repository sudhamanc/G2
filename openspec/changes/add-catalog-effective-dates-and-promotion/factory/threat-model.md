# Threat model — add-catalog-effective-dates-and-promotion

- **Stage:** threat-model (security-reviewer)
- **Date:** 2026-12-16
- **Inputs:** `proposal.md`, `specs/{product-catalog,service-catalog}/spec.md`,
  `design.md` (HLD D1–D10 + LLD, all 9 HLD questions resolved),
  `contracts/openapi/{product-catalog,service-catalog}.yaml`,
  `contracts/asyncapi/{product-catalog,service-catalog}.yaml`,
  ADR-0026, ADR-0027, AGENTS.md §8.4/§8.6, board m-1777 (LLD decisions),
  m-1539 (HLD decisions), m-1582 (migration numbering), m-1790 (D5 no-op check).
- **Scope note:** the promotion approval gate, write-skew atomicity and the
  rollback retired→active exception are the crown-jewel surface (factory FOCUS).

## 1. Assets and data classification

| Asset | Where | Classification | Notes |
|---|---|---|---|
| Catalog configuration (spec/rule versions, characteristics, links, rule targets, effective dates, environment) | DSQL `product_specification`, `service_catalog_spec`, `service_catalog_rule` (+ child tables) | **Internal — integrity-critical** | The crown jewel of this change: `test`/`prod` content must only ever arrive through an approved promotion. Integrity > confidentiality. |
| Promotion requests (state, requester/approver subs, reasons, rollback point, applied version) | `product_promotion_request`, `service_catalog_promotion_request` | Internal — integrity-critical | The approval-gate record; a forged or resurrected request defeats governance. |
| Audit records (actor, action, old/new values, correlation id, environment) | `product_catalog_audit_record`, `service_catalog_audit_record` | Internal — integrity-critical, low confidentiality | Must be append-only; carries Cognito subs and free-text reasons (capped 1000 chars, `assert_no_secrets` before write). |
| Family guard rows (write-skew serializers) | `*_promotion_family_guard` | Internal — availability/integrity | Correctness of "one pending per family" and "most-recent-only rollback" rests on them. |
| Cognito subs, M2M client ids | request rows, audit rows, events | Internal, non-sensitive | Same classification as delivered audit trails. |
| Model API keys / provider secrets | — | **None in this change** | No new secrets; the only secret touched is the delivered M2M client secret (Secrets Manager, `galaxy/dev/<component>/m2m-client-secret`), used for hub publish only. |
| Customer data / order data | — | **None** | Catalogs hold no customer or order data; orders only reference version ids. |
| Events (`PromotionStateChangeEvent`, state-change events) | outbox tables → hub | Internal | Envelope invariants delivered; consumers dedupe on `eventId`. |

No PII, no credentials, no customer data crosses this change's surfaces. The
security weight is entirely **integrity of the promotion/audit path** and
**authorization correctness** (who may author where, who may approve, who may
roll back).

## 2. Trust boundaries and entry points

| # | Boundary / entry point | Direction | AuthN | AuthZ | Notes |
|---|---|---|---|---|---|
| TB-1 | Internet → API Gateway HTTP API → router Lambdas (`/tmf-api/productCatalogManagement/v5`, `/tmf-api/serviceCatalogManagement/v5`) | inbound | Cognito JWT (RS256, cached JWKS, `token_use=access`, audience = PKCE + component M2M ids) — delivered | Handler-side Cedar per route (see below) | **New routes:** `promotionRequest` list/get/create + `approve`/`reject`/`cancel`/`rollback` sub-resources; `auditRecord` list/get (read-only). Existing spec/rule routes gain `environment`/`validFrom`/`validTo` handling. |
| TB-2 | Lambda → Aurora DSQL | outbound | IAM auth token (no VPC) | — | Parameterized SQL only; OCC retry wrapper (delivered). |
| TB-3 | Lambda → hub publish boundary | outbound | Dedicated M2M client credentials (delivered) | — | Post-commit; failures absorbed by the outbox sweeper. |
| TB-4 | Lambda → Cognito JWKS / Verified Permissions | outbound | — | — | VP error on mutations → 503 fail-closed (delivered posture). |
| TB-5 | **[new]** EventBridge Scheduler → sweep Lambdas (`<component>.sweep.handler`) | inbound trigger | **IAM only** (scheduler execution role → `lambda:InvokeFunction` on the sweep ARN; no JWT, no user context) | Sweep authority = its role: DSQL connect + hub-publish secret only; no VP/Cognito/DynamoDB grants | One schedule per catalog stack, `rate(15 minutes)` via stack context. No on-demand trigger endpoint in this change. |
| TB-6 | Hub → registered listeners | outbound | Delivered | — | New event types flow through already-registered outbox tables; no new consumers required. |

**Cedar action map for the new/changed routes** (LLD › Handlers + › Security and IAM):

| Route | Action | Context | Expected decision |
|---|---|---|---|
| `POST /promotionRequest` (create) | `manageProductSpecification` / `manageServiceCatalog` | `environment: "dev"` constant | author role only |
| `POST .../cancel` | authoring action | `"dev"` constant | author role **+ requester check** (application, 403) |
| `POST .../approve`, `.../reject` | `approveCatalogPromotion` (new) | none | **admin only** via `adminFullAccess` blanket; no permit policy exists → implicit deny for every other role; self-approval/rejection = application check (409) |
| `POST .../rollback` | `rollbackCatalogPromotion` (new) | none | author role + admin |
| Existing authoring routes (create/patch/serviceLink/delete) | authoring action | `environment` from payload (create) or read-only pre-read of stored version (patch/link/delete; unknown id → `"dev"`) | **dev-only forbid** must fire on non-dev |
| All reads (collections, promotion requests, audit records) | none | — | auth-only (delivered catalog read model) |

**Not in this change (verified absent):** no callbacks/webhooks, no external
system calls, no caller-supplied URL fetching, no agents/MCP tools, no UI, no
durable executions, no new consumers of the new events.

## 3. STRIDE table

Likelihood/impact at showcase scale, insider-or-accident weighting. "Covered"
cites the design location that already implements the mitigation.

| ID | Threat (STRIDE) | Affected element | L | I | Required mitigation | Covered by design? |
|---|---|---|---|---|---|---|
| TM-S1 | **S** — Forged/expired JWT reaches a promotion or audit route | TB-1, all new routes | L | M | Delivered Cognito validation (RS256, JWKS cache, `token_use`, audience); 401 TMF Error | **Yes** — delivered pattern, design › Security (AuthN) |
| TM-S2 | **S** — Forged sweep invocation (attacker retires arbitrary versions) | TB-5 sweep Lambdas | L | M | IAM-only invocation: only the scheduler execution role holds `lambda:InvokeFunction`; sweep role scoped to expired-retirement writes; no JWT path | **Yes** — design › Security and IAM (sweep role, scheduler role) |
| TM-S3 | **S** — Event forgery / outbox poisoning (fake `PromotionStateChangeEvent` or injected row) | TB-3/TB-6, outbox tables | L | M | Only the component's M2M identity publishes; outbox rows written **only inside the committing transaction**; `assert_no_secrets` before every row; rejected attempts write nothing (structural) | **Yes** — D9, Workflows A/B, › Security |
| TM-T1 | **T** — Audit record tampering or deletion (erase a promotion's trace) | `*_audit_record` tables, `auditRecord` routes | L | H | Structural immutability: write ops absent from contract, router refuses any write method with 405, **no DML path exists**; no inbound FK cascade | **Yes** — D8, › Contracts, › Security and IAM (audit immutability) |
| TM-T2 | **T** — **TOCTOU on promotion content**: requester patches the dev source between request creation and approval; admin approves content X, content Y lands in `test`/`prod` | promotion apply (Workflow B), source version rows | M | **H** | Pin the content: require source `lifecycleStatus = active` at creation **and** re-check at approval (active versions are immutable → content fixed), or snapshot a content hash at creation and 409 `SourceChanged` at approval | **NO — gap (finding TM-02, major)** |
| TM-T3 | **T** — Mass assignment on TMF PATCH / promotion create (forge `state`, `requesterId`, `approverId`, `environment`) | all write routes | M | M | Closed payloads (`additionalProperties: false`, pinned in contracts); `requesterId` recorded from the caller's token; `environment` immutable (patch naming it → 400); `state` server-owned | **Yes** — › Contracts (PromotionRequestCreate closed; ProductSpecificationUpdate allowlist), contracts on disk verified |
| TM-T4 | **T** — SQL injection via filters/ids/reasons | all DSQL access | L | H | Parameterized SQL only (§8.4); path ids via `require_uuid_or_404`; Pydantic v2 at boundaries; `reason` capped 1000 | **Yes** — › Security (input validation), › Data model |
| TM-T5 | **T** — Effective-date window abuse (activate/promote outside the authorized window) | activation gate, approval gate | L | M | `validFrom` gate re-checked at `test → active` transition **and** at promotion approval (409 `NotYetEffective`, nothing written); typed `timestamptz` columns; `valid_to <= valid_from` → 400 storing nothing; dates immutable once active | **Yes** — D6, Workflows B step 1, › Handlers (gate wiring) |
| TM-T6 | **T** — Rollback abuse: roll back further than most-recent, across families, or twice | Workflow C | M | M | Most-recent check scoped to `(family_key, target_environment)` of the **stored** row; `AlreadyRolledBack` / `NotMostRecentPromotion` 409s; state-guarded conditional swaps; family-guard upsert serializes against a racing newer promotion (loser re-validates) | **Yes** — D5, Workflow C steps 1–5 |
| TM-T7 | **T** — Resurrect a rejected/cancelled request (re-approve a terminal request) | request state machine | L | M | Every terminal state is terminal: approve/reject/cancel require `pendingApproval` (409 `NotPendingApproval`); `mark-request` is state-guarded (`WHERE state = 'pendingApproval'`) | **Yes** — › Promotion state machine, Workflow B step 7 |
| TM-R1 | **R** — Repudiation of a promotion/rollback/audit-relevant change | audit trail | L | M | Same-transaction audit rows for every committed change incl. approval, rejection, cancellation, apply, rollback, expiry retirement (`actor_type='system'` for sweeps); correlation id end to end | **Yes** — D8, Workflows A/B/C audit steps |
| TM-R2 | **R** — Rejected approval attempts leave no trace (deniability of attack probes) | audit + events on 4xx | M | L | Deliberate design: rejected operations write nothing (spec requirement, mirrors the event rule). Accepted — CloudWatch access logs remain the probe record | **Yes (accepted)** — D8, spec scenarios |
| TM-I1 | **I** — Internal promotion/audit data readable by any valid token (incl. customer-facing personas if audiences overlap) | `GET /promotionRequest`, `GET /auditRecord` | M | L | Auth-only reads match the delivered catalog read model (no scoping dimension exists); records carry subs + reasons only | **Accepted, noted (finding TM-06, minor)** — D8, › Security |
| TM-I2 | **I** — Secrets in step results, logs, events, audit rows | outbox/audit writers, logs | L | H | No durable steps in this change; `assert_no_secrets` + redaction classification before every audit/outbox row (delivered fail-closed pattern); no new secrets; M2M secret stays in Secrets Manager | **Yes** — › Security (Secrets/PII), › Data model (Outbox) |
| TM-I3 | **I** — SSRF via registry URLs / caller-supplied URLs | — | — | — | **N/A:** no external-system calls, no URL fetching anywhere in this change | **Yes (N/A)** — › Security |
| TM-D1 | **D** — Guard-row hot contention / OCC exhaustion stalls promotions | `*_promotion_family_guard` | L | L | Whole-transaction jittered retry (5 attempts) → 503, never a silent double-write; widened unique index is the backstop; showcase volumes (≤ 10³ requests) | **Yes** — › Data model (OCC hot spots), Risks |
| TM-D2 | **D** — VP outage blocks or (worse) allows mutations | TB-4 | L | H | VP error on mutations → 503 fail-closed (never allow); reads keep working | **Yes** — › Security, NFRs |
| TM-E1 | **E** — **Self-approval / role escalation through the approval gate** | approve/reject routes | M | **H** | `approveCatalogPromotion` has **no permit policy** — admin rides the `adminFullAccess` blanket, every other role implicit-deny 403; self-approval/rejection is an application check (409 `SelfApprovalDisallowed`, sub comparison from tokens) | **Yes** — D4, › Security and IAM (policy 3), m-1777 (5) |
| TM-E2 | **E** — **Environment escalation: author or edit `test`/`prod` content directly, bypassing promotion** | dev-only forbid on authoring actions | M | **H** | Explicit Cedar forbid when `context.environment != "dev"`; context key present on every authoring evaluation (matrix pinned) | **PARTIAL — gap (finding TM-01, major):** the forbid as written is **fail-open when `context.environment` is absent** (Cedar evaluation error → forbid not processed → permit applies). Fail-closed requires a `has`-guarded form |
| TM-E3 | **E** — Rollback un-retires a version that should stay retired (incl. #28 interaction) | Workflow C `retired → active` | L | M | Internal, action-guarded (`rollbackCatalogPromotion`), state-guarded conditional swap, most-recent-only, once per promotion, audited; never a client PATCH (retired stays terminal for clients); #28 reference-eligibility keys on lifecycle state at order time → re-activated version treated as any active version (verified m-1790/m-1539, no-op) | **Yes** — D5, Workflow C, m-1539/m-1790 |
| TM-E4 | **E** — Promote a non-active (draft/test) source, skipping dev activation governance | promotion creation eligibility | M | M | Eligibility pins source exists + environment move + no pending — **lifecycle state of the source is unconstrained**; a `draft` source goes straight to `active` in the target on approval (the `validFrom` gate still applies) | **Gap folded into TM-02** (the active-source requirement closes both) |
| TM-E5 | **E** — Sweep races a manual promotion/retire and retires a just-promoted spec | Workflow A vs B | L | L | Conditional `UPDATE … WHERE lifecycle_status='active'` → exactly one retirement, one event; a sweep can only retire a version whose `valid_to` has passed — including a promoted copy, which is correct (dates are content); manual activation racing the sweep loses cleanly on the state guard | **Yes** — Workflows A step 3, › Data model (sweep conditional UPDATE) |

## 4. Galaxy-specific checks

| Check | Result | Evidence |
|---|---|---|
| **SSRF via registry URLs** (allowlist; block private/link-local/metadata) | **N/A** — no external-system calls, no connector, no caller-supplied URL is fetched anywhere in this change; the only outbound call is the hub publish to a stack-configured URL | design › Security ("no SSRF surface"), › Integration |
| **Callback spoofing** (HMAC/OAuth, replay protection) | **N/A** — no callback receivers in this change (no `wait_for_callback`, no webhook endpoints); idempotent commands instead: creation requires `Idempotency-Key` (principal-scoped, delivered gateway); approve/reject/cancel/rollback are state-guarded so replays hit a clean 409 | design › Security (Idempotency), contracts (`IdempotencyKeyOptional` on commands) |
| **IDOR** (PM sees only assigned customers, Verified Permissions) | **N/A for customer scoping** — catalogs hold no customer data and have no per-customer dimension; the delivered read model is auth-only and this change matches it. Noted consequence: promotion reasons and audit records are readable by any valid token (finding TM-06, minor) | design › Security (reads), D8 |
| **Prompt injection / agent tool overreach** | **N/A in this change** — no agents or MCP tools (proposal scope). The seam is explicitly recorded: future promotion-approval tools **must inherit the caller's own token** so the Cedar approval separation holds; contracts stay TMF630-conformant to double as tool schemas | design › Agents and MCP, › MCP and agents |
| **Secrets in durable step results, logs, events** | **Pass** — no durable executions exist; `assert_no_secrets` + redaction classification run before every audit/outbox row (delivered fail-closed pattern); no new secrets; M2M secret only in Secrets Manager; audit `reason`/`context` fields capped and scanned | design › Security (Secrets/PII), › Data model (Outbox) |
| **Mass assignment in TMF PATCH** | **Pass** — closed mutable-field allowlists; `environment` immutable (patch naming it → 400 `InvalidInput`); `validFrom`/`validTo` editable only while not `active` (409 once active); promotion create payload closed to `{sourceVersionId, targetEnvironment, reason}` (service: + `sourceType`); `state`/`requesterId`/`approverId` server-owned from token/DB | contracts on disk (verified `additionalProperties: false`), design › Contracts |
| **DLQ replay safety** (idempotency) | **Pass** — no new consumers required; events are at-least-once via the delivered sweeper with consumer dedupe on `data.eventId == envelope.id`; sweep retirement is idempotent by conditional update (exactly one retirement, one event per version); command replays are state-guarded | design › Events (envelope invariants), Workflows A, › Security |
| **Write-skew / atomicity of the promotion apply** (FOCUS 2) | **Pass** — per-family guard row upserted (row_version bump) inside **every** same-family write transaction (create, apply, rollback); concurrent violators collide (40001), the whole transaction retries and re-validates → clean 409 (`PendingPromotionExists` / `NotMostRecentPromotion`); apply is one DSQL transaction (copy + children + predecessor retirement + request transition + audit + outbox) — any failure aborts everything, request stays pending, target unchanged; widened unique index is the backstop against double version creation; cancel/reject races serialize on the request row's own state-guarded UPDATE | design › Data model (OCC hot spots), Workflows B/C, m-1777 (3) |
| **Rollback retired→active exception** (FOCUS 3) | **Pass** — single-step, most-recent-only (scoped to the stored row's family + target environment), once per promotion, reason required, state-guarded conditional swaps (0 rows → 409 `StateConflict`), internal action-guarded path, never a client PATCH; #28 interaction confirmed no-op (m-1539/m-1790). One unpinned edge: the applied-version swap's 0-rows case when the sweep already retired the promoted version (finding TM-03, minor) | design Workflow C, ADR-0026 §5 |
| **Audit immutability enforcement** (FOCUS 6) | **Pass — structural, not merely contractual** — write operations are absent from the contract **and** the router refuses any write method on the audit paths with a TMF-shaped 405 **and** no DML code path exists; records are written only inside committing transactions | design › Contracts, › Handlers (route table), m-1777 (4) |
| **Environment forbid fail-closed** (FOCUS 5) | **Gap** — see finding TM-01. The forbid's fail-closed claim currently rests on every call site setting `context.environment`, not on the policy itself | design › Security and IAM (policy 1), m-1777 (6) |
| **Effective-date gate vs approval bypass** (FOCUS 4) | **Pass** — a future `validFrom` blocks both direct activation and promotion approval (409 `NotYetEffective`, nothing written); dates are copied as content and the approval-time gate guarantees the copy lands consistent; `now()` comes from the database (single clock) | D6, Workflows B step 1 |
| **Sweep vs promotion race** (FOCUS 4) | **Pass** — see TM-E5; a just-promoted spec is only swept if its copied `valid_to` has passed, which is correct behavior | Workflows A/B |
| **Least-privilege IAM** | **Pass with note** — sweep role: DSQL connect + hub-publish secret only, no VP/Cognito/DynamoDB/SQS/S3 grants; scheduler role: `lambda:InvokeFunction` on the sweep ARN only; router roles unchanged. Note: `dsql:DbConnectAdmin` is cluster-wide (DSQL has no finer grants) — the delivered ICA-12 pattern, accepted; `cdk-nag` must stay clean at build (devops review) | design › Security and IAM |

## 5. Findings

| ID | Severity | Owner | File:line / artifact | Summary |
|---|---|---|---|---|
| TM-01 | **major** | technical-designer | `design.md` › Security and IAM (Cedar policy 1, ~L1297–1305); ADR-0026 decision 2 | Dev-only forbid `when { context.environment != "dev" }` is **fail-open when the context key is absent** — Cedar raises an evaluation error on the missing key, the forbid is not processed, and the permit applies. Fail-closed requires a `has`-guarded form. |
| TM-02 | **major** | technical-designer | `design.md` › Workflows B step 1 + › Promotion state machine (eligibility, ~L1167–1179); contracts `PromotionRequestCreate` | **TOCTOU on promotion content + non-active sources promotable**: nothing pins the source version between request creation and approval, and the source's lifecycle state is unconstrained — a requester can patch a `draft`/`test`-lifecycle source after raising the request (or promote an untested draft straight to `active` in the target), so the admin can approve content X while content Y lands. |
| TM-03 | minor | technical-designer | `design.md` › Workflows C step 5 (~L1147–1156) | The rollback swap pins the 0-rows → 409 behavior only for the **rollback point**; the applied-version `active → retired` conditional update's 0-rows case (the promoted version was already retired by the expiry sweep) is unpinned — pin it (recommend: 409 `StateConflict`, nothing changed) so the build cannot choose a torn-state interpretation. |
| TM-04 | minor | technical-designer | `design.md` › Workflows B step 1 (guards list) | Approval checks `valid_from` but not `valid_to`: approving a source whose `valid_to` has already passed lands a version that the next sweep immediately retires, possibly leaving the target family with no `active` version. Recommend a 409 at approval when `valid_to <= now()` (new reason, e.g. `SourceExpired`), or an explicit accepted-risk note. |
| TM-05 | minor | devops-engineer (note for build review) | `design.md` › Security and IAM (sweep role) | `dsql:DbConnectAdmin` is cluster-wide admin (DSQL offers no finer grant) — accepted delivered ICA-12 pattern; verify at build that `cdk-nag` stays clean and the sweep Lambda's code path really performs only Workflow A statements (code review). |
| TM-06 | minor | (accepted — no action) | `design.md` › Security (reads), D8 | `GET /promotionRequest` and `GET /auditRecord` are auth-only: any valid token reads internal reasons, actor subs and prod-environment change history. Consistent with the delivered catalog read model (no scoping dimension exists); revisit if a customer-facing audience ever overlaps these APIs. |

### TM-01 detail — environment forbid is not fail-closed on a missing context key

**Policy as pinned (design › Security and IAM, policy 1; m-1777 item 6):**

```cedar
forbid(principal, action == GalaxyIdentity::Action::"manageProductSpecification", resource)
when { context.environment != "dev" };
```

**Why this is not fail-closed:** in Cedar, referencing a context key that is
absent from the request causes an **evaluation error** in the expression that
uses it; a policy with an evaluation error is **not considered** in the
decision. So when `context.environment` is missing, the forbid silently does
not fire, the authoring permit applies, and the request is **allowed** — the
exact opposite of the design's claim ("an outage of the decision path cannot
leak writes upward", ADR-0026 decision 2; "fail-closed by construction: the
key is present on every authoring evaluation", design L1300–1303). The
design's guarantee currently rests on **every call site** remembering to set
the key (create → payload; patch/link/delete → pre-read; promotion
create/cancel → `"dev"` constant). That is code discipline, not a policy
property: one future route, refactor or pre-read path that forgets the key
re-opens direct authoring into `test`/`prod` with no error anywhere. (This is
the documented Cedar "crack" — e.g. the `forbid … unless { context.flag ==
true }` fail-open pattern in the Cedar policy-language docs and widely
reproduced write-ups; the fail-closed idiom tests key presence.)

**Required fix (policy text, owned by technical-designer):**

```cedar
forbid(principal, action == GalaxyIdentity::Action::"manageProductSpecification", resource)
unless { context has environment && context.environment == "dev" };
```

With the `has` guard, a missing key makes the `unless` condition evaluate to
`false` (no evaluation error), the forbid **matches**, and the request is
denied — genuinely fail-closed. Apply the same shape to the service-catalog
variant (`manageServiceCatalog`). Defense-in-depth (optional, recommended):
the handler's `authorize` wrapper asserts `context.environment` is present on
every authoring evaluation and fails with 503 if a call site ever omits it.
Update the ADR-0026 wording accordingly (solution-architect note; the policy
text itself is LLD-owned). A security test must pin: authoring evaluation
**without** `context.environment` → deny (not allow, not error-swallowed).

### TM-02 detail — promotion content is not pinned between creation and approval

**The hole (design › Workflows B step 1, › Promotion state machine):**
creation eligibility pins only *source exists*, *next-environment move*, *no
pending request*. The source's **lifecycle state is unconstrained**, and
nothing freezes the source row while a request is pending. Consequences:

1. **TOCTOU:** the delivered catalogs allow PATCHing mutable fields while a
   version is `draft` or `test` (lifecycle). A requester raises a promotion
   for benign content, then patches the dev source before the admin approves.
   The approval transaction copies **whatever the source row holds at approval
   time** into `test`/`prod` as `active`. The admin's approval decision (made
   against the request, its reason, possibly a reviewed version) no longer
   matches the applied content — the approval gate's core guarantee is
   defeated by an insider, and the audit trail records only
   `{version, environment, lifecycleStatus}`, not the content delta.
2. **Governance bypass:** a `draft` source (never activated in dev, never
   passed the `test → active` gate) can be promoted straight to `active` in
   `test`/`prod`. The `validFrom` gate still applies, but the dev
   draft→test→active quality path is skipped entirely.

**Required fix (design, owned by technical-designer):** pin the content.
Recommended (simplest, consistent with every spec scenario, which all use an
`active` source):

- **Creation:** require the source version's `lifecycleStatus = active`
  (409 `StateConflict` otherwise) — active versions are immutable under the
  delivered rules, so the content is fixed at creation;
- **Approval (Workflow B step 1):** re-check the source is still `active`
  (cheap; guards against any future mutability change) alongside the existing
  `validFrom` gate.

Alternative if non-active sources must stay promotable: snapshot a content
hash (or the full child-row payload) on the request at creation and re-validate
at approval → 409 `SourceChanged`. Whichever is chosen, add the eligibility
rule to › Promotion state machine and a security/concurrency test pinning
"patch source after creation → approval applies the creation-time content or
fails". **Spec note:** both spec deltas currently describe promotion without
a source-state requirement; if the chosen fix needs a sentence in the spec
text, that delta is product-analyst/factory territory — raise it on the board
thread rather than editing the specs here.

### TM-03 / TM-04 detail

- **TM-03:** Workflow C step 5 pins "0 rows → 409 `StateConflict`" only for
  the rollback-point re-activation. Add the same pin for the applied-version
  `active → retired` update (0 rows — e.g. the sweep already retired it — →
  409 `StateConflict`, request stays `promoted`, nothing changed), so the
  build cannot implement a partial swap.
- **TM-04:** add `valid_to` to the approval-time guards (or record the
  accepted risk explicitly in › Risks): promoting an already-expired source
  creates a version the next sweep retires, which can leave the target family
  with no `active` version and a rollback point that is itself expired.

## 6. Verdict

**CHANGES_REQUESTED** — two major findings (TM-01, TM-02), both owned by
`technical-designer`, both fixable in the LLD (policy text + eligibility/guard
pins) without touching the committed contracts' shapes. Four minors listed;
TM-05 is a note for the build-stage devops/code review, TM-06 is accepted.

Everything else in the FOCUS list is covered by the design and verified above:
the approval gate's role separation (implicit deny + self-approval 409),
terminal-state resurrection guards, the family-guard write-skew serialization,
most-recent-only single-family rollback, the state-guarded retired→active
exception (with the #28 no-op confirmed on m-1539/m-1790), the effective-date
gates, the structural audit 405, and the outbox/event integrity.
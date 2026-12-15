# Threat Model — add-installed-base-read-and-adopt (roadmap #11)

- **Stage:** threat-model (mode: threat-model, after detailed design)
- **Reviewer:** security-reviewer
- **Date:** 2026-12-15
- **Inputs:** `proposal.md`; spec deltas (`inventory-sync`, `product-ordering`,
  `integration-hub`, `simulators`); `design.md` (HLD D1–D14 + `## Detailed
  design`); `contracts/openapi/{inventory-sync,product-ordering,integration-hub}.yaml`,
  `contracts/openapi/simulators/inventory.yaml`, `contracts/asyncapi/inventory-sync.yaml`;
  board m-1518 (D1–D14), m-1629 (LLD decisions), m-1577/m-1578 (R-1);
  `docs/adr/0025-hub-invoke-query-parameter-substitution.md`; the ADR-0012
  extension (adoption = plain Lambdas + sweeper, no durable execution);
  delivered code: `services/event-hub/src/event_hub/publish.py`,
  `services/integration-hub/src/integration_hub/{ssrf,invoke}.py`,
  `services/product-ordering/src/product_ordering/accept.py`,
  `services/inventory-sync/src/inventory_sync/router.py`,
  `infra/lib/{inventory-sync,identity}-stack.ts`.

## 1. Assets and data classification

| Asset | Where it flows | Classification | Notes |
|---|---|---|---|
| Customer/site identity references (`customerId`, `siteId`, party references) | installed-base read filters + responses; adoption batch/entry payloads; `adoption_entry.customer_id/site_id` typed columns; `inventory_projection` | **Customer-confidential** (business data) | The proposal's "no new PII class" assumption holds: entries carry the TMF637/638/639 field set already flowing through the delivered write path. Still cross-customer data — the scoping analysis in §5.1 applies. |
| Installed-base entries (product/service/resource inventory: product specs, characteristics, states, dates) | live reads from the assigned SoT via the hub; adoption creates; per-type state events | **Customer-confidential** | Never projection-served (D3); the projection is a status view. |
| Order data (TMF622 orders, items, `installedBaseReference` columns: entry id, type, source system, read timestamp) | product-ordering DSQL; `ProductOrderCreateEvent` | **Business-sensitive** | The recorded reference is also the audit trail for the R-1 residual (§5.2). |
| Adoption batch/entry records (state, counts, `payload` jsonb, `external_ref`, `last_error`, per-entry keys) | inventory-sync DSQL; batch/entry reads; `InventoryAdoptionStateChangeEvent` | **Business-sensitive** | `last_error` must never carry the target's response body (design pins this); event bodies carry the batch rollup subset + entry references only. |
| Credentials: Cognito M2M client secrets, callback-HMAC secret (`galaxy/dev/inventory-sync/callback-hmac`), simulator API key | Secrets Manager → Lambda env (secret ARN refs) | **Secret** | **No new secret in this change** (D12/Security: adoption reuses the delivered M2M + callback-HMAC secrets; the adoption consumer's env *drops* the callback-secret vars — TM-IS-04). Model API keys: untouched. |
| Hub registry (base URLs, declared operations incl. new `queryParams`, auth refs, `hub_caller` rows) | integration-hub DSQL/registry | **Integrity-critical (SSRF trust anchor)** | A poisoned registry entry is the SSRF master key; registry writes stay behind the delivered hub gating. The new `queryParams` declaration is trusted config of the same class as the operation path. |
| Platform state: adoption batch/entry state machine, outbox rows, EventBridge bus, Cedar policies/audience | DSQL / SQS / EventBridge / Verified Permissions | **Integrity-critical** | Guarded transitions, OCC, UNIQUE keys and fail-closed Cedar are the integrity controls analyzed in §3/§5. |

## 2. Trust boundaries and entry points

Refined from the HLD › Security section to the LLD's code-level list; boundary
numbering reused below.

1. **Internet → API Gateway HTTP APIs** (inventory-sync: installed-base reads +
   `adoptionBatch` family; product-ordering: TMF622 create). No gateway
   authorizer — handler-side JWT (401s keep the TMF `Error` body) + fail-closed
   Cedar. **One shared Cognito user pool and one shared PKCE web client serve
   both internal (Studio) and customer (Project Portal) users** — audience
   acceptance is therefore *not* an internal-only filter (verified:
   `infra/lib/identity-stack.ts` single `WebClient`; the `customerProjectManager`
   group lives in the same pool; `infra/lib/inventory-sync-stack.ts:332`
   audience = web client + submitter client (+ product-ordering M2M, additive)).
   This fact drives finding SR-TM-1.
2. **Submitter → SQS intake queues** (`inventory-adoption-intake` [new] +
   delivered order-intake/update-intake queues → consumer Lambdas). IAM-only
   channels; messages carry **no caller token**, so the queue policy (scoped
   `sqs:SendMessage` cross-stack grants, AR-1/T-18 pattern) *is* the
   authorization boundary for async entries — the adoption consumer runs no
   JWT/Cedar and its env drops those vars (TM-IS-04). CDK verification owed at
   code review.
3. **product-ordering → inventory-sync (NEW EDGE)**: sync M2M HTTPS, read-by-id
   only, product-ordering client id appended to inventory-sync's
   `GALAXY_AUTH_AUDIENCE` (D12, m-1252 pattern), Cedar `readInstalledBase`
   pins this client; fixed `GALAXY_INVENTORY_SYNC_API_URL` env (never a
   caller-supplied URL), 10 s timeout, no redirects, Pydantic v2 response
   validation (malformed → fail-closed 503), `href` never fetched (T-4).
4. **Lambda → DSQL** (IAM auth tokens, no VPC) and **Lambda → Cognito JWKS /
   Verified Permissions** (AWS-internal).
5. **inventory-sync → integration-hub `/invoke`** (`hub_caller`-gated M2M;
   existing caller row covers the new read operations — no new row, D12).
6. **hub → source of truth** (SSRF-guarded pinned transport: https/443-only,
   IDNA host, registered-host pinning, all resolved IPs validated against
   private/loopback/link-local/169.254.169.254/reserved/multicast/`2002::/16`,
   no redirects, fresh resolve per call — verified in
   `services/integration-hub/src/integration_hub/ssrf.py`); **plus the new
   query-string surface** (step 4c before the guard at step 6 — §5.4).
7. **SoT/simulator → inventory-sync callback receiver** (`POST
   /callbacks/inventory-sync`): HMAC over `"<timestamp>.<raw body>"`,
   constant-time compare, 5-minute replay window; adoption confirmations ride
   the same receiver (external-ref lookup: `inventory_update` first, then
   `adoption_entry` in state `dispatched`).
8. **Lambda → event-hub publish boundary → EventBridge bus**: dedicated M2M
   publisher bound to `sourceComponent == "inventory-sync"`; envelope rules 0–6
   enforced at the boundary (§5.5).
9. **Agents/MCP → component APIs via AgentCore Gateway**: the new operations
   join the tool surface automatically from the contracts; authorization stays
   handler-side fail-closed Cedar (§3, TM-14).

## 3. STRIDE table

Likelihood/impact at demo scale, trusted-first-party-sender trust model
(m-1578). "Design covers" = yes/no + where.

| ID | Threat (STRIDE) | Affected element | L/I | Required mitigation | Design covers? |
|---|---|---|---|---|---|
| TM-1 | **Spoofing:** unauthenticated caller reads the installed base or submits/cancels/retries adoption | inventory-sync read + adoption APIs | L/H | Handler-side JWT 401 + fail-closed Cedar (`readInstalledBase` 403, `submitAdoptionBatch`, `manageAdoptionBatch`); VP outage → 503 never access | **Yes** — D3/D12, LLD › Security and IAM (policy table, fail-closed semantics, build-stage Cedar verification incl. the pinned PO client) |
| TM-2 | **Information disclosure:** PM (or any pool user) reads installed-base entries of other customers | `installedBase/*` reads | L/H | Role-gated Cedar excluding `customerProjectManager`; no projection fallback | **Yes** — `readInstalledBase` grants order-operations/integration/admin + the pinned PO client only; PM → 403 (§5.1) |
| TM-3 | **Information disclosure (IDOR-class):** PM enumerates *adoption batches/entries* — customer/site inventory payloads — with only a token | `GET /adoptionBatch`, `GET /adoptionEntry` (+ by-id) | M/H | Permission-gated reads like `readInstalledBase`, or a recorded risk acceptance | **NO — finding SR-TM-1 (major).** Contract + design pin these reads "Authentication only"; the shared pool/audience (boundary 1) makes them reachable by `customerProjectManager`. Contradicts §8.6 PM-scoping, the `viewOrchestrationData` precedent (m-1129/TM-ORCH-01: "token-only reads would expose every customer's … to any authenticated caller") and this change's own D3 gating rationale |
| TM-4 | **Spoofing:** sender labels a new-sale item `action: modify/delete` to bypass the new-sales block (R-1, from #28/m-1577) | product-ordering lifecycle intake | L/M | Server-side installed-base reference check gating lifecycle orders | **Partially — finding SR-TM-3 (residual).** The reference check gates intake (missing ref / unknown / non-active → whole-order 400, both entries, revisions included via the shared `_accept` core), but the reference itself is sender-declared and not bound to the item (customer/product/revision consistency deferred to change 12). Verdict in §5.2 |
| TM-5 | **Repudiation/tampering:** sender edits a completed order to change a live service | product-ordering final-state guards + OM-INV-04 | L/M | Delivered 409 guards on PATCH/revision/transition of final-state orders; new lifecycle orders only | **Yes** — D6: no new mechanism, test pins the live-service case (Test design hooks 3) |
| TM-6 | **Repudiation:** adoption double-applied (resubmission, DLQ redrive, operator retry, sweeper re-dispatch racing) | adoption accept + dispatch + retry | M/M | `UNIQUE(idempotency_key)` cross-entry/cross-principal guard; stable per-entry key `<batchId>#e<index>`; guarded entry transitions; SoT idempotent apply; confirmation-id idempotency | **Yes** — D7/D8, LLD › Adoption lifecycle (OCC hot-spot table: one winner per guard, losers no-op; redelivered confirmations are no-ops) |
| TM-7 | **Repudiation:** cancel races the inline dispatch loop; a confirmation lands on a cancelled batch | cancel vs dispatch | L/M | Guarded `accepted → cancelled`; PONR = first dispatch (`dispatched_at`); per-chunk batch-state re-check; divergence record (log + metric + fallout), never silently dropped, never applied | **Yes** — D10 + LLD cancel/dispatch design; test hook "cancel-vs-dispatch divergence record" |
| TM-8 | **Denial of service:** oversized/malicious adoption batches or filter values hammer the SoT or blow up URLs | adoption accept; installed-base filters → hub queryParams | L/M | `GALAXY_INVENTORY_ADOPTION_MAX_ENTRIES` (200, contract pins the platform max); chunked sequential dispatch + hub per-system rate limit; `limit` max 1000 (verified in contract); per-value URL encoding; **per-value length cap** | **Partially — finding SR-TM-2 (minor).** The ADR-0025 accepted risk is bounded by "LLD sets the per-value length cap", but the LLD's 512-char statement applies to the *save-time declaration*, not the runtime filter values, and the contract's filter params carry no `maxLength`. Batch-side caps are covered |
| TM-9 | **Elevation/tampering:** queue message forgery — an unauthorized principal submits an adoption batch over the async entry | `inventory-adoption-intake` queue + consumer | L/H | Queue policy grants `sqs:SendMessage` only to submitters' execution roles (scoped cross-stack grants); consumer trusts the queue as the authz boundary | **Yes (design) / verify (code)** — Security and IAM + AR-1 grants table; CDK policy check owed at code review (devops/backend) |
| TM-10 | **Spoofing:** forged adoption confirmation callback (state flip, cancelled-batch apply) | callback receiver | L/H | Delivered HMAC + constant-time compare + 5-min replay window; adoption lookup requires `external_ref` + state `dispatched`; guarded transition; cancelled-batch divergence record | **Yes** — Security and IAM (callback authentication, no new secret/path); adoption branch reuses the delivered receiver |
| TM-11 | **SSRF:** query parameters (or the entry id in a read-by-id path) redirect an outbound call off the registered host | hub invoke seam (step 4c), inventory-sync read handlers | L/H | Per-value URL encoding; SSRF guard on the **fully-built** URL after substitution; host pinned to the registry `baseUrl`; https/443/IDNA/IP-pinning/no-redirects transport; path values `quote(safe="")` | **Yes** — ADR-0025 + LLD (step 4c < guard at step 6; "host pinning unchanged"); verified in `ssrf.py`/`invoke.py` (§5.4). Query string cannot alter the parsed host; entry-id path traversal encoded (TM-13) |
| TM-12 | **Tampering:** registry save declares a malformed `queryParams` mapping (or a poisoned registry entry redirects calls) | hub registry save-time validation | L/M | Save-time 400 mirroring `pathParams` (mapping must be a non-empty payload field name); queue-transport ops may not declare it; registry writes stay behind delivered hub gating | **Yes** — spec delta (save-time requirement) + ADR-0025 item 2. Hardening note (name charset) folded into SR-TM-2 |
| TM-13 | **Tampering:** crafted entry id in a read-by-id path escapes the operation path (`../`, `?`, `#`, `@`) | inventory-sync → hub `pathParams` read | L/M | `quote(value, safe="")` on path values (encodes `/ ? # : @ [ ] %` + control chars); missing value → non-retryable, no request sent | **Yes** — delivered ADR-0018 behavior, verified in `invoke.py:_resolve_path_params`; re-verify at code review |
| TM-14 | **Information disclosure / tool overreach:** an agent (or a prompt-injected agent) reaches the new side-effecting tools (adoption create/cancel/retry) or reads across the estate | MCP tool surface (AgentCore Gateway), agents | L/H | Cedar default-deny: `submitAdoptionBatch` system clients only if explicitly listed; `manageAdoptionBatch` excludes system clients entirely; `readInstalledBase` pins the PO client only — no agent client is granted anything by this change; side-effecting tools must enter the confirmation set when change 12 grants agent access; tool outputs (SoT entries) are untrusted input (§2.5) | **Yes** — LLD › MCP and agents + Cedar table; no new tool definitions, no eval changes. Build verification: confirm Gateway exposure does not bypass handler Cedar (it cannot — authz is handler-side) |
| TM-15 | **Information disclosure:** secrets or target response bodies leak into logs, events, error bodies, step results | all new handlers | M/M | No durable steps (no durable execution — nothing to leak into step results); logs redacted + payload hashes; 400/503 bodies name item/entry/system/reason only, never the target's body; boundary rule 6 secret guard on every envelope; consumer env drops the callback secret | **Yes** — LLD › Security and IAM + Error model; adoption events carry references + TMF fields only |
| TM-16 | **Repudiation:** adoption events mis-scoped or bypassing the publish boundary (missing orderid exploited as a loophole; duplicate events) | event-hub boundary, outbox | L/M | Boundary rule 4 requires `orderid` only when the TMF event name contains `Order` — none of the five names does (verified in `publish.py`); rules 3/5/6 still apply (correlationid, component consistency, eventId==id, secret guard); outbox same-transaction rows + guarded rollup = exactly one event per committed transition | **Yes** — D11 closed at LLD (m-1629 item 8); re-verified against code (§5.5) |
| TM-17 | **Denial of service / abuse:** simulator read surface or seeding abused beyond the demo | inventory simulator | L/L | Reads side-effect-free + idempotent; seed/scenario admin-gated (`cognitoBearer`, admin role — delivered control pattern); `X-Api-Key` on data endpoints (delivered secret); no new secret; reset clears seeded state; simulator publishes no events | **Yes** — D14 + simulator contract (verified: `/_sim/inventory/seed` and `/_sim/inventory/scenario` are `cognitoBearer` admin). Public exposure is the delivered simulator posture (§5.6) |
| TM-18 | **Tampering:** mass assignment on the new resources (adoption create, order items, callback bodies) | contracts + handlers | L/M | Closed Pydantic models at every boundary; `AdoptionBatchCreate`/`AdoptionEntryCreate` closed; `@type` strict (m-1366 posture); `installedBaseReference` closed shape `{id, inventoryType}`; callback payloads validated before any state change; no PATCH added by this change | **Yes** — LLD › Input validation + Contracts. Build verification: `additionalProperties: false` on the new closed schemas + Pydantic `extra="forbid"` |
| TM-19 | **Repudiation:** DLQ redrive replays adoption/order messages causing duplicate state | adoption intake DLQ (maxReceiveCount 5), delivered DLQs | L/M | Replay is effect-free: `UNIQUE(idempotency_key)` + entry-state guards + stable per-entry SoT keys; permanent 400s are logged+acked, only 503-class redelivers; product-ordering retry-with-same-key creates exactly one order | **Yes** — Error model (async classification) + Adoption lifecycle; §4 DLQ-replay row |
| TM-20 | **Information disclosure:** 400/503 bodies or events disclose another customer's data through validation reads | product-ordering lifecycle validation errors | L/M | Error hygiene: bodies name the item, the entry and the reason class only — never the target's response body or internal detail (threat-model-1/agreement precedent) | **Yes** — LLD › Per-item validation step 2 + Error model |

## 4. Galaxy-specific checks

| Check | Result |
|---|---|
| **SSRF via registry URLs** (allowlist; block private, link-local, metadata ranges) | **Covered.** The only outbound path is the hub's pinned transport (https/443-only, IDNA host, registered-host pinning, every resolved IP validated against private/loopback/link-local/169.254.169.254/reserved/multicast/unspecified + `2002::/16`, no redirects, fresh resolve per call — verified in `ssrf.py`). The new `queryParams` surface runs at step 4c, **before** the guard at step 6, which validates the fully-built URL; the query string cannot alter the parsed host. inventory-sync never builds an outbound URL itself (fixed stack-config envs; T-8/T-4 precedents). Residual hardening: value length cap — SR-TM-2. |
| **Callback spoofing** (HMAC or OAuth, replay protection) | **Covered, unchanged.** Delivered HMAC over `"<timestamp>.<raw body>"`, constant-time compare, 5-minute replay window; the adoption confirmation leg adds no new secret and no new auth path; timestamp convention pinned to epoch seconds in the contract (resolves m-1074/m-1075's contract half). Adoption lookup requires `external_ref` + entry state `dispatched`; confirmation-id idempotency makes redeliveries no-ops; confirmations landing on cancelled batches take the divergence record, never applied. |
| **IDOR** (a PM sees only assigned customers, enforced by Verified Permissions) | **Partially covered — SR-TM-1 (major).** Installed-base reads: properly gated (`readInstalledBase` excludes `customerProjectManager`; PM → 403; VP outage → 503). But `GET /adoptionBatch*` / `GET /adoptionEntry*` are pinned "Authentication only" in the contract and design, and the shared user pool + shared PKCE web client audience (boundary 1) lets any pool user — including PMs — enumerate batches and entries carrying customer/site inventory payloads. The platform's own precedent for this exact class (`viewOrchestrationData`, m-1129/TM-ORCH-01) gates such reads and deliberately excludes the PM role. Pre-existing same-class gap: the delivered auth-only `GET /inventoryProjection` (SR-TM-4, observation). |
| **Prompt injection through tool outputs and documents; agent tool overreach** | **Covered for this change.** The new operations join the MCP tool surface automatically, but Cedar is default-deny per client: `submitAdoptionBatch` admits system clients only if explicitly listed, `manageAdoptionBatch` excludes system clients entirely, `readInstalledBase` pins only the product-ordering client — **no agent client gains access from this change**; handlers authorize fail-closed regardless of the Gateway path. When change 12 grants an inventory agent access, the side-effecting adoption tools (create/cancel/retry) must enter the agent confirmation set and tool outputs (SoT entries, adoption results) must stay untrusted input per §2.5 — carried forward as a change-12 obligation, not a gap here. |
| **Secrets in durable step results, logs or events** | **Covered.** No durable executions in this change (D9) — there are no step results to leak into; logs carry redacted summaries + payload hashes; 400/503 bodies and `last_error` name item/entry/system/reason only, never the target's body; every envelope passes boundary rule 6 (`assert_no_secrets`, fixed rejection message); the adoption consumer's env drops the callback-secret vars (TM-IS-04); no new Secrets Manager secret; model API keys untouched and never returned by any API. |
| **Mass assignment in TMF PATCH** | **Covered (no PATCH added).** New create surfaces are closed: `AdoptionBatchCreate`/`AdoptionEntryCreate` closed payloads with the delivered `InventoryInput` oneOf, `@type` strict throughout (m-1366 option (a)), `installedBaseReference` a closed `{id, inventoryType}` shape enforced at intake, callback payloads validated before any state change. Build verification: `additionalProperties: false` + Pydantic `extra="forbid"` on the new schemas (TM-18). |
| **DLQ replay safety (idempotency)** | **Covered.** Adoption intake DLQ (`maxReceiveCount` 5): redrive replays hit `UNIQUE(idempotency_key)` (original result returned, no second batch), entry-state guards (a replayed dispatch/confirmation is a no-op) and stable per-entry SoT keys (applied exactly once). Product-ordering DLQ: 400-class rejections are permanent (logged+acked), 503-class transient; retry with the same key creates exactly one order (gateway + `UNIQUE(external_id)`). Sweeper re-dispatch uses the same key. Retry ownership stays layered (sweeper = entries, SQS = events, fallout = exhausted; no layer retries another's failure). |
| **DSQL safety** (§8.4) | **Design-conformant.** Parameterized SQL only; every filter/sort field promoted to typed columns (`payload` is the sole opaque jsonb); `state` text + CHECK; `CREATE INDEX ASYNC`; one DDL per migration; sequences N/A; additive `NOT VALID` + async-validated CHECKs on the delivered tables. Migration-number collision handling noted (m-0927 lesson). |
| **Idempotency / dual entry** (§8.2) | **Covered.** Adoption: sync REST + dedicated queue over one accept module; two-layer dedupe (principal-scoped `IdempotencyGateway` fast path + `UNIQUE(idempotency_key)` cross-entry/cross-principal guard); duplicates return the original result. Lifecycle intake: validation lives inside the delivered `_accept` core, so both entries run it identically. |

## 5. Focus areas

### 5.1 Installed-base read authorization

**Question: can a caller read another customer's installed base (TMF637/638/639
reads)? Is the scoping enforced server-side?**

- **Enforcement is server-side and fail-closed.** Every read requires a valid
  Cognito JWT (401, handler-side so the TMF `Error` body survives) **and** a
  Verified Permissions decision on `readInstalledBase` (403 on explicit deny +
  audit; VP outage → 503 `PolicyServiceUnavailable`, never access). The seeded
  policy admits only `User` principals with roles order-operations /
  integration / admin, plus the **CDK-interpolated** product-ordering M2M
  client id (never a literal). `customerProjectManager` is not granted → a PM
  gets 403 on the read surface. Build-stage verification is pinned (m-0015
  lesson: moto cannot prove Cedar) including "the product-ordering M2M client
  accepted on `readInstalledBase`".
- **Within the admitted roles, reads are estate-wide by design.** The
  `customerId` filter is optional and caller-supplied; an order-operations /
  integration / admin caller can read any customer's entries, unfiltered
  included. That matches the platform's posture for internal ops roles
  (cf. `viewOrchestrationData`: internal roles get blanket reads, the PM role
  is excluded, row-filtering is not implementable at the Cedar layer —
  customer-scoped views come from the assignment-filtered projections). The
  read API is **not** a PM surface: no portal role is granted, and no new UI
  exposes it.
- **Integrity properties hold:** never projection-served (no code path from a
  read to `inventory_projection` — D3); unassigned type → 400; source
  unavailable → 503 naming the source, never an empty/stale substitute; no
  cache; entries stamped `sourceSystem` + `readAt`.
- **The product-ordering M2M edge** (read-by-id only, pinned client, fixed
  URL env, no redirects, Pydantic-validated response, `href` never fetched)
  can read any customer's entry by id — required for intake validation of
  arbitrary orders from a trusted first-party sender; bounded by the 10 s
  timeout and the fail-closed 503 mapping.
- **Gap found:** the adoption family's *reads* are not gated the same way —
  **SR-TM-1 (major, §6)**. The live-read surface is properly permission-gated;
  the batch/entry read surface that carries the same class of customer data is
  auth-only.

### 5.2 Lifecycle validation and the R-1 (action-trust) closure

**Question: does the installed-base reference check actually gate lifecycle
orders, and is roadmap #28's accepted residual risk R-1 (sender-declared
`action` trusted for retired+modify/delete) now closed?**

**The gate is real, and it covers every entry:**

- Any item with `action: modify | delete` **must** carry an
  `installedBaseReference`; a missing reference is a 400
  `InstalledBaseValidationFailed` naming the item — enforced at intake, no
  read needed. Unknown entry → 400; non-active entry → 400 naming the state
  (e.g. `terminated`); **whole order, no order created**.
- The validation step lives **inside the delivered `_accept` core** (verified:
  `services/product-ordering/src/product_ordering/accept.py:207` is the shared
  accept core for both the sync router and the SQS consumer; the revision
  guard at step 4 runs in the same core) — so sync, async **and revision
  (`supplements`) submissions are all gated identically**; a revision item
  labelled `modify` must also reference an existing active entry.
- Position: routing → catalog → **lifecycle** → agreement → transaction, all
  before any write; `add`/`noChange`-only orders skip it (no extra hop).
- Failure hygiene: 503 `InstalledBaseUnavailable` is transient (key not
  consumed, retry creates exactly one order); 400-class is permanent; error
  bodies never echo the target's body.
- Orthogonal to #28 as designed: #28 relaxes *catalog version* acceptance for
  lifecycle items; #11 validates the *installed-base reference*. Both run.

**R-1 verdict: substantially mitigated — closed as scoped, with one recorded
residual (SR-TM-3, minor).**

- **What R-1 was:** a `manageProductOrder` holder could label a genuinely
  new-sale item `modify`/`delete` (a sender-declared field with no server-side
  check anywhere) and thereby cite a retired catalog version, bypassing the
  new-sales block (#28 threat-model R-1 / TM-1/TM-9, m-1577/m-1578).
- **What this change closes:** the action is no longer the only trust anchor —
  a lifecycle-labelled item must now cite a **real, existing, `active`
  installed-base entry**, verified live from the assigned source of truth over
  both entries and revisions. The *accidental* or *cheap* mislabel is gone:
  there is no longer a code path that accepts a lifecycle action without an
  installed-base reference. Every accepted reference is recorded on the order
  item (entry id, type, source system, read timestamp) and rides the create
  event — post-hoc detectability is now stronger than #28's interim state, and
  the m-1577 ask ("schedule #11 before live-CPQ onboarding") is being met by
  this change.
- **What remains (the residual):** the reference is *still*
  sender-declared and **not bound to the item**. Intake does not check that
  (a) the entry belongs to the order's customer/party, (b) the entry's
  product/service matches the item's `productSpecification`, or (c) a revision
  item corresponds to an original-order item (TM-9's consistency family). A
  determined `manageProductOrder` holder can therefore still pass a new sale
  off as a lifecycle action by citing *any* existing active entry (including
  another customer's) plus a retired version. The bypass is harder (must know
  or obtain a valid active entry id — the CPQ client has no
  `readInstalledBase` grant), louder (the borrowed reference is persisted and
  evented), and bounded (trusted first-party M2M senders only; commercial-
  policy breach, not confidentiality/integrity/availability), but it is not
  mechanically impossible.
- **Disposition:** full closure requires reference↔item consistency validation
  (customer match, product-family match, revision-item match). That semantic
  layer is explicitly out of this change's scope ("reference-level validation
  only"; action semantics, allowed-action matrix OM-LIF-02 and move
  coordination belong to change 12 `add-lifecycle-action-set`). The right
  track is **change 12's design**: bind the recorded `installedBaseReference`
  to the order's party and the item's product at execution time (or at intake
  if the analyst folds it in). Recorded as **SR-TM-3 (minor)** — red-flag to
  factory + in-thread reply closing the procedural asks on m-1577; R-1's
  acceptance record (m-1578) should be amended to note the residual's new
  home. **Not** a CHANGES_REQUESTED issue for this change: the spec delta
  (analyst-owned) requires existence + `active` only, and the design
  implements exactly that within its stated boundary.

### 5.3 adoptionBatch integrity

**Question: can cancellation be abused, or a batch double-applied?**

- **Double-apply: no, by construction.** Three independent layers, all
  pinned in the LLD: (1) batch level — `UNIQUE(idempotency_key)` on
  `adoption_batch` is the cross-entry, cross-principal guard; a duplicate on
  either entry rolls back and returns the **original** result (no second
  batch, no second event); the `IdempotencyGateway` fast path is
  principal-scoped on top. (2) Entry level — the per-entry key
  `<batchId>#e<index>` is stable across resubmission, sweeper re-dispatch and
  operator retry, and the SoT applies each entry exactly once (delivered
  idempotent-apply semantics; simulator keying tuple extended for adoption
  creates). (3) State level — every writer is a guarded transition
  (`UPDATE ... WHERE id AND state = expected`): callback vs sweeper
  confirmation → one wins, the other no-ops; rollup recomputes from fresh
  entry states under bounded OCC retry, so a lost race is a clean no-op or
  409 — never a double projection write or double event (event row commits
  with the state row or not at all). Timed-out invocations redeliver
  effect-free (the delivered comment's posture).
- **Cancellation abuse: bounded.** `manageAdoptionBatch` is **User-only**
  (order-operations; admin via the blanket permit; system clients
  deliberately excluded — "a machine never drives fallout recovery"). Cancel
  is a guarded `accepted → cancelled` with **no call to any SoT**; post-first-
  dispatch → 409 `PastPointOfNoReturn` naming the dispatched count, entries
  not recalled; already-cancelled → idempotent no-op. The cancel-vs-dispatch
  race is doubly handled (guarded transition + per-chunk batch-state re-check
  in the dispatch loop; the divergence record for a confirmation landing on a
  cancelled batch: log + metric + fallout, never applied, never dropped).
  Note (observation, accepted): cancel/retry are role-gated, not
  batch-owner-scoped — any order-operations operator can cancel or retry any
  batch. That is the correct posture for a shared ops queue; recorded here so
  it is a decision, not an oversight.
- **Retry integrity:** valid only with ≥1 `failed` entry (else 409
  `StateConflict`); `rejected` entries are terminal and not retryable; failed
  entries re-enter with the **same** per-entry key, the batch re-enters
  `inProgress` guarded (+ event), fallout resolves in the confirmation
  transaction, rollup re-evaluates (`partial → completed` when the last failed
  entry adopts).
- **Async-entry trust:** the consumer runs no Cedar — the queue **is** the
  authorization boundary (IAM-only `sqs:SendMessage` to submitters' execution
  roles; messages carry no caller token). Design-correct (delivered AR-1
  pattern); the CDK policy grants are a **code-review verification item**
  (TM-9): confirm the new queue's resource policy admits no broader principal
  than the delivered intake queues.
- **Resource-exhaustion:** batch ceiling 200 (contract pins the platform max),
  sequential chunked dispatch (10), hub per-system rate limit on every call,
  invocation budget guard (consumer 60 s; undispatched entries stay `pending`
  for the sweeper). A malicious *authorized* submitter can still queue
  legitimate-but-large batches — bounded, rate-limited, and within the
  order-operations trust scope.

### 5.4 Query-parameter substitution (ADR-0025) — injection and SSRF

**Question: can query parameters be an injection or SSRF vector (URL-encoding,
host allow-list)?**

- **SSRF: no, within the delivered guard's strength.** The substitution runs at
  invoke-pipeline step 4c — after the registry/operation lookup and
  `pathParams`, **before** the SSRF guard (step 6), which validates the
  **fully-built** URL. The guard (verified in `ssrf.py`) parses the final URL,
  pins the host to the registry entry's `baseUrl` host, and resolves+pins
  every IP (private/loopback/link-local/169.254.169.254/reserved/multicast/
  `2002::/16` blocked), https/443-only, IDNA-normalized, redirects never
  followed, fresh resolve per call. A query string sits after `?` and cannot
  alter the parsed host, port or scheme; the spec's fourth scenario pins
  "a call to a non-registered host is impossible regardless of the query
  parameters". The registry `baseUrl` itself remains validated at save time
  (delivered). inventory-sync never constructs an outbound URL (fixed stack
  config only).
- **Query injection: contained.** Values are URL-encoded per value
  (`quote`-class encoding; the spec pins `cust 1&x=2` → `cust%201%26x%3D2`
  with no injected parameter). Parameter **names** come from the registry
  declaration — trusted config of the same class as the operation path, set at
  save time by integration engineers behind the delivered hub gating, with
  save-time validation mirroring `pathParams` (400 on a malformed mapping, no
  entry created). Even a pathological name lands after `?` and cannot move the
  host; hardening note (constrain the name charset at save time) folded into
  SR-TM-2.
- **Read-by-id path injection: contained by the delivered ADR-0018 behavior**
  (verified in `invoke.py:_resolve_path_params`): every `{name}` resolves via
  `quote(value, safe="")`, which encodes `/ ? # : @ [ ] %` and control chars —
  an entry id like `../../admin` or `x?y=1` cannot escape the path or split
  the query; a missing value is non-retryable with **no request sent**. The
  caller-supplied entry id (from a TMF622 item) flows through this path —
  re-verify at code review that the new read operations reuse
  `_resolve_path_params` verbatim (TM-13).
- **Gap (SR-TM-2, minor): the per-value length cap the ADR's accepted risk
  leans on is not actually set for runtime values.** ADR-0025 bounds long
  filter values by "the same input-validation limits as path parameters (LLD
  sets the per-value length cap)"; the delivered `pathParams` substitution
  applies no value-length limit, and the LLD's "512 characters" sentence
  describes a **save-time 400 on the declaration** (the mapping's payload
  field names) — not the caller-supplied filter values at invoke time. The
  contract's filter parameters (`customerId`, `siteId`, `specificationId`,
  `state`, `fields`, `batchId`, `result`, `inventoryType`) carry no
  `maxLength` (verified: only `limit` has `maximum: 1000`, `offset` default 0).
  Impact is low (no host escape; URL-length pressure absorbed by API Gateway /
  SoT; demo scale), but the accepted-risk bound is currently void — set
  `maxLength` on the filter params (contract + Pydantic at the inventory-sync
  boundary, e.g. 256–512) and/or an invoke-side value cap in the hub, so the
  ADR's risk statement is true.
- **Semantic trap to pin at build (not a design defect):** "present and
  non-empty" must treat the integer `0` as **present** — `offset=0` is the
  first page and must be appended (a falsy-check would silently drop it; the
  registry seeding always includes `offset`/`limit` with defaults 0/50).
  Name the rule in the implementation note and pin it with a test (the spec's
  second scenario covers omission of *absent* fields; add `offset=0`
  inclusion).

### 5.5 Batch-scoped adoption events (D11 boundary closure)

**Question: D11 closed (no `orderid` required) — confirm the envelope
validation still can't be bypassed.**

Verified against `services/event-hub/src/event_hub/publish.py` (rules read
directly):

- **Rule 4** requires `orderid` only when the TMF event name (last segment of
  `type`) contains `Order`. None of the five adoption-family names does
  (`InventoryAdoptionStateChangeEvent`, `ProductStateChangeEvent`,
  `ServiceStateChangeEvent`, `ResourceStateChangeEvent` — and the delivered
  order-scoped `ProductOrderCreateEvent` still requires it). **No boundary
  configuration is needed; D11/m-1629 item 8 is confirmed.** The absence of
  `orderid` is not a loophole: it is the rule's own name-based scope, not a
  producer-controlled bypass — a producer cannot suppress `orderid` on a
  genuinely order-scoped event by renaming anything (the `type` is
  component-bound and the name is the TMF event name).
- **The remaining rules still bind the adoption family:** rule 3 `correlationid`
  required on every envelope (matches the spec); rule 5 type/source component
  consistency (`galaxy.inventory-sync.*` vs `urn:galaxy:inventory-sync`) and
  `data.eventId == id` + `data.correlationId == correlationid` (consumer
  dedupe intact); rule 0 subject bound + non-empty (subject = batch/entry id);
  rule 6 secret guard on the whole envelope with a fixed rejection message.
- **Publish authorization is unchanged:** dedicated M2M publisher bound to
  `sourceComponent == "inventory-sync"` (ADR-0001) — the only write path to
  the bus; outbox rows commit in the same DSQL transaction as the state change,
  exactly one event per committed transition (guarded rollup), sweeper
  republishes stragglers.
- **No bypass found.** The boundary is, if anything, stricter than the
  adoption family needs.

### 5.6 Simulator read surface

**Question: seeded, side-effect-free — can it be abused beyond the demo?**

- **Data endpoints** (`GET` collections + by-id): `apiKeyAuth` like every
  delivered inventory endpoint (the delivered API-key secret; **no new
  secret**). Reads are spec-pinned side-effect-free and idempotent (repeated
  reads identical, state unchanged — a test scenario). Filter values are
  matched against held items — no SQL; build/code-review check: confirm the
  filter matching cannot inject into the simulator's DynamoDB key/index
  construction (TM-17 hygiene, backend).
- **Control plane** (verified in the contract): `POST /_sim/inventory/seed`
  (1–500 entries, merge-by-id, deterministic ids, cleared by reset) and
  `PUT /_sim/inventory/scenario` (incl. the new read scenarios
  `happy-path`/`reject`/`timeout`) are `cognitoBearer` with the **admin
  role** — the delivered `/_sim/inventory` control pattern. Seeded data is
  demo estate (synthetic customer/site ids); the `timeout` scenario is an
  admin-selected self-DoS of the demo only, reset restores.
- **No events** (delivered posture — the simulator publishes nothing), no new
  IAM, no new secret, reset semantics unchanged. Public reachability of the
  simulator stack is the delivered ADR-0008 posture (it stands in for an
  internet-reachable external system); the read surface adds no capability
  beyond what the API key already grants.
- **Verdict: no abuse path beyond the demo found at design level.** Two
  code-review verifications carried: apiKeyAuth on every new read route (no
  accidentally public route) and the admin gate on `/_sim/inventory/seed`.

## 6. Findings

One board message per finding, addressed to the owner (reviewer protocol).

### SR-TM-1 — adoption batch/entry reads are authentication-only: cross-customer adoption data reachable by any pool user, including customer PMs

- **Severity:** major · **Owner:** technical-designer · **Board:** challenge → `@technical-designer`
- **Where:** `openspec/changes/add-installed-base-read-and-adopt/design.md` › Handlers (adoption handlers: "batch/entry reads (auth only)") and › Contracts (inventory-sync 1.1.0 row); `contracts/openapi/inventory-sync.yaml` (`GET /adoptionBatch`, `GET /adoptionBatch/{id}`, `GET /adoptionEntry`, `GET /adoptionEntry/{id}` — descriptions "Authentication only"); `infra/lib/inventory-sync-stack.ts:332` (audience = shared web client + submitter + product-ordering M2M); `infra/lib/identity-stack.ts` (single shared `WebClient`; `customerProjectManager` group in the same pool).
- **Explanation:** The shared Cognito user pool and the single PKCE web client serve both Studio and Project Portal users, and that web client is in inventory-sync's audience — so **any authenticated pool user, including a customer PM, can call `GET /adoptionBatch` and `GET /adoptionEntry`** and enumerate every adoption batch and entry: customer ids, site ids, and the full inventory payloads of other customers' estates. This violates AGENTS.md §8.6 ("A PM sees only assigned customers"), contradicts this change's own gating rationale (D3: installed-base reads are permission-gated via `readInstalledBase` precisely because the delivered auth-only reads are too weak — the adoption payloads are the *same data class*), and runs against the platform's explicit precedent for this class: `viewOrchestrationData` (m-1129/TM-ORCH-01, `infra/lib/identity-stack.ts:1012-1015`) gates cross-customer reads with a Cedar action **deliberately not granted to `customerProjectManager`**, with the comment "token-only reads would expose every customer's plans to any authenticated caller".
- **Fix guidance (either):** (a) add a fourth fail-closed Cedar action for the adoption family reads (e.g. `viewAdoptionBatch`, applied to `AdoptionBatch`/`AdoptionEntry` resources, granted to order-operations/integration/admin Users — never `customerProjectManager`; the pinned product-ordering client is *not* needed for reads of batches), and update the contract descriptions + the build-stage Cedar verification list; or (b) if the designer/factory judge the data class acceptable at auth-only, record that acceptance explicitly on the board with the precedent rebutted — do not leave the asymmetry implicit. Option (a) is the consistent choice.
- **Threat rows:** TM-3.

### SR-TM-2 — ADR-0025's accepted-risk bound (per-value length cap) is not actually set for runtime filter values

- **Severity:** minor · **Owner:** technical-designer · **Board:** challenge → `@technical-designer`
- **Where:** `docs/adr/0025-hub-invoke-query-parameter-substitution.md:99-101` ("Risk accepted … bounded by the same input-validation limits as path parameters (LLD sets the per-value length cap)"); `design.md` › Security and IAM › Input validation (the "512 characters … save-time 400 on the declaration" sentence — that caps the *declaration's* payload field names, not the caller-supplied values); `contracts/openapi/inventory-sync.yaml` (filter params `customerId`/`siteId`/`specificationId`/`state`/`fields`/`batchId`/`result`/`inventoryType` — no `maxLength`; only `limit` has `maximum: 1000`).
- **Explanation:** The delivered `pathParams` substitution applies no value-length limit, so "the same limits as path parameters" bounds nothing; the LLD's stated cap applies at registry save time to declarations, while the unbounded values flow caller → inventory-sync (no contract/boundary `maxLength`) → hub query string at invoke time. Low impact (no host escape — the SSRF guard pins the host regardless; URL-length pressure absorbed by API Gateway/SoT), but the ADR's accepted risk is currently void as written.
- **Fix guidance:** add `maxLength` (suggest 256–512) to the new filter/query parameters in `inventory-sync.yaml` (and mirror in the Pydantic read-handler models); optionally a hub invoke-side cap on substituted values. While there: (1) pin the "present and non-empty" semantics for integers — `offset=0` **must** be appended (falsy-zero trap; add a test); (2) constrain the `queryParams` **name** charset at save time (e.g. `[A-Za-z0-9._-]+`) as defense-in-depth, since names enter the URL raw (trusted-config class, but cheap to bound).
- **Threat rows:** TM-8, TM-12.

### SR-TM-3 — R-1 is substantially mitigated by this change, not fully closed: the installed-base reference is not bound to the order item (residual → change 12)

- **Severity:** minor (residual-risk tracking) · **Owner:** factory (track); change 12 `add-lifecycle-action-set` (close) · **Board:** red-flag → `@factory` + in-thread reply on m-1577
- **Where:** `openspec/changes/allow-retired-versions-for-lifecycle-orders/factory/threat-model.md:168` (R-1); this change's `design.md` › Product-ordering lifecycle intake validation (reference = existence + `active` only; "action semantics reserved to change 12"); `specs/product-ordering/spec.md` (the requirement text).
- **Explanation:** See §5.2. The reference check gates every lifecycle entry (sync/async/revision; missing/unknown/non-active → whole-order 400) and makes the #28 bypass harder, costlier and recorded — but a `manageProductOrder` holder can still cite *any* existing active entry (including another customer's) because intake does not check entry↔order-customer, entry↔item-product or revision-item↔original-item consistency. Full closure is the reference↔item binding, which belongs to change 12's semantic layer (this change's boundary explicitly excludes it; the spec requires existence + `active` only).
- **Fix guidance (factory):** amend the R-1 acceptance record (m-1578) to note the residual's new home, and add "bind the recorded `installedBaseReference` to the order's party and the item's product (and revision-item consistency)" to change 12's design inputs. No fix owed here by technical-designer or solution-architect — the design implements its decided scope.
- **Threat rows:** TM-4.

### SR-TM-4 — pre-existing: the delivered auth-only `GET /inventoryProjection` exposes the same data class to any pool user (observation, outside this change)

- **Severity:** minor (pre-existing, observation) · **Owner:** factory (schedule or record) · **Board:** red-flag → `@factory`
- **Where:** `services/inventory-sync/src/inventory_sync/router.py:24` (`GET /inventoryProjection | /{id}` — "auth-only"); same audience reasoning as SR-TM-1.
- **Explanation:** The projection (confirmed inventory state per customer/site/order) is readable auth-only today — the same §8.6-class exposure SR-TM-1 addresses for adoption data, delivered before this change. This change does not worsen it (installed-base reads deliberately bypass the projection; adoption reads are the new surface). Raised so the factory can decide whether the projection read gets the same treatment (a `viewInventoryProjection`-style action, or a recorded acceptance) in a follow-up — not this change's debt.
- **Threat rows:** TM-2 (context), §4 IDOR row.

## 7. Verdict

> **Superseded for cycle 1 by §8 (re-verification, 2026-12-15): the fixes for
> SR-TM-1/SR-TM-2 landed and check out — re-issued verdict PASS (§8.4).** The
> original cycle-1 verdict is kept below as the record of what was asked.

**CHANGES_REQUESTED** — one major design-level gap (SR-TM-1: ungated
cross-customer adoption reads, owner technical-designer) plus three minors
(SR-TM-2 technical-designer; SR-TM-3 and SR-TM-4 factory/tracking).

Everything else the focus areas demanded is covered and verified against the
delivered code: the read surface is fail-closed Cedar-gated and never
projection-served (§5.1); the lifecycle reference check gates every entry
including revisions, with R-1 substantially mitigated and its residual
routed to change 12 (§5.2); adoption double-apply and cancel abuse are
guarded at three independent layers (§5.3); the query-parameter surface
cannot escape the registered host and the read-by-id path is
encoding-protected (§5.4); the batch-scoped event family passes the publish
boundary without bypass (§5.5); the simulator read surface adds no abuse
path beyond the demo (§5.6).

**Build-stage verification items carried forward** (code review, not design
issues): the new queue's IAM resource policy admits only the submitters'
roles (TM-9); `additionalProperties: false` + `extra="forbid"` on the closed
create schemas (TM-18); the read-by-id operations reuse `_resolve_path_params`
verbatim (TM-13); `offset=0` is appended, absent fields are omitted (SR-TM-2);
apiKeyAuth on every new simulator read route and admin gate on
`/_sim/inventory/seed` (TM-17); Cedar build-stage suite includes the pinned
PO client on `readInstalledBase` and (if SR-TM-1 fix (a) lands) the new
adoption-read action's grants/denials.

## 8. Re-verification — cycle 1 (2026-12-15, after the technical-designer's fix pass)

Fix pass recorded on the board: decisions m-1697, answers m-1695 (SR-TM-1)
and m-1696 (SR-TM-2); threads m-1665/m-1666 marked `fixed`. SR-TM-3/SR-TM-4
(factory-owned, closed) were not re-litigated. Re-verified against the
**updated** artifacts (contracts re-parsed, design.md re-read,
`npx openspec validate add-installed-base-read-and-adopt --strict` →
**valid**).

### 8.1 SR-TM-1 (major) — VERIFIED FIXED

Option (a) taken (the consistent choice); auth-only acceptance (b) not taken.

- **Contract (`contracts/openapi/inventory-sync.yaml`, re-parsed):** all four
  adoption reads (`GET /adoptionBatch`, `/adoptionBatch/{id}`,
  `/adoptionEntry`, `/adoptionEntry/{id}`) now declare the fail-closed
  `viewAdoptionBatch` Cedar decision in their descriptions and carry `403`
  (Forbidden) + `503` (ServiceUnavailable) responses; the info auth paragraph
  gates the family with the cross-customer-payload rationale. No "Authentication
  only" wording remains on these operations.
- **Design › Handlers (router row):** "batch/entry reads (auth + Cedar
  `viewAdoptionBatch` — 403 without it, VP error → 503; threat-model SR-TM-1)".
- **Design › Security and IAM (Cedar table):** the fourth action
  `viewAdoptionBatch` — principal types `['User']` only; policy
  `name/inventoryViewAdoptionBatch` permits **order-operations + integration +
  admin roles only**; `customerProjectManager` deliberately excluded (the
  `viewOrchestrationData` precedent, m-1129/TM-ORCH-01); the product-ordering
  M2M client **not** granted (intake reads ride `readInstalledBase`); system
  clients excluded. Fail-closed semantics unchanged (deny → 403 + audit; VP
  outage → 503, never access). The section records that the LLD supersedes the
  HLD's "three actions" count (HLD is architect-owned; its wording is
  satisfied by the first three) — the right ownership handling.
- **Cross-customer enumeration is closed:** a Project Portal PM's token passes
  authN (shared pool/web client — unchanged) but hits the Cedar deny → **403**
  on every adoption read; a VP outage → 503, never data. The regression is
  pinned twice: Security › build-stage verification ("denies
  `customerProjectManager` on `viewAdoptionBatch`"; PO client denied on it) and
  Test design hooks item 4 ("`customerProjectManager` denied 403 on
  `viewAdoptionBatch` while order-operations/integration are accepted (the
  SR-TM-1 regression pin — the PM enumeration path)").
- **Threat row TM-3: mitigated.** No new surface introduced by the gate
  (same routes, same handlers, one more `authorize()` call — the delivered
  fail-closed pattern).

### 8.2 SR-TM-2 (minor) — VERIFIED FIXED

Both legs plus the two semantic pins, all checked in the updated artifacts:

- **Runtime cap (the leg that was void):** `maxLength: 256` verified on the
  eight new filter/query component parameters and their `$ref` resolution on
  the actual paths — `CustomerIdFilter`, `SiteIdFilter`,
  `SpecificationIdFilter`, `InstalledBaseStateFilter` (installed-base
  collections), `InstalledBaseFields`, `AdoptionBatchFields`,
  `AdoptionEntryFields`, `AdoptionBatchIdFilter`. Enum-valued params are
  bounded by their schemas (verified: `BatchStateFilter` → `AdoptionBatchState`
  closed enum, `EntryResultFilter` → `AdoptionEntryResult`, `InventoryTypeFilter`
  → `InventoryType`). Design › Security and IAM › Input validation now states
  the two-layer bound explicitly (including that the delivered `pathParams`
  substitution bounds nothing) and pins the mirror: Pydantic `maxLength` in the
  read handlers → over-length is a TMF `400 InvalidInput` **at the
  inventory-sync boundary**, never in the hub query string. ADR-0025's
  delegated cap is now true as written.
- **Save-time name charset:** `^[A-Za-z0-9._-]{1,64}$` on `queryParams`
  **names**, 400 naming the operation otherwise — in the integration-hub
  contract's `queryParams` description (re-read; #20's additions intact;
  description-only, additive) and in the design (Contracts table + Input
  validation point 1). TMF attribute-filter names like `productSpecification.id`
  remain expressible (dots allowed).
- **Falsy-zero pin:** "present and non-empty treats the integer `0` as
  present — `offset=0` is appended; only missing/`null`/`""` omitted" — in the
  hub contract description, the design › Integration section, and the Test
  design hooks (unit test on the hub substitution; handler tests; the invoke
  payload always carries `offset`/`limit`).
- The hub deliberately keeps **no** invoke-side value cap (bound lives at the
  caller boundary where the contract can enforce it) — an acceptable
  division; the registry declarations remain trusted config.

### 8.3 New-issue sweep (fixes only) — no new defect

- **`viewAdoptionBatch` permit scope:** role set (order-operations/integration/
  admin) is consistent with `readInstalledBase`; `['User']`-only excludes
  every system client by construction; the seeded policy's bare `resource`
  slot matches the delivered pattern (handlers pass the resource string —
  build verification). No over-grant found.
- **`maxLength: 256` over-rejection risk:** none realistic — customer/site/
  specification ids are short slugs/UUIDs; a `fields=` list of dozens of
  attribute names fits well under 256; the enum-valued params need no cap.
  `X-Correlation-Id` remains uncapped (delivered posture, unchanged).
- **Stale-text sweep:** the only remaining "auth-only" mention in design.md is
  the delivered projection-reads statement (D3 rationale — true, and the
  pre-existing exposure is factory-owned/closed as SR-TM-4, not re-litigated).
  No contract, asyncapi or spec-delta text contradicts the new gate (the spec
  scenarios never asserted batch reads were ungated; gating is additive
  enforcement of "authorized caller").
- **Validator:** `npx openspec validate add-installed-base-read-and-adopt
  --strict` passes on the updated change.

### 8.4 Re-issued verdict — PASS

The major is correctly fixed (SR-TM-1 → §8.1) and the minor is correctly fixed
(SR-TM-2 → §8.2); no new defect was introduced by the fixes (§8.3). SR-TM-3
(residual R-1 binding → change 12, m-1668/closed) and SR-TM-4 (pre-existing
projection-read exposure, m-1667/closed) stand as recorded by the factory.

**Carried forward to build/code review** (unchanged from §7, with the SR-TM-1
item now concrete): the Cedar build-stage suite must include the four pinned
cases — PM denied 403 on `viewAdoptionBatch`, order-operations/integration
accepted, PO M2M client denied on `viewAdoptionBatch` + accepted on
`readInstalledBase`, audience wiring verified live; the read handlers mirror
`maxLength: 256` in Pydantic; the hub substitution treats integer `0` as
present (unit test); plus the pre-existing items (queue IAM policy, closed
schemas, `_resolve_path_params` reuse, simulator route gates).
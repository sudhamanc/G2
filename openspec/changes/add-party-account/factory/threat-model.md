# Threat model: add-party-account

Mode: `threat-model` (post-LLD, **re-run cycle 1** after the technical-designer's
TM-PA-01/02/03 reconciliation). Inputs: `proposal.md`, `design.md` (HLD D1–D12 +
LLD §1–§13, **updated in commit 3c65294**), `specs/party-account/spec.md`
(4 MODIFIED + 3 ADDED requirements, 23 scenarios), `specs/simulators/spec.md`
(3 ADDED requirements, 11 scenarios), `contracts/openapi/party-account.yaml`
(13 operations, Redocly-clean, **updated in 3c65294**),
`contracts/openapi/simulators/party.yaml` (data API + `/_sim/party/*` control),
`contracts/asyncapi/party-account.yaml` (two party-role event channels),
`docs/adr/0010` (read-only projection + pull sync), `docs/adr/0011` (PM scoping
keys on system-of-record external id), AGENTS.md §2/§7/§8.6 (binding).
Precedents: the archived add-cpq-simulator and add-product-ordering threat
models (inherited `galaxy_common.auth` / `tmf_handler` / `IdempotencyGateway` /
`policy.authorize` closures). Board: **m-0308** (LLD decision record),
**m-0310/m-0311/m-0312** (this reviewer's TM-PA-01/02/03 challenges),
**m-0313/m-0314/m-0315** (technical-designer's answers), **m-0316** (superseding
decision). This re-run verifies the fixes in commit **3c65294** and re-checks the
whole model for regressions.

**Re-run summary:** TM-PA-01 (major) and TM-PA-02/03 (minor) are **all verified
fixed** in 3c65294 (evidence per finding in §6). One **new minor** finding
(TM-PA-04, stale HLD Flow 1 diagram) is recorded; it is documentation-only and
does not block. Verdict: **PASS**.

## 1. Assets and data classification

| Asset | Classification | Where it lives | Notes |
|---|---|---|---|
| Projected references `party_customer` / `party_role` / `party_account` | **Internal / confidential — PII-adjacent** (customer names, party contact details, billing-account names) | shared DSQL cluster, `party_*` tables | `external_id` (per system of record) is the **PM-scoping key** (ADR-0011); `customer_external_id` is the typed row-filter column; `last_synced_at` makes staleness observable. Sync upserts only, never deletes (last-known-good). |
| `party_interaction` | **Internal / confidential — PII-adjacent** (interaction `content` stored as provided) | shared DSQL cluster | retrievable per party and per order; `recorded_by` audit; content never logged in full (design › Security). |
| `party_sync_run` | Operational ledger | shared DSQL cluster | trigger, scope, status, reason, counts — **never payloads** (design › Security). |
| `party_account_outbox` | Event payloads (party-role attributes) | shared DSQL cluster | py-common `OUTBOX_DDL` shape; `assert_no_secrets` before any row is written. |
| M2M client secret (`galaxy/dev/party-account/m2m-client-secret`) | **Secret** | **Secrets Manager only** (written by the ComponentIdentities provisioner, ADR-0003/0004) | read at run time by `m2m.py` from the API, consumer **and** sync functions; `GetSecretValue` scoped to the secret path; never in code, config, logs, records or responses. |
| M2M access token (client-credentials) | Bearer credential | in-memory per warm environment | never stored, never logged, never returned. |
| Cognito pool, `admin`/`orderOperations`/`customerProjectManager` roles, `identity_customer_assignment` | Access-control data (integrity-critical) | delivered identity-access; consumed as-is | the assignment table is the PM-scoping source of truth, read at decision time via the delivered `policy.authorize` helper; **read-only** for party-account. |
| Party-simulator run state (seeded customers/party roles/accounts, config, scenario) | Synthetic demo data — **no real PII, no secrets by rule** | simulator-owned DynamoDB `party-simulator-state` (on-demand, TTL) | seeded demo records only; mutable through the unauthenticated data API (accepted, §5). |
| Idempotency records | Operational | shared `galaxy-idempotency` DynamoDB (Foundation) | principal-scoped keys via the delivered `IdempotencyGateway`; **now also on the queue path** (consumer retains the table, TM-PA-03 fix), where the principal falls back to `"anonymous"` and the queue's IAM trust domain is the scoping boundary (§5). |

No durable executions in this change, so "secrets in step results" is N/A;
secrets in logs are covered by Powertools redaction + `assert_no_secrets`
(design › Security).

## 2. Trust boundaries and entry points

| Boundary / entry point | Exposure | Controls |
|---|---|---|
| Internet → `galaxy-dev-party-account` HTTP API (four base paths: TMF629/632/666 + `/galaxy/party-account/v1`) | Public | **Handler-side** Cognito JWT (RS256, cached JWKS, `token_use=access`, audience = PKCE web client + future consumer clients — delivered `tmf_handler`, required-by-default); missing/invalid → 401 TMF `Error`; no gateway authorizer (D1) so 401s keep the TMF body. |
| Caller → TMF collection + direct-item reads (`listCustomer`/`getCustomer`, `listPartyRole`/`getPartyRole`, `listAccount`/`getAccount`) | Public | `readPartyData` Cedar (fail closed): collection decision + PM row-filter, or per-item decision; deny → 403 with **no item data**; admin sees all. |
| Caller → **`resolveReferenceByExternalId`** (single-reference lookup) | Public | **Per-item `readPartyData` Cedar decision** (TM-PA-01 fix): returns the full resource, so a User principal is scoped to assigned customers (unassigned PM → 403, no item data); admins pass via `adminFullAccess`, the product-ordering M2M client via the named-Client permit `name/partyResolveReferenceClient`. **No longer authentication-only.** |
| Caller → **`resolvePartyContext`** (batch resolution) | Public | Authentication-only **but PM row-filtered** (TM-PA-02 fix): on the sync REST path a User principal's resolution query is row-filtered to assigned customer keys (ICA-09 pattern); out-of-scope references report `unresolvable` `notFound`, indistinguishable from an unknown id. Admins + async/M2M not row-filtered. |
| Caller → `listPartyInteraction`, `listSyncRun`/`getSyncRun` | Public | **Authentication-only** (operational records; accepted, §5). |
| Caller → `createPartyInteraction` | Public | `recordPartyInteraction` Cedar (admin + order-operations); deny → 403 + audit. |
| Caller → `triggerSyncRun` | Public | `triggerReferenceSync` Cedar (admin only); deny → 403 + audit. |
| SQS `galaxy-dev-party-account-commands` (+ DLQ) → consumer Lambda | IAM-only channel | `SendMessage` granted per-stack to deploy/test roles today (product-ordering / order-operations backends when they land); messages carry **no caller token**, so the consumer runs **no JWT/Cedar step** — the queue policy is the authorization boundary (product-ordering intake pattern; flagged, §5). The consumer **retains the idempotency gateway** (TM-PA-03 fix). |
| Lambda → party simulator (sync pull) | Outbound HTTPS to **fixed** `PARTY_SYSTEM_BASE_URL` | stack config, **never caller-supplied** — no SSRF surface (D10); the only outbound calls are this and the hub publish URL. |
| Lambda → hub publish boundary | Outbound HTTPS, M2M token | dedicated publisher client pinned to `context.sourceComponent == "party-account"` (ADR-0003). |
| Lambda → DSQL / Cognito JWKS / Verified Permissions / Secrets Manager | AWS-internal | IAM auth token (DSQL, no VPC); least-privilege per function (design §9). |
| EventBridge Scheduler → sync Lambda (`sync_entry.handler`) | IAM-only | plain Lambda, **no HTTP surface**, no `tmf_handler`, no JWT/Cedar env; invoked only by the scheduler rule (m-0308 item 1; §5). |
| Hub outbox sweeper → `party_account_outbox` | IAM (scheduled) | registry entry added additively; conditional `UPDATE … WHERE published_at IS NULL`. |
| Internet → `galaxy-dev-party-simulator` data API (`/customers`, `/partyRoles`, `/billingAccounts`) | Public, **unauthenticated + mutable** | vendor-style stand-in for a real source-of-truth API; holds only seeded demo records; spec scopes admin protection to the control endpoints (D8; §5 accepted). |
| Internet → `galaxy-dev-party-simulator` control API (`/_sim/party/*`: config, scenarios, seed, reset) | Public | handler-side Cognito JWT + the delivered `admin` role (CPQ-simulator D7 pattern; no new role/Cedar policy); non-admin → 403, no state change. |
| Future: party/account agent + MCP tools via AgentCore Gateway (roadmap change 12) | — (seam only) | the contract is kept strictly TMF-conformant so it doubles as the tool schema; forward obligation recorded (T-13). |

Not applicable to this change: inbound callback/webhook endpoints (the design
states "no inbound callbacks — no callback authentication needed"); hub/listener
registration beyond publishing; UIs and `localStorage` (no frontend); durable
executions, callbacks and PONR/jeopardy/rollover (party-account is plain
event-driven Lambdas + one scheduled sync).

## 3. STRIDE table

| # | Threat | Element | S/T/R/I/D/E | Likelihood / Impact | Required mitigation | Design covers? |
|---|---|---|---|---|---|---|
| T-1 | Forged/tampered/expired token accepted on the API | `galaxy_common.auth` (reused) | S | Low / High | RS256 pinning, `iss`/`exp`/`nbf`/`iat`, `token_use=access`, audience check, deterministic principal-kind rule — all closed in the identity-access threat model and inherited as-is | Yes (delivered helper) |
| T-2 | M2M client token used as a user principal (or vice versa) | Auth config + Cedar `principal is User` guard | E | Low / High | audience = PKCE web client + consumer clients; the `principal is User` guard short-circuits the roles lookup for Client principals (ICA-08); command policies never grant a blanket `Client` | Yes (design §6/§10) |
| T-3 | PM reads an unassigned customer's data via a **collection** or a **direct-item** read | `readPartyData` Cedar + row-filter / per-item decision | E | Low / High | collection decision once + PM row-filter (`WHERE external_id/customer_external_id = ANY(assigned)`); per-item decision for `getCustomer`/`getPartyRole`/`getAccount`; deny → 403 with no item data; spec scenarios pin both branches | Yes (design §6, ADR-0011) |
| T-4 | **PM reads an unassigned customer's FULL record via `resolveReferenceByExternalId`** | `resolveReferenceByExternalId` (Galaxy extension) | E | ~~Medium / Medium~~ → Low / Low | per-item `readPartyData` decision (`resource=PartyRecord`, `target_customer` = the item's customer external id) for User principals; M2M/admin pass through | **Yes — FIXED (3c65294).** Per-item gate + named-Client M2M permit; unassigned PM → 403 no item data. TM-PA-01 verified closed (§6). |
| T-5 | PM learns the name + existence of any reference via `resolvePartyContext` | `resolvePartyContext` (Galaxy extension) | E | ~~Low / Low-Medium~~ → Low / Low | resolved data is name + systemOfRecord + lastSyncedAt; **PM resolution query row-filtered to assigned customers** | **Yes — FIXED (3c65294).** Row-filter (ICA-09); out-of-scope → `unresolvable` `notFound`, indistinguishable from unknown. TM-PA-02 verified closed (§6). |
| T-6 | Unauthenticated read/write of the party simulator's data API (create/rename any demo record) | `galaxy-dev-party-simulator` data endpoints | E/T | Low / Low | demo infrastructure standing in for a vendor API; holds only seeded demo records; spec scopes admin protection to the control endpoints; live-swap governed by the registry's auth (D10) | Yes (accepted, §5) |
| T-7 | SSRF / misdirection via an outbound URL | sync pull + hub publish | S | Low / High | **no caller-supplied URL is ever fetched** — the only outbound calls are the fixed `PARTY_SYSTEM_BASE_URL` and the hub publish URL from stack config (D10); the integration-hub registry's SSRF guard governs once delivered | Yes (design D10/§10) |
| T-8 | M2M secret or token leaks via logs, outbox rows, responses or CFN state | `m2m.py`, outbox writes, provisioner | I/D | Low / High | secret only in Secrets Manager (provisioner writes straight there); `GetSecretValue` scoped to the secret path on all three functions; `assert_no_secrets` on every outbox envelope before the row is written; redaction filter masks secret-shaped values | Yes (design › Security/§10) |
| T-9 | Mass assignment via a command payload | `createPartyInteraction`, `triggerSyncRun`, simulator `PUT /config` | T | Low / Medium | the three TMF resources are **read-only** (list/get only — no create/patch/delete surface, D2); the extension commands and simulator config use closed Pydantic models / `additionalProperties: false`; unknown interaction type → 400 | Yes (design D2/§4/§8) |
| T-10 | DoS: flood of reads/commands, or a slow source-of-truth occupying the request path | HTTP API, sync path | D | Low / Low | default stage throttle; the on-demand refresh is bounded by the source client's read timeout (design §3); the scheduled sweep is background (no latency target) | Yes (design NFR/§3) |
| T-11 | Cross-principal idempotency replay (caller B replays caller A's key) | `IdempotencyGateway` (reused) | S/R | Low / Medium | principal-scoped effective keys (delivered; product-catalog TM-11 closure inherited); commands require `Idempotency-Key` (400 `MissingIdempotencyKey` otherwise); a failed command does not consume its key | Yes (delivered) |
| T-12 | **Async channel bypasses the per-operation Cedar gates** — a principal with `sqs:SendMessage` can trigger a sync (bypassing `triggerReferenceSync`) or record an interaction (bypassing `recordPartyInteraction`) because the consumer runs no Cedar step | SQS commands queue + consumer | E | Low / Medium | the queue is IAM-only and `SendMessage` is granted per-stack to trusted roles; the queue policy is the authorization boundary (product-ordering intake pattern) | Yes (accepted, §5) — grant implication now **documented** (design §5/§10, TM-PA-02 note) |
| T-13 | Prompt injection / agent tool overreach via the future MCP seam | Seam (no agents in this change) | S | N/A now | no agents/MCP tools in this change. Forward obligation: when the party/account agent (change 12) drives these APIs, resolved references, interaction content and sync-run records are **untrusted tool output**; agent writes traverse the same role-gated APIs, never direct table access | Yes (seam recorded; forward obligation) |
| T-14 | Role revocation / demotion not effective until token expiry | `cognito:groups` claim | E | Medium / Medium | bounded by the 60-min access-token lifetime (inherited platform posture) | Yes (inherited, recorded) |
| T-15 | Orphaned M2M client + secret after teardown | Cognito client, Secrets Manager | I | Low / Low | provisioner Delete is a no-op by design (ADR-0004); the teardown runbook removes client + secret explicitly (design › Migration Plan step 4) | Yes (recorded) |
| T-16 | Event payload carries party-role attributes to any hub-registered listener | outbox → hub boundary | I | Low / Low | only the two TMF632 party-role event types are published (spec requirement); payloads carry no secrets (`assert_no_secrets`); `subject` = party role id, `correlationid` = sync run's, **no `orderid`**; customer/account changes publish no event | Yes (design D4/§3, asyncapi) |
| T-17 | **Async replay not deduplicated** — the consumer env removed `IDEMPOTENCY_TABLE_NAME` while the async entries are specified idempotent | consumer Lambda env (design §9) | D | ~~Low / Medium~~ → Low / Low | the async entries share the idempotent handlers; the gateway table must be present on the queue path | **Yes — FIXED (3c65294).** `IDEMPOTENCY_TABLE_NAME` + the five idempotency verbs restored to the consumer (§9/§11); queue-path principal scoping documented (§5). TM-PA-03 verified closed (§6). |
| T-18 | Destructive simulator controls (reset/seed) misused | `POST /_sim/party/reset`, `/seed` | D | Low / Low | admin-only like every control route; reset is the designed behavior (delete-and-reseed); seed is get-or-create and cannot wipe operator config | Yes (design §8) |

## 4. Galaxy-specific checks

- **SSRF via registry URLs:** covered — and there is no registry URL surface in
  this change. The only outbound calls are the **fixed** `PARTY_SYSTEM_BASE_URL`
  (stack config, D10) and the hub publish URL; **no caller-supplied URL is ever
  fetched**, so there is no private/link-local/metadata range to block. When
  integration-hub delivers the system registry, its SSRF guard governs the
  source-of-truth endpoint (the sync routine's call site is the seam). Pass.
- **Callback spoofing:** N/A — the design states "no inbound callbacks (no
  callback authentication needed in this change)". The only inbound machine
  credential is the M2M token at the hub publish boundary, audience-pinned. Pass.
- **IDOR (a PM sees only assigned customers):** **now fully covered (TM-PA-01
  fixed).** The collection + direct-item reads (`listCustomer`/`getCustomer` et
  al.) are scoped via `readPartyData` (collection decision + PM row-filter;
  per-item decision for direct requests), keyed on the system-of-record
  `external_id` (ADR-0011), fail closed, deny → 403 with no item data.
  **`resolveReferenceByExternalId` now makes the same per-item `readPartyData`
  decision** (design §6, contract description + `403` response): it returns the
  full resource, so a User principal is scoped to assigned customers and an
  unassigned PM gets a 403 with **no item data**; admins pass via
  `adminFullAccess` and the product-ordering M2M client via the **named-Client**
  permit `name/partyResolveReferenceClient` (a `principal == Client::<id>` pin —
  **never a blanket `principal is Client` grant**; verified against the delivered
  `orderIntakeProductOrder` precedent, infra/lib/product-ordering-stack.ts:143-157,
  and the `adminFullAccess` `principal is User` requirement,
  infra/lib/identity-stack.ts:224-226). **`resolvePartyContext` row-filters a
  User principal's resolution query** to assigned customers (TM-PA-02), so a PM
  cannot learn cross-customer names/existence. Pass.
- **Prompt injection / agent tool overreach:** N/A — no agents or MCP tools in
  this change. Seam recorded (T-13): the contract is kept strictly
  TMF629/632/666/630-conformant (Galaxy extensions clearly marked) so it doubles
  as the future AgentCore Gateway tool schema; when the party/account agent
  lands, resolved references, interaction content and sync-run records are
  untrusted tool output, and its writes must traverse the same role-gated APIs.
- **Secrets in step results, logs or events:** no durable steps in this change.
  The M2M secret lives only in Secrets Manager, is read at run time, and is
  never written to an outbox row, a log or a response; `assert_no_secrets` runs
  on every outbox envelope before the row is written; the redaction filter masks
  secret-shaped values; sync-run records carry counts and reasons, never
  payloads. Pass.
- **Mass assignment in TMF PATCH:** closed by construction — the three TMF
  resources are **read-only** (list/get only; no create/patch/delete surface,
  D2), so there is no TMF PATCH to mass-assign. The extension commands
  (`createPartyInteraction`, `triggerSyncRun`) and the simulator `PUT /config`
  use closed Pydantic models / `additionalProperties: false`; an unknown
  interaction type or config field → 400. Pass.
- **DLQ replay safety (idempotency):** **now covered on both paths (TM-PA-03
  fixed).** The sync path uses the principal-scoped `Idempotency-Key` (delivered
  gateway; a failed command does not consume its key). The **consumer now
  retains `IDEMPOTENCY_TABLE_NAME` and the five idempotency verbs** (design §9
  env + IAM grants, §11 config), so the shared `IdempotencyGateway` dedupes on
  the queue path — a replayed/DLQ-redriven message can no longer duplicate a
  side effect. On the queue path there is no verified caller, so
  `resolve_principal` falls back to `"anonymous"`; queue-path records are scoped
  to the queue's single IAM trust domain and cross-sender collisions are bounded
  by the scoped `SendMessage` grants; sync-REST records are principal-scoped by
  the real caller, so a sync key and a queue key never collide. The DLQ itself
  (maxReceiveCount 5) is redriven by change-9 Studio. Pass.
- **Auth on every route (incl. publicly exposed simulators):** the party-account
  API is handler-side-auth required-by-default (delivered `tmf_handler`); the
  sync Lambda has no HTTP surface (scheduler-invoked, IAM-only); the party
  simulator's **control** API is handler-side JWT + admin role, while its
  **data** API is unauthenticated by design (D8, demo infrastructure — accepted,
  §5). Pass (with the recorded simulator exception).
- **Least-privilege IAM:** per-function grants (design §9): DSQL connect, VP
  `IsAuthorized` (policy-store ARN), `GetSecretValue` scoped to the
  party-account secret path, the five idempotency verbs on the shared table
  (**API and consumer** functions, TM-PA-03 fix), SQS consumer grants, scheduler
  invoke grant, hub-publish + simulator egress; no IAM users, no roles for team
  members, no VPC. `cdk-nag` clean is a build-stage verification item.

## 5. m-0308 review (the two flagged LLD decisions) — re-run disposition

**Item 1 — plain sync Lambda for the scheduled sweep (`sync_entry.handler`).**
Reviewed and **acceptable** (unchanged). It is a plain Lambda with no
`tmf_handler` and no HTTP surface, invoked only by the EventBridge Scheduler rule
(IAM-only), with no JWT/Cedar env (the sweep is not a user request). It pulls from
the fixed `PARTY_SYSTEM_BASE_URL` (no SSRF) and publishes via the M2M-bound hub
client. This is the delivered event-hub outbox-sweeper pattern; routing the sweep
through the HTTP router was correctly rejected (the router cannot parse a
scheduler event). No security concern.

**Item 2 — resolution / interaction-list / sync-run reads.** **Superseded by
m-0316.** The original m-0308 recorded the single-reference lookup
(`resolveReferenceByExternalId`) as authentication-only; TM-PA-01 (major) found
that is a PM-scoping IDOR on the FULL resource and contradicted design §6. The
technical-designer reconciled to the §6 per-item reading in 3c65294:
`resolveReferenceByExternalId` now makes the per-item `readPartyData` decision for
User principals (unassigned PM → 403, no item data), with admins via
`adminFullAccess` and the product-ordering M2M client via the named-Client permit
`name/partyResolveReferenceClient`. `resolvePartyContext` and the
interaction/sync-run reads remain authentication-only, but `resolvePartyContext`
now row-filters a User principal to assigned customers (TM-PA-02). The
interaction list and sync-run reads are accepted as operational records. **No
further action.**

## 6. Findings

### Verified fixed (commit 3c65294) — re-run evidence

| Id | Original severity | Verification (what was re-checked, and where) | Status |
|---|---|---|---|
| TM-PA-01 | **major** | (1) **Per-item gate:** design §6 (Cedar block + prose, ~line 1224) and §7 (line ~1299) now list `resolveReferenceByExternalId` among the operations making a **per-item `readPartyData` decision** (`resource="PartyRecord"`, `target_customer` = the item's customer external id); §1 operations table (line 764) corrected from "auth-only" to "`readPartyData` (per item) for User principals; named-Client M2M + admin pass". (2) **Unassigned PM → 403 no item data:** contract `resolveReferenceByExternalId` description (lines ~552-562) states it is **not** authentication-only and rejects an unassigned customer's reference with a TMF `403` carrying **no item data**; a `403` response was **added** to the operation (contract line ~602) referencing the shared `Forbidden` schema (lines 1368-1375: "no item data is returned", denial audited). (3) **Named-Client permit correct:** design §6 adds `name/partyResolveReferenceClient` as `permit(principal == Client::<product-ordering m2m client id>, action == readPartyData, resource)` — a **named-Client pin**, matching the delivered `orderIntakeProductOrder` precedent (infra/lib/product-ordering-stack.ts:143-157); §9 adds the 5th `CfnPolicy` and a `productOrderingM2mClientId` prop from ComponentIdentities. (4) **No blanket `principal is Client` grant:** the permit is `principal == Client::<id>`, not `principal is Client`; the HLD Security section (line 666) still states "never a blanket `Client` grant"; `adminFullAccess` requires `principal is User` (infra/lib/identity-stack.ts:224-226) so it does **not** cover M2M — the named permit is the explicit M2M grant. (5) **Traceability:** design §13 adds "PM `resolveReferenceByExternalId` for an unassigned customer → 403, no item data" (line ~1619) and a build-verification line "the product-ordering M2M client is allowed … any other Client principal is denied" (§6). | **VERIFIED FIXED** |
| TM-PA-02 | minor | (1) **Row-filter applied (option a):** design §4 (resolution handler, ~line 1068) adds `AND customer_external_id = ANY(<assigned>)` for a **User principal on the sync REST path** (the delivered ICA-09 pattern, assigned keys from `identity_customer_assignment`, ADR-0011); §6 (~line 1233) and §7 (~line 1302) restate it; contract `resolvePartyContext` description (lines ~641-655) states the row-filter and that an out-of-scope reference is `unresolvable` (`reason: notFound`), **indistinguishable from an unknown id** (no name/existence leak). (2) **Admins + async/M2M not row-filtered** (they see all) — recorded. (3) **T-12 grant implication documented:** design §5 (blockquote, ~line 1121) and §10 (~line 1481) now state a queue `SendMessage` grant implies the ability to `triggerSync` + `recordInteraction` on the async path, so those grants are scoped to roles that should hold them (never wildcarded). (4) **Traceability:** design §13 adds "PM resolves a reference of an unassigned customer → `unresolvable` `notFound`, no name/existence leak" (line ~1620). | **VERIFIED FIXED** |
| TM-PA-03 | minor | (1) **Gateway table restored:** design §9 consumer-function row (line ~1416) now **retains `IDEMPOTENCY_TABLE_NAME`** (env minus only the JWT/Cedar vars); §9 IAM grants (line ~1437) give the consumer **all five idempotency verbs** (`GetItem`/`PutItem`/`UpdateItem`/`ConditionCheckItem`/`DeleteItem`) on the shared table; §11 config table (line ~1520) updated to "API **and** consumer functions". (2) **Queue-path principal scoping documented:** design §5 (line ~1129) records that the queue path has no verified caller, so `resolve_principal` falls back to `"anonymous"`, records are scoped to the queue's IAM trust domain, cross-sender collisions are bounded by the scoped `SendMessage` grants, and a sync key and a queue key never collide. (3) **Async spec scenarios satisfiable:** the same `IdempotencyGateway`-wrapped handlers run on the queue path, so "Async recording shares the idempotent handler" / "Async resolution with the same key returns the original result" hold. (4) **Traceability:** design §13 adds "same `Idempotency-Key` submitted sync then via the queue → original result, one side effect" (line ~1621). | **VERIFIED FIXED** |

### New finding (this re-run)

| Id | Severity | Area | Owner | Detail and fix guidance |
|---|---|---|---|---|
| TM-PA-04 | **minor** | Stale HLD diagram vs the reconciled LLD/contract | technical-designer | The HLD **Flow 1 sequence diagram** (design.md ~lines 455-490, unchanged since the HLD commit 2b5bd67) still shows `FN->>VP: IsAuthorized resolvePartyContext (fail closed)` with a "Cedar denies → 403" branch, and its `SELECT party_role / party_account WHERE external_id = ANY(refs)` step has **no PM row-filter**. Both contradict the reconciled LLD (§4/§6/§7) and contract, which specify `resolvePartyContext` as **authentication-only + PM row-filter** (no Cedar decision on this operation). Impact is **documentation-only and fail-closed in direction**: implemented literally the diagram would call `IsAuthorized` for an action with no policy (deny-all → the feature breaks immediately, caught in tests) and would omit the row-filter; it cannot create an access-control hole because the authoritative LLD + contract are correct and §13 now pins the row-filter with an integration test. **Fix:** update the Flow 1 diagram to (a) drop the `IsAuthorized resolvePartyContext` / "Cedar denies" step (or relabel it as the JWT-auth + row-filter step) and (b) show the PM row-filter on the resolution `SELECT`. No design or contract change needed. |

### Accepted risks (recorded, no action)

- **Party simulator data endpoints are unauthenticated and mutable (D8).** Demo
  infrastructure standing in for a vendor source-of-truth API reachable over the
  public internet; it holds only seeded demo records (no real PII, no secrets).
  The spec explicitly scopes admin protection to the control endpoints
  (`/_sim/party/*`, handler-side JWT + admin role). When a live system is swapped
  in, the integration-hub registry's auth configuration governs (D10). The
  residual effect — an attacker mutating demo data that the sync then projects —
  is inherent to the "source of truth" model and bounded to demo scope.
  **Accepted.**
- **Async channel is IAM-only with no per-message authZ (§5).** The queue's
  `SendMessage` grants are the authorization boundary; messages carry no caller
  token and the consumer runs no JWT/Cedar step. This is the delivered
  product-ordering intake pattern. **Accepted**, with the (now documented) note
  that `SendMessage` implies `triggerSync` + `recordInteraction` capability and
  must be scoped accordingly (design §5/§10).
- **Simulator control API uses a handler-side admin gate, not Cedar.** Inherited
  CPQ-simulator D7 / TM-CPQ-04 precedent (no new role, no new Cedar policy);
  reads the verified `cognito:groups` claim and fails closed. **Accepted** as a
  recorded §8.6 deviation.
- **`listPartyInteraction` is authentication-only.** Interaction content is
  PII-adjacent, but the spec does not scope interactions (a Galaxy extension)
  and they are operational records; content is never logged in full. **Accepted**
  (noted for completeness).
- **Named-Client `readPartyData` permit covers all `readPartyData` resources**
  (collections + records), not only the single-reference lookup. This is the
  correct and only expressible shape: `resolveReferenceByExternalId` and
  `getCustomer`/`getPartyRole`/`getAccount` make the **same** per-item
  `readPartyData` decision, so Cedar cannot grant one without the other. The
  product-ordering M2M client is a trusted internal service whose async path
  already allowed unfiltered resolution, so this adds no new exposure and matches
  the `orderIntakeProductOrder` precedent. **Accepted** (observation, no action).
- **Token revocation / role-removal window ≤ 60 min** (inherited platform
  posture).
- **Orphaned M2M client + secret after teardown:** the teardown runbook removes
  them explicitly (design › Migration Plan step 4).

## 7. Verdict

**PASS.** Every mitigation AGENTS.md §8.6 requires is present and the three
prior findings are verified fixed in commit 3c65294:

- **TM-PA-01 (major) — verified fixed.** `resolveReferenceByExternalId` is
  per-item `readPartyData`-gated (not authentication-only); an unassigned PM gets
  a 403 with no item data; the product-ordering M2M client passes via a
  **named-Client** permit (`name/partyResolveReferenceClient`, a
  `principal == Client::<id>` pin) — **no blanket `principal is Client` grant**;
  admins pass via `adminFullAccess` (which requires `principal is User` and does
  not cover M2M). Design §1/§6/§7/§9/§10/§13 and the contract (description +
  added `403` response) are reconciled.
- **TM-PA-02 (minor) — verified fixed.** `resolvePartyContext` row-filters a User
  principal's resolution query to assigned customers (ICA-09); out-of-scope
  references are `unresolvable` `notFound`, indistinguishable from unknown, so no
  cross-customer name/existence leak; the `SendMessage`→command grant implication
  is documented (§5/§10).
- **TM-PA-03 (minor) — verified fixed.** The consumer retains
  `IDEMPOTENCY_TABLE_NAME` + the five idempotency verbs, so the shared
  `IdempotencyGateway` dedupes on the queue path; queue-path principal scoping is
  documented.

Authn is on every party-account route (T-1/T-2), the SSRF surface is
structurally absent (T-7), secrets are confined to Secrets Manager and never
recorded/logged/returned (T-8), the TMF resources are read-only so mass
assignment is closed by construction (T-9), idempotency is principal-scoped on
the sync path and gateway-backed on the queue path (T-11/T-17), and the
simulator's control API is admin-protected (T-6/T-18). One **new minor** finding
(TM-PA-04, stale HLD Flow 1 diagram) is recorded; it is documentation-only,
fail-closed in direction, and does not block. `npx openspec validate
add-party-account --strict` passes.

Build-stage verification items (for the code review): the per-item
`readPartyData` decision on `resolveReferenceByExternalId` (assigned PM allowed,
unassigned PM → 403 no item data, product-ordering M2M allowed, **any other
Client principal denied** — real-Cedar check per the m-0015 lesson); the
collection row-filter, per-item decision **and the `resolvePartyContext` PM
row-filter** against the deployed stack (design §13 lists them); async
idempotency on the queue path (TM-PA-03); `cdk-nag` clean on both new stacks;
`assert_no_secrets` on the outbox; and the determinism/idempotency tests per
design §13.
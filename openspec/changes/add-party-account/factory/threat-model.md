# Threat model: add-party-account

Mode: `threat-model` (post-LLD). Inputs: `proposal.md`, `design.md` (HLD D1–D12 +
LLD §1–§13), `specs/party-account/spec.md` (4 MODIFIED + 3 ADDED requirements,
23 scenarios), `specs/simulators/spec.md` (3 ADDED requirements, 11 scenarios),
`contracts/openapi/party-account.yaml` (13 operations, Redocly-clean),
`contracts/openapi/simulators/party.yaml` (data API + `/_sim/party/*` control),
`contracts/asyncapi/party-account.yaml` (two party-role event channels),
`docs/adr/0010` (read-only projection + pull sync), `docs/adr/0011` (PM scoping
keys on system-of-record external id), AGENTS.md §2/§7/§8.6 (binding).
Precedents: the archived add-cpq-simulator and add-product-ordering threat
models (inherited `galaxy_common.auth` / `tmf_handler` / `IdempotencyGateway` /
`policy.authorize` closures). Board: **m-0308** (technical-designer's LLD
decision record) flags two items for this reviewer — the plain sync Lambda for
the scheduled sweep (item 1) and the authentication-only
resolution/interaction/sync-run reads (item 2); both are answered below
(§5 m-0308 review, findings TM-PA-01/02/03).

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
| Idempotency records | Operational | shared `galaxy-idempotency` DynamoDB (Foundation) | principal-scoped keys via the delivered `IdempotencyGateway`. |

No durable executions in this change, so "secrets in step results" is N/A;
secrets in logs are covered by Powertools redaction + `assert_no_secrets`
(design › Security).

## 2. Trust boundaries and entry points

| Boundary / entry point | Exposure | Controls |
|---|---|---|
| Internet → `galaxy-dev-party-account` HTTP API (four base paths: TMF629/632/666 + `/galaxy/party-account/v1`) | Public | **Handler-side** Cognito JWT (RS256, cached JWKS, `token_use=access`, audience = PKCE web client + future consumer clients — delivered `tmf_handler`, required-by-default); missing/invalid → 401 TMF `Error`; no gateway authorizer (D1) so 401s keep the TMF body. |
| Caller → TMF collection + direct-item reads (`listCustomer`/`getCustomer`, `listPartyRole`/`getPartyRole`, `listAccount`/`getAccount`) | Public | `readPartyData` Cedar (fail closed): collection decision + PM row-filter, or per-item decision; deny → 403 with **no item data**; admin sees all. |
| Caller → Galaxy extensions `resolvePartyContext`, `resolveReferenceByExternalId`, `listPartyInteraction`, `listSyncRun`/`getSyncRun` | Public | **Authentication-only** (no Cedar decision) — the flagged surface; see TM-PA-01/02. |
| Caller → `createPartyInteraction` | Public | `recordPartyInteraction` Cedar (admin + order-operations); deny → 403 + audit. |
| Caller → `triggerSyncRun` | Public | `triggerReferenceSync` Cedar (admin only); deny → 403 + audit. |
| SQS `galaxy-dev-party-account-commands` (+ DLQ) → consumer Lambda | IAM-only channel | `SendMessage` granted per-stack to deploy/test roles today (product-ordering / order-operations backends when they land); messages carry **no caller token**, so the consumer runs **no JWT/Cedar step** — the queue policy is the authorization boundary (product-ordering intake pattern; flagged, §5). |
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
| T-4 | **PM reads an unassigned customer's FULL record via `resolveReferenceByExternalId`** — the single-reference lookup is authentication-only, so it bypasses the per-item scoping that `getCustomer` enforces on the same resource | `resolveReferenceByExternalId` (Galaxy extension) | E | Medium / Medium | per-item `readPartyData` decision (`resource=PartyRecord`, `target_customer` = the item's customer external id) for User principals; M2M/admin pass through | **No — contradiction + gap. Finding TM-PA-01 (major).** |
| T-5 | PM learns the name + existence of any reference via `resolvePartyContext` (batch resolution is authentication-only) | `resolvePartyContext` (Galaxy extension) | E | Low / Low-Medium | resolved data is name + systemOfRecord + lastSyncedAt (no characteristics); the caller already holds the external ids it submits | Partial — lower-risk sibling of T-4; finding TM-PA-02 (minor) |
| T-6 | Unauthenticated read/write of the party simulator's data API (create/rename any demo record) | `galaxy-dev-party-simulator` data endpoints | E/T | Low / Low | demo infrastructure standing in for a vendor API; holds only seeded demo records; spec scopes admin protection to the control endpoints; live-swap governed by the registry's auth (D10) | Yes (accepted, §5) |
| T-7 | SSRF / misdirection via an outbound URL | sync pull + hub publish | S | Low / High | **no caller-supplied URL is ever fetched** — the only outbound calls are the fixed `PARTY_SYSTEM_BASE_URL` and the hub publish URL from stack config (D10); the integration-hub registry's SSRF guard governs once delivered | Yes (design D10/§10) |
| T-8 | M2M secret or token leaks via logs, outbox rows, responses or CFN state | `m2m.py`, outbox writes, provisioner | I/D | Low / High | secret only in Secrets Manager (provisioner writes straight there); `GetSecretValue` scoped to the secret path on all three functions; `assert_no_secrets` on every outbox envelope before the row is written; redaction filter masks secret-shaped values | Yes (design › Security/§10) |
| T-9 | Mass assignment via a command payload | `createPartyInteraction`, `triggerSyncRun`, simulator `PUT /config` | T | Low / Medium | the three TMF resources are **read-only** (list/get only — no create/patch/delete surface, D2); the extension commands and simulator config use closed Pydantic models / `additionalProperties: false`; unknown interaction type → 400 | Yes (design D2/§4/§8) |
| T-10 | DoS: flood of reads/commands, or a slow source-of-truth occupying the request path | HTTP API, sync path | D | Low / Low | default stage throttle; the on-demand refresh is bounded by the source client's read timeout (design §3); the scheduled sweep is background (no latency target) | Yes (design NFR/§3) |
| T-11 | Cross-principal idempotency replay (caller B replays caller A's key) | `IdempotencyGateway` (reused) | S/R | Low / Medium | principal-scoped effective keys (delivered; product-catalog TM-11 closure inherited); commands require `Idempotency-Key` (400 `MissingIdempotencyKey` otherwise); a failed command does not consume its key | Yes (delivered) |
| T-12 | **Async channel bypasses the per-operation Cedar gates** — a principal with `sqs:SendMessage` can trigger a sync (bypassing `triggerReferenceSync`) or record an interaction (bypassing `recordPartyInteraction`) because the consumer runs no Cedar step | SQS commands queue + consumer | E | Low / Medium | the queue is IAM-only and `SendMessage` is granted per-stack to trusted roles; the queue policy is the authorization boundary (product-ordering intake pattern) | Yes (accepted, §5) — but the grant implication must be documented (TM-PA-02 note) |
| T-13 | Prompt injection / agent tool overreach via the future MCP seam | Seam (no agents in this change) | S | N/A now | no agents/MCP tools in this change. Forward obligation: when the party/account agent (change 12) drives these APIs, resolved references, interaction content and sync-run records are **untrusted tool output**; agent writes traverse the same role-gated APIs, never direct table access | Yes (seam recorded; forward obligation) |
| T-14 | Role revocation / demotion not effective until token expiry | `cognito:groups` claim | E | Medium / Medium | bounded by the 60-min access-token lifetime (inherited platform posture) | Yes (inherited, recorded) |
| T-15 | Orphaned M2M client + secret after teardown | Cognito client, Secrets Manager | I | Low / Low | provisioner Delete is a no-op by design (ADR-0004); the teardown runbook removes client + secret explicitly (design › Migration Plan step 4) | Yes (recorded) |
| T-16 | Event payload carries party-role attributes to any hub-registered listener | outbox → hub boundary | I | Low / Low | only the two TMF632 party-role event types are published (spec requirement); payloads carry no secrets (`assert_no_secrets`); `subject` = party role id, `correlationid` = sync run's, **no `orderid`**; customer/account changes publish no event | Yes (design D4/§3, asyncapi) |
| T-17 | **Async replay not deduplicated** — the consumer env removes `IDEMPOTENCY_TABLE_NAME` while the async entries are specified as idempotent | consumer Lambda env (design §9) | D | Low / Medium | the async entries share the idempotent handlers; clarify how idempotency is enforced without the gateway table, or restore the env var | **Partial — verification item. Finding TM-PA-03 (minor).** |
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
- **IDOR (a PM sees only assigned customers):** **partially covered — see
  TM-PA-01.** The collection + direct-item reads (`listCustomer`/`getCustomer`
  et al.) are correctly scoped via `readPartyData` (collection decision + PM
  row-filter; per-item decision for direct requests), keyed on the
  system-of-record `external_id` (ADR-0011), fail closed, deny → 403 with no
  item data. **But `resolveReferenceByExternalId` is authentication-only in
  §1/§10/the contract/m-0308 while §6 (line 1180) gives it a per-item
  `readPartyData` decision — a direct contradiction — and it returns the FULL
  resource (incl. `characteristic[]`).** As specified (auth-only), a PM can read
  any customer/partyRole/account's full record by external id, bypassing the
  scoping `getCustomer` enforces on the same resource. This must be reconciled
  to the §6 (per-item) reading before build.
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
- **DLQ replay safety (idempotency):** covered on the sync path (principal-scoped
  `Idempotency-Key`, delivered gateway; a failed command does not consume its
  key). **One verification item (TM-PA-03):** design §9 removes
  `IDEMPOTENCY_TABLE_NAME` from the consumer function env while the async
  entries are specified as idempotent and share the gateway-based handlers —
  clarify how async idempotency is enforced without the table, or restore the
  env var. The DLQ itself (maxReceiveCount 5) is redriven by change-9 Studio.
- **Auth on every route (incl. publicly exposed simulators):** the party-account
  API is handler-side-auth required-by-default (delivered `tmf_handler`); the
  sync Lambda has no HTTP surface (scheduler-invoked, IAM-only); the party
  simulator's **control** API is handler-side JWT + admin role, while its
  **data** API is unauthenticated by design (D8, demo infrastructure — accepted,
  §5). Pass (with the recorded simulator exception).
- **Least-privilege IAM:** per-function grants (design §9): DSQL connect, VP
  `IsAuthorized` (policy-store ARN), `GetSecretValue` scoped to the
  party-account secret path, the five idempotency verbs on the shared table,
  SQS consumer grants, scheduler invoke grant, hub-publish + simulator egress;
  no IAM users, no roles for team members, no VPC. `cdk-nag` clean is a
  build-stage verification item.

## 5. m-0308 review (the two flagged LLD decisions)

**Item 1 — plain sync Lambda for the scheduled sweep (`sync_entry.handler`).**
Reviewed and **acceptable**. It is a plain Lambda with no `tmf_handler` and no
HTTP surface, invoked only by the EventBridge Scheduler rule (IAM-only), with no
JWT/Cedar env (the sweep is not a user request). It pulls from the fixed
`PARTY_SYSTEM_BASE_URL` (no SSRF) and publishes via the M2M-bound hub client.
This is the delivered event-hub outbox-sweeper pattern; routing the sweep
through the HTTP router was correctly rejected (the router cannot parse a
scheduler event). No security concern.

**Item 2 — authentication-only resolution / interaction-list / sync-run reads.**
Reviewed; **the single-reference lookup must be tightened (TM-PA-01).** The
batch `resolvePartyContext` and the interaction/sync-run reads returning
name + systemOfRecord (and operational records) is a defensible auth-only
posture (T-5, lower risk). But `resolveReferenceByExternalId` returns the
**full resource** (Customer/PartyRole/Account, incl. `characteristic[]`), which
exceeds the "name + system of record" justification m-0308 gives, and §6
(line 1180) already assigns it a per-item `readPartyData` decision. Left
auth-only, it is an IDOR that bypasses the PM scoping `getCustomer` enforces on
the same resource and contradicts the spec's "a direct request for an item of an
unassigned customer MUST be rejected with a 403 carrying no item data."
Reconcile to the §6 (per-item) reading.

## 6. Findings

One **major** and two **minor**; the major blocks the design (CHANGES_REQUESTED).
All three are owned by `technical-designer` (design/contract reconciliation).
Board: one message per finding, addressed to the owner.

| Id | Severity | Area | Owner | Detail and fix guidance |
|---|---|---|---|---|
| TM-PA-01 | **major** | IDOR / PM-scoping bypass + internal contradiction on `resolveReferenceByExternalId` | technical-designer | The design contradicts itself: §6 (design.md ~line 1180) lists `resolveReferenceByExternalId` among the operations making a **per-item `readPartyData` decision**, but the §1 operations table (line 764), §10, `contracts/openapi/party-account.yaml` (lines 91 and 548: "authentication-only (no customer-scoping decision)") and board decision m-0308 all say it is **authentication-only**. The operation returns the **full resource** (`oneOf: Customer/PartyRole/Account`, incl. partyRole `characteristic[]`), more than m-0308's "name + system of record" justification. As specified (auth-only), any authenticated caller — including a PM — can resolve any customer/partyRole/account by external id and read its full record, bypassing the per-item scoping `getCustomer` enforces on the same resource and violating the spec requirement "a direct request for an item of an unassigned customer MUST be rejected with a TMF-shaped 403 carrying no item data." Demo external ids (`customer-a`, `customer-b`, `ba-77`) are enumerable, so this is trivially exploitable in the showcase. **Fix:** reconcile to the §6 reading — `resolveReferenceByExternalId` makes the per-item `readPartyData` decision (`resource="PartyRecord"`, `resource_id=<id>`, `target_customer` = the item's customer external id) for User principals; admins and M2M clients pass through (confirm the delivered Client-principal/adminFullAccess grant covers M2M, since the §6 PM permits require `principal is User`). Correct the §1 operations table, §10, the contract's `resolveReferenceByExternalId` description, and m-0308. Add an integration test: a PM calling `resolveReferenceByExternalId` for an unassigned customer → 403 with no item data. |
| TM-PA-02 | minor | `resolvePartyContext` auth-only exposes name + existence cross-customer | technical-designer | The batch resolution is authentication-only, so any authenticated caller (incl. a PM) can submit arbitrary `relatedParty`/`billingAccount` external ids and learn each reference's name, platform id and existence (no characteristics). Lower risk than TM-PA-01, but still a cross-customer information leak against the spec's "MUST receive only items belonging to assigned customers." **Fix:** either apply the same per-item scoping to resolved references for User principals, or explicitly record the accepted risk in the design + spec (resolution is the M2M order-intake surface; the caller already holds the external ids it submits). Also document (in §5/§10) that a queue `SendMessage` grant implies the ability to `triggerSync` and `recordInteraction` on the async path (T-12), so those grants are scoped to roles that should hold them. |
| TM-PA-03 | minor | Async idempotency vs the consumer env | technical-designer | Design §9 removes `IDEMPOTENCY_TABLE_NAME` from the `PartyAccountConsumerFunction` env, but the async entries (resolution, interaction recording, refresh trigger) are specified as idempotent and "run the same idempotent handlers" that use the delivered `IdempotencyGateway` (DynamoDB). Without the table the gateway cannot dedupe, so a replayed/DLQ-redriven message could duplicate a side effect. **Fix:** clarify how async idempotency is enforced without the gateway table (e.g. a DSQL unique constraint on the natural key), or restore `IDEMPOTENCY_TABLE_NAME` (and the DynamoDB grants) to the consumer env. Confirm the async spec scenarios ("Async recording shares the idempotent handler", "Async resolution with the same key returns the original result") are actually satisfiable on the queue path. |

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
  product-ordering intake pattern. **Accepted**, with the TM-PA-02 note that
  `SendMessage` implies `triggerSync` + `recordInteraction` capability and must
  be scoped accordingly.
- **Simulator control API uses a handler-side admin gate, not Cedar.** Inherited
  CPQ-simulator D7 / TM-CPQ-04 precedent (no new role, no new Cedar policy);
  reads the verified `cognito:groups` claim and fails closed. **Accepted** as a
  recorded §8.6 deviation.
- **`listPartyInteraction` is authentication-only.** Interaction content is
  PII-adjacent, but the spec does not scope interactions (a Galaxy extension)
  and they are operational records; content is never logged in full. **Accepted**
  (noted for completeness).
- **Token revocation / role-removal window ≤ 60 min** (inherited platform
  posture).
- **Orphaned M2M client + secret after teardown:** the teardown runbook removes
  them explicitly (design › Migration Plan step 4).

## 7. Verdict

**CHANGES_REQUESTED.** Every mitigation AGENTS.md §8.6 requires is present
**except** PM scoping on the single-reference lookup: authn is on every
party-account route (T-1/T-2), the SSRF surface is structurally absent (T-7),
secrets are confined to Secrets Manager and never recorded/logged/returned
(T-8), the TMF resources are read-only so mass assignment is closed by
construction (T-9), idempotency is principal-scoped on the sync path (T-11), and
the simulator's control API is admin-protected (T-6/T-18). **TM-PA-01 (major)**
is a PM-scoping bypass / IDOR on `resolveReferenceByExternalId` compounded by an
internal design contradiction (§6 per-item vs §1/§10/contract/m-0308 auth-only)
on an operation that returns the full resource; it must be reconciled to the §6
per-item reading before the plan/build stages. TM-PA-02 and TM-PA-03 are minor.
`npx openspec validate add-party-account --strict` passes.

Build-stage verification items (for the code review): the per-item
`readPartyData` decision on `resolveReferenceByExternalId` (assigned PM allowed,
unassigned PM → 403 no item data, M2M/admin pass); the collection row-filter and
per-item decision against the deployed stack (design §13 already lists them);
async idempotency on the queue path (TM-PA-03); `cdk-nag` clean on both new
stacks; `assert_no_secrets` on the outbox; and the determinism/idempotency tests
per design §13.

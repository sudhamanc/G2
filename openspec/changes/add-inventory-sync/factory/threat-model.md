# Threat model: add-inventory-sync

Mode: `threat-model` (post-LLD). Inputs: `proposal.md`, `design.md` (HLD D1–D12 +
LLD §1–§16), `specs/inventory-sync/spec.md` (34 scenarios),
`specs/simulators/spec.md` (18 scenarios),
`contracts/openapi/inventory-sync.yaml` (Redocly-clean, 13 operations incl. the
internal signed callback receiver), `contracts/openapi/simulators/inventory.yaml`
(Redocly-clean: TMF637/638/639 target endpoints + `/_sim/inventory` control API),
`contracts/asyncapi/inventory-sync.yaml` (AsyncAPI-clean, 4 event types),
`docs/adr/0010-inventory-update-lifecycle-plain-lambda-reconciliation-sweeper.md`,
AGENTS.md §7/§8.6 (binding). Precedents: the product-ordering threat model
(TM-PO-01/02 closures, AR-1…AR-7), the CPQ-simulator threat model (TM-CPQ-01/02,
the `url_guard` pattern) and the archived component threat models (inherited
`galaxy_common` closures). The component reuses `galaxy_common.auth` /
`tmf_handler` / `policy.authorize` / `IdempotencyGateway` / `OutboxWriter` /
`HubPublisher` as-is, so those closures are inherited; this model verifies the
inheritance and models what is new: the instruction lifecycle (plain Lambdas +
reconciliation sweeper, ADR-0010 — **no durable executions**), the dual
sync+async entry with the global `UNIQUE(idempotency_key)` cross-entry guard,
the integration-hub seam (invoke / signed callback / status poll) and its
test-scoped stub, the HMAC callback receiver, the per-type source-of-truth
assignment, the projection confirmation transaction, cancellation vs
termination, the four events, and the inventory simulator (TMF-shaped target +
admin control API).

Foundation claims verified for this model (inherited closures, re-verified in
code during the product-ordering threat model): `galaxy_common.policy`
(fail-closed `authorize`: deny → 403 + audit, VP error → 503 + audit, no
retry), `galaxy_common.idempotency` (effective key
`{handler}#{principal}#{hash(resolved_key)}`, principal from the **verified**
caller contextvar), `galaxy_common.observability` (`resolve_correlation_id`:
≤ 64 chars, `[A-Za-z0-9._-]` only, mismatch discarded + fresh id generated,
never echoed), `galaxy_common.events` (`assert_no_secrets` before every outbox
row, fail-closed; re-checked at the hub boundary).

**§3.5 interpretation point (reviewed — sound, recorded as a decision):**
the LLD classifies hub `ConnectorResult` failures as **retryable** (connection
errors, read timeouts, HTTP 429, 5xx, hub-unavailable → bounded re-dispatch with
the same idempotency key) vs **permanent/non-retryable** (HTTP 4xx, incl. the
simulator's `reject`-scenario TMF 409 → immediate `failed` + fallout, policy
exhausted at attempt 1). The spec's "rejects **or** times out … SHALL retry
within the configured policy" is satisfied: the *configured policy* classifies
rejections as permanent, so "retry within policy" for a rejection is zero
retries, and the spec scenario "Rejected update creates a fallout item … WHEN
… the retry policy is exhausted" holds trivially. This matches the HLD's Flow 3A
(reject = non-retryable) and the integration-hub skill's classification, and it
avoids pointlessly retrying deterministic validation rejections (which would
delay fallout by the backoff window). The interpretation is recorded in the
design (§3.5) and both branches are pinned by the §14 traceability plan.
**Reviewer verdict: accepted, no spec change needed.** One note for the record:
the predicate is fixed in code (4xx = permanent, 429 carved out as retryable);
if a future live SoT returns a retryable 4xx (some systems use 409 for
"try again later"), the classification must be revisited — recorded, not a
finding.

Board: findings TM-IS-01 (major) and TM-IS-02…05 (minor) posted as challenges
addressed to `technical-designer` (TM-IS-05 addressed to `backend-developer`,
build-stage); the §3.5 interpretation review is recorded as a decision. The
design's flagged async trust note (§11) is answered here (accepted risk AR-1
with a forward obligation).

## 1. Assets and data classification

| Asset | Classification | Where it lives | Notes |
|---|---|---|---|
| Inventory-update instructions (`inventory_update`) | Business-confidential (order refs, order-item refs, site refs, inventory references; **no PII, no natural-person data in the walking skeleton**) | DSQL (shared cluster); full create body as opaque `payload` jsonb (never filtered on); **no TTL — audit-relevant** | Integrity-critical: the lifecycle state machine is the invariant; the row is the OCC hot spot (confirmation vs retry vs cancel vs operator retry) |
| Local projection (`inventory_projection`) | Business-confidential (confirmed inventory state per order item × type × site) | DSQL; unique grain with the `''` site sentinel | The read model other components consume (AGENTS.md §2.2 rule 7); written **only** inside the confirmation transaction (D7) |
| Source-of-truth assignments (`inventory_assignment`) | Integrity-critical access-control data (which registered system is the SoT per type) | DSQL; one row per type; `updated_by` audit column | Tampering = updates redirected to an attacker-chosen registered system; writes gated by `manageInventoryAssignment` (admin/order-operations only, **system clients excluded**) |
| Fallout items (`inventory_fallout`) | Business-confidential (failure reasons, order-item refs) | DSQL; resolved-not-deleted | The ops queue; retrievable as a collection |
| Outbox rows (`inventory_sync_outbox`) | Publisher-owned operational data | DSQL; py-common `OUTBOX_DDL` shape renamed per m-0027 | Hub sweeper reads via the `GALAXY_OUTBOX_TABLES` registry (regex-validated, delivered); `assert_no_secrets` before every row |
| M2M client secret (`galaxy/dev/inventory-sync/m2m-client-secret`) | Secret | **Secrets Manager only** (ComponentIdentities provisioner, ADR-0003/0004; never CFN state/outputs/logs) | Read at run time by `m2m.py` (API + consumer functions); IAM `GetSecretValue` scoped to the secret path; token cached 55 min, never the secret |
| Callback HMAC secret (`galaxy/dev/inventory-sync/callback-hmac`) | Secret — **integrity-critical** (authenticates confirmations that flip the projection) | Secrets Manager | Holders per the design: hub/stub (signs), inventory-sync API function (verifies), **and the simulator's role (§9 — see TM-IS-01)** |
| Simulator API key (`galaxy/dev/inventory-simulator/api-key`) | Secret | Secrets Manager; simulator role + hub/stub read (scoped) | Authenticates hub→simulator data-endpoint calls (`X-Api-Key`); never returned by `GET /_sim/inventory/config` (only `apiKeyConfigured: true`) |
| M2M access tokens (hub publish, hub invoke) | Bearer credentials | In-memory per warm environment, 55-min cache | Never stored, never logged, never returned |
| `submitInventoryUpdate` / `manageInventoryAssignment` Cedar actions + policies (`name/inventorySubmitUpdate`, `name/inventoryManageAssignment`, `name/inventorySyncPublishBinding`) | Security configuration | Existing `GalaxyIdentity` policy store; additive `CfnPolicy` ×3 with deploy-time client-id tokens interpolated by CDK | Default-deny store; cross-kind confusion default-denied; publish binding pins the publisher client to `sourceComponent == "inventory-sync"` |
| Simulator run state (`inventory-simulator-state`) | Ephemeral operational data (seeded items, update records, config) | DynamoDB on-demand + TTL (7 days on update records); simulator-owned, nobody else reads it | Reset = delete-and-reseed; contains order-item references (business-confidential, ephemeral) |
| Platform idempotency records | Operational | DynamoDB `galaxy-idempotency` (shared) | Principal-scoped effective keys (ICA TM-01 binding inherited) |
| Lifecycle events (4 types) | Business-confidential | Envelope → hub boundary → bus → listener queues | `assert_no_secrets` publisher-side + hub-boundary re-check (delivered); payload = TMF resource shape + refs/timestamps only; `lastError` carries the SoT's rejection reason (business text, redaction-filtered in logs) |
| SQS intake queue + DLQ | Operational; **IAM-only channel** (no caller token on messages) | `galaxy-dev-inventory-sync-intake` + DLQ, `maxReceiveCount` 5 | The queue policy (`SendMessage` from the submitter's execution role only) is the async entry's authorization boundary — see AR-1 |

No durable executions in this change (ADR-0010), so "secrets in step results"
is N/A; secrets in logs are covered by Powertools redaction +
`assert_no_secrets` (outbox path, re-checked at the hub boundary) + the
provisioner's delivered `secrets_guard`.

## 2. Trust boundaries and entry points

| Boundary / entry point | Exposure | Controls |
|---|---|---|
| Internet → `galaxy-dev-inventory-sync` HTTP API (`/tmf-api/inventorySyncManagement/v5`) | Public | **Handler-side** JWT auth (`tmf_handler(auth=AuthConfig(...))`, required-by-default — ICA TM-02 closure inherited); audience = PKCE web client + the submitter system client id; stage throttle; TMF-shaped 401/403/503 |
| Caller → command routes (create, cancel, retry) | Public | Fail-closed Cedar `submitInventoryUpdate` per command (order-operations role + pinned system clients; admin via the delivered blanket permit); deny → 403 + audit; VP unavailable → 503 + audit |
| Caller → assignment replace (`PUT /inventoryAssignment/{type}`) | Public | Fail-closed Cedar `manageInventoryAssignment` — **admin + order-operations only; system clients deliberately excluded** (a machine never repoints a source of truth) |
| Caller → read routes (instruction/projection/assignment/fallout list+get) | Public | Auth-only by design (D10 — no scoping dimension exists yet; customer scoping arrives with changes 19–23) — see AR-2 |
| Hub/stub → `POST /callbacks/inventory-sync` (under the same base path) | Public (internal receiver) | HMAC-SHA256 over `"<timestamp>.<raw body>"`, 5-minute replay window, constant-time comparison, unknown `externalRef` → 404, redelivery → no-op 200; **no JWT** — see TM-IS-01 (shared-secret gap) |
| Submitter role → SQS intake queue (`SendMessage`) | AWS-internal, **IAM-only** | Scoped cross-stack grant: `sqs:SendMessage` on the intake queue **only**, never a wildcard; messages carry no caller token → the queue policy is the async entry's authorization boundary (AR-1) |
| Consumer Lambda → DSQL / hub seam / hub publish boundary / Secrets Manager | AWS-internal | Same accept module as sync (inline dispatch + post-commit publish); least-privilege IAM per function (design §10 — see TM-IS-04 on the callback-secret grant) |
| Sweeper Lambda → DSQL / hub seam | AWS-internal (scheduled, ~1/min) | No VP, no SQS, no DynamoDB; acts on committed state via guarded transitions only |
| Lambda → DSQL / Cognito JWKS / Verified Permissions / Secrets Manager / DynamoDB | AWS-internal | Least-privilege IAM per function (design §10: DSQL connect, `IsAuthorized` on the policy-store ARN, `GetSecretValue` scoped to secret paths, five idempotency verbs on the API function — m-0015 lesson); `cdk-nag` clean |
| Hub sweeper → `inventory_sync_outbox` | AWS-internal (scheduled) | Delivered sweeper; table name regex-validated before interpolation; registry entry added additively |
| Migration custom resource | CFN-invoked | Idempotent via the `schema_migrations` ledger; IAM: DSQL connect only; seeds the three assignments |
| Hub/stub → simulator data endpoints (`X-Api-Key`) | Public (simulator API) | API key from Secrets Manager; wrong/missing key → TMF 401; control API separately admin-JWT |
| Admin → simulator control API (`/_sim/inventory/*`) | Public (simulator API) | Handler-side Cognito JWT + the delivered `admin` role (no new Cedar policy); 401/403; `callbackUrl` is admin-writable — see TM-IS-03 |
| Simulator → hub callback receiver (signed) | Public (hub boundary) | HMAC with the registry entry's callback secret (platform convention); the hub's boundary, not this change's — except that the design has the simulator reading inventory-sync's receiver secret (TM-IS-01) |
| Future: inventory agent / MCP tools via AgentCore Gateway | — (seam only) | The OpenAPI contract doubles as the tool surface; agent writes must go through the same Cedar-gated API, never direct DB access (AGENTS.md §2.5) — forward obligation recorded (T-24) |

Not applicable to this change: agents/MCP tools and prompt injection (none —
seam noted); UIs and `localStorage` (no frontend); durable executions (none —
ADR-0010); outbound calls to caller-supplied URLs from inventory-sync (**no
SSRF surface there** — the only outbound calls are the fixed hub and hub-publish
URLs from stack config; the assignment names a registry entry **id**, never a
URL).

## 3. STRIDE table

| # | Threat | Element | S/T/R/I/D/E | Likelihood / Impact | Required mitigation | Design covers? |
|---|---|---|---|---|---|---|
| T-1 | Forged/tampered token accepted on the HTTP API | `galaxy_common.auth` (reused) | S | Low / High | RS256 pinning, `iss`, `exp`/`nbf`/`iat`, `token_use=access`, audience via `aud`-or-`client_id`, deterministic principal-kind rule — closed in ICA TM-01, inherited as-is (verified in code during product-ordering) | Yes (delivered helper) |
| T-2 | Wrong principal kind on a command route (user token as Client, or M2M token as User) | Cedar policies + `galaxy_common.auth` | E | Low / Medium | `name/inventorySubmitUpdate` names the order-operations role + pinned system clients; `name/inventoryManageAssignment` names **only** admin/order-operations (system clients excluded); the delivered `adminFullAccess` requires `principal is User`; cross-kind confusion default-denied | Yes (D10/§5) — build-verify with real Cedar |
| T-3 | M2M client publishes events impersonating another component (`source: urn:galaxy:<other>`) | Hub boundary + Cedar | S | Low / High | ADR-0003/0004 dedicated client pinned by `name/inventorySyncPublishBinding` to `sourceComponent == "inventory-sync"`; the hub boundary validates the binding (delivered); client id joins the hub audience automatically via ComponentIdentities | Yes (D9/ADR-0004) — build-verify with real Cedar (m-0015 lesson) |
| T-4 | Anonymous endpoint via forgotten auth wiring | `tmf_handler` wiring | E | Low / High | Auth required-by-default at handler construction (ICA TM-02 closure, delivered); all 12 JWT routes use `auth=AuthConfig(...)`; the callback route is explicitly HMAC-authenticated (not JWT, not open); the router answers unknown routes with TMF 404 | Yes (inherited; design §5 route table) |
| T-5 | Mass assignment via create payload (`state`, `id`, `href`, `attempts` injected at acceptance) | Create handler + contract | T | Low / Medium | Closed `InventoryUpdateCreate` (`additionalProperties: false`) against the explicit field list + optional `@type`; server-managed keys → 400 naming the key; instructions always start `accepted` by construction; `inventory`/`inventoryType` mismatch → 400 | Yes (§1/§3.2; contract closed) |
| T-6 | Mass assignment via assignment replace | `PUT /inventoryAssignment/{type}` + contract | T | Low / Medium | Closed body `{systemId}` only (`additionalProperties: false`); the body names a registry entry **id**, never a URL/credential; registration validity enforced at dispatch by the hub's registry lookup + SSRF guard (unknown id → instruction fails into fallout, not the PUT); Cedar-gated (admin/order-operations only) | Yes (§1/§5; contract closed) |
| T-7 | SQL injection via `state`/`orderId`/`orderItemId`/`inventoryType` filters, `fields=`, paging params, or `{id}` path | `repository.py` | T | Low / High | Parameterized SQL only (AGENTS.md §8.4); `fields=` is an allow-list applied as a post-query projection (unknown attribute → 400), never interpolated into SQL text; `{id}` is a UUID path param; filters are typed columns with parameterized `IN`/`=`; `jsonb` payload never filtered on | Yes (design › Security; §2) — build-verify that `fields=` never reaches SQL text |
| T-8 | SSRF via any caller-supplied URL (inventory-sync side) | Outbound path | S | Low / High | **No caller-supplied URL is ever fetched**: the assignment names a registry entry id; the only outbound calls are the fixed hub (`GALAXY_HUB_URL`) and hub-publish (`GALAXY_HUB_PUBLISH_URL`) URLs from stack config; JWKS/VP/Secrets/token endpoints are fixed config; the hub's SSRF guard (change 7) covers the simulator/live target | Yes (HLD Security; §5/§11) |
| T-9 | Callback spoofing / replay (unsigned or forged confirmation flips the projection) | `POST /callbacks/inventory-sync` | S/T | Low / **High** | HMAC-SHA256 over `"<timestamp>.<raw body>"` (raw body, not re-serialized), 5-minute replay window, `hmac.compare_digest`, unknown `externalRef` → 404 logged, redelivery → no-op 200 (state guard); missing/malformed/mismatched → 401 + correlation-id log | **Partially** — the mechanism is covered (§4.2), but the secret is shared with the simulator (TM-IS-01, major) |
| T-10 | Secrets riding an event or an outbox row | `OutboxWriter`, `HubPublisher`, hub boundary | I | Low / High | `assert_no_secrets` runs before every outbox row is written (py-common, fail-closed — verified) **and is re-run at the hub boundary** (delivered rule 6); rejection never echoes the value; Powertools redaction on logs; `ConnectorResult.data` never logged in full | Yes (design › Security; delivered) |
| T-11 | Policy-service outage converts to allow | `galaxy_common.policy` (reused) | R | Low / High | Fail closed: one VP call, no retry; timeout/error → 503 `PolicyServiceUnavailable` + `failed` audit; deny → 403 + `denied` audit; audit-write failure propagates as a contained 500 — the request stays denied (ICA TM-05 closure; verified in code) | Yes (verified in code) |
| T-12 | Cross-principal idempotency replay (caller B replays caller A's key) | `IdempotencyGateway` + `UNIQUE(idempotency_key)` | S/R | Low / Medium | Sync path: effective key `{handler}#{principal}#{hash(resolved_key)}` with the principal from **verified** claims (verified in code). Cross-entry path: the global `UNIQUE(idempotency_key)` guard is **deliberately cross-principal** (D3) — a collision returns the original result by definition; the submitter family is one component (fulfillment step / order operations). Accepted residual: two genuinely different updates under the same key string by different submitters collide (design Risks; AR-4) | Yes (D3; accepted residual recorded) |
| T-13 | Duplicate instruction creation (sync retry, async redelivery, concurrent both entries) | Accept handler + DSQL | D/T | Medium / Medium | Two-layer guard (D3): principal-scoped `Idempotency-Key` gateway (sync) + `UNIQUE(idempotency_key)` (cross-entry, cross-principal); unique violation → load and return the original instruction (201-shaped, no second instruction); failed commands do not consume their key; the async entry **requires** the `Idempotency-Key` message attribute (absent → permanent 400-class rejection, logged + acked), so every accepted async instruction carries the key and redelivery always resolves to the original | Yes (D3/§6) |
| T-14 | Confirmation double-apply / double event (callback + poll + sync response racing) | Guarded transition + OCC | T/D | Low / Medium | Only `sent → confirmed` is allowed; the confirmation is idempotent on the confirmation identifier by construction (redelivered confirmation finds the instruction already `confirmed` → no-op 200, no second projection change, no second event); the projection updates in the **same transaction** as the confirmation; whole-transaction bounded jittered OCC retry re-validates against the fresh state — a lost race becomes a clean no-op or 409 | Yes (D7/§3.6/§2) |
| T-15 | **Forged confirmation by a secret holder outside the hub** — the simulator (external, swappable for a live SoT) holds the receiver's HMAC secret and can forge `confirmed` callbacks directly to the public endpoint | Callback secret topology | S/T | Low / **High** | The projection invariant "updated only after the source of truth confirms" must hold against any principal that can sign. Per the platform convention (integration-hub skill), an external system signs **its** callback with the registry entry's callback secret (hub-managed); the delivery leg to a Galaxy component must use a secret held only by the hub/stub and the receiver. The design uses one secret (`galaxy/dev/inventory-sync/callback-hmac`) for both legs and grants the simulator's role a scoped read of it | **No — TM-IS-01 (major)** |
| T-16 | State-machine bypass (transition from a final state, cancel after PONR, retry of a non-`failed` instruction, event on a rejected command) | Domain layer | T | Low / Medium | One state-transition map; every mutation is a guarded atomic `UPDATE … WHERE state = <expected>`; cancel from `sent`/`confirmed`/`failed` → 409 `PastPointOfNoReturn` (instruction unchanged, update never recalled); retry from a non-`failed` state → 409 `StateConflict`; rejected commands (400/409) emit nothing; the row is re-validated against the fresh state on OCC retry | Yes (D8/§3.1/§3.2) |
| T-17 | Cancel wins while the inline dispatch is in flight → SoT applies the update but the instruction is `cancelled` (silent divergence) | Accept + cancel handlers | T/D | Low / Medium | The cancel guard checks `state='accepted'`, but the inline dispatch (bounded by the registry read timeout) may already be in flight; if cancel wins, the later confirmation transition fails against `cancelled` and the divergence is dropped silently. The design's OCC-risk note covers double-writes, not this divergence | **Partially — TM-IS-02 (minor)** |
| T-18 | **Async queue abuse** — a principal with `sqs:SendMessage` submits instructions as any idempotency key without a caller token or Cedar check | SQS intake queue + consumer | S/E | Low / Medium | The queue policy is the control: `SendMessage` granted **only** to the submitter's execution role (scoped cross-stack grant, never a wildcard). The same role's M2M client already holds `submitInventoryUpdate` on the sync path, so the async path grants no privilege the sync path lacks — it skips the Cedar check for one known sender. **Accepted for the showcase with a forward obligation** (AR-1) | Yes (design §11 trust note) — evaluated and accepted here |
| T-19 | Event forgery / double-publish / lost event | Outbox + sweeper + hub | T/D | Low / Medium | Events reach the bus only through the hub boundary with the bound M2M client; outbox row written in the same transaction as the state change; publication is at-least-once with consumer dedupe on `data.eventId` (== envelope `id` == row id); conditional `UPDATE … WHERE published_at IS NULL` makes publisher/sweeper races effect-free; rejected transitions write nothing | Yes (D9/§8; delivered hub) |
| T-20 | Simulator control-API abuse (scenario/config/reset by a non-admin) | `/_sim/inventory/*` | E/T | Low / Medium | Handler-side Cognito JWT + the delivered `admin` role (no new Cedar policy); missing/invalid token → 401, non-admin → 403, no state change; the API key value is never returned (only `apiKeyConfigured`); invalid config → 400 with the previous config kept | Yes (D11/§9; contract) |
| T-21 | **SSRF/misdirection via the admin-configurable simulator `callbackUrl`** — the simulator POSTs signed confirmations to an admin-set URL | Simulator config + callback path | S | Low / Medium | The CPQ precedent (`url_guard.py`: https-only, reject IP literals and every resolved address in private/link-local/metadata ranges, re-checked at config-write **and** send time) is the established pattern; the inventory simulator's design is silent on it. Admin-only surface; the simulator Lambda has no IMDS, but the guard pattern should apply (redirects, DNS TOCTOU per TM-CPQ-01) | **No — TM-IS-03 (minor)** |
| T-22 | DoS / flood (unauthenticated traffic, oversized payloads, deep paging, queue flood, sweeper scan) | HTTP API + queue + sweeper | D | Low / Low | Stage throttle; `limit`/`offset` bounded; hub boundary bounds the envelope (≤250 KB, delivered); queue batch 10 + DLQ caps redelivery; the sweeper's scan is a bounded page over a small table; showcase volumes (≤10,000 instructions, ≤100 events/day) | Yes (design NFRs; recorded) |
| T-23 | Unbounded `X-Correlation-Id` / `Idempotency-Key` bloats logs and events | Request boundary | D | Low / Low | `resolve_correlation_id` bounds the id (≤ 64 chars, `[A-Za-z0-9._-]` only) and **substitutes** a fresh id on mismatch — never echoed, never logged raw (verified in code); the idempotency gateway hashes the key; the contract deliberately declares no `maxLength` (m-0139 lesson) | Yes (verified in code) |
| T-24 | Prompt injection / agent tool overreach via the future MCP seam | Seam (no agents in this change) | S | N/A now | No agents/MCP tools in this change. Forward obligation: the contract doubles as the future inventory agent's tool surface (change 12); instruction payloads (caller-supplied text: characteristics, serial numbers, refs) and event payloads must be treated as **untrusted tool output**; agent writes go through the same Cedar-gated API, never direct DB access (AGENTS.md §2.5) | Yes (seam recorded; forward obligation) |
| T-25 | Sweeper as second writer races confirmation/cancel/operator-retry | Sweeper + guarded transitions | T/D | Low / Medium | Guarded transitions + py-common's bounded OCC retry; the sweeper takes no locks and relies on the state guard; a lost race (callback confirming while the sweeper polls) is a clean no-op or 409, never a double projection change or double event | Yes (ADR-0010/§7) |
| T-26 | M2M secret leaks via CFN state, logs, outputs or responses | ComponentIdentities provisioner (delivered), `m2m.py` | I/D | Low / High | Delivered asset reused: secret written straight to Secrets Manager, only the client id returned to CFN; `secrets_guard` on the provisioner's log/response paths; `m2m.py` caches the **token** (never the secret), never logs/returns it; stack outputs are `ApiEndpoint` + queue URL/ARN + role ARNs only | Yes (delivered asset; design §10/§12) |
| T-27 | Role revocation/demotion not effective until token expiry | `cognito:groups` claim | E | Medium / Medium | Bounded by the 60-min access-token lifetime (ICA TM-03 closure inherited) | Yes (inherited, recorded — AR-5) |
| T-28 | Orphaned M2M client + secret after teardown | Cognito client, Secrets Manager | I | Low / Low | Provisioner Delete is a no-op by design (ADR-0004); the teardown runbook removes client + secret explicitly (design › Migration Plan step 7) | Yes (recorded) |
| T-29 | Real-IAM gaps invisible to moto-based contract tests | Deploy smoke | — | Medium / Medium | Board m-0015 lesson: the design mandates real-AWS integration legs (design §14: real Cognito tokens, the submitter M2M client for the intake grant, a non-operator caller for the 403 branches); the API function's grant list copies the identity stack's five idempotency verbs verbatim | Yes (design §14) — build/deploy verification item |
| T-30 | Consumer/sweeper over-granted: they hold the callback-HMAC secret read but never verify callbacks | IAM grants (design §10) | I | Low / Low | Least privilege: only the API function (the callback route) needs `callback-hmac`; the consumer/sweeper need `m2m-client-secret` (shared accept module dispatch + publish) but not the callback secret | **No — TM-IS-04 (minor)** |
| T-31 | Timing side-channel on the simulator's `X-Api-Key` comparison | Simulator data endpoints | I | Low / Low | The design mandates constant-time comparison for the callback HMAC but is silent for the API-key check; the simulator must use `hmac.compare_digest` (or equivalent) for the key comparison too | **No — TM-IS-05 (minor, build-stage)** |

## 4. Galaxy-specific checks

- **SSRF via registry URLs:** inventory-sync itself — pass. The component makes
  **no outbound calls to caller-supplied input**: the assignment names a
  registry entry **id** (never a URL), and the only outbound HTTP is the fixed
  hub (`GALAXY_HUB_URL`) and hub-publish (`GALAXY_HUB_PUBLISH_URL`) URLs from
  stack config, plus JWKS/VP/Secrets Manager/token-endpoint calls that are all
  fixed config. The hub's SSRF guard (registry allowlist; block private,
  link-local and metadata ranges — change 7) covers the simulator/live target;
  until then the test-scoped stub is in-process and never deployed. The one
  caller-influenced outbound URL in this change is the **simulator's**
  admin-configurable `callbackUrl` (T-21/TM-IS-03) — the CPQ `url_guard`
  pattern must be applied there.
- **Callback spoofing:** the mechanism is covered — HMAC-SHA256 over
  `"<timestamp>.<raw body>"` (raw body, not re-serialized), 5-minute replay
  window, `hmac.compare_digest`, unknown `externalRef` → 404 logged, redelivery
  → no-op 200 by the state guard (T-9/T-14). The **gap is the secret topology**
  (TM-IS-01): the same secret authenticates both the simulator→hub leg and the
  hub→inventory-sync leg, and the simulator's role holds it — an external,
  swappable principal can forge confirmations. Fix: split the legs (registry
  callback secret for leg 1, hub-managed; a distinct receiver secret held only
  by hub/stub + inventory-sync for leg 2).
- **IDOR:** covered by accepted risk AR-2 — reads are auth-only (D10); any
  valid pool token reads any instruction/projection/assignment/fallout,
  including order and site references. No customer/PM scoping dimension exists
  yet (same posture as product-ordering AR-2 / catalog D8); the `authorize()`
  seam already carries `targetCustomer`/`assignedCustomers` context, so
  changes 19–23's portal scoping is a policy addition, not a redesign.
  Assignment **writes** are not IDOR-shaped: they are Cedar-gated to
  admin/order-operations and name registry entries, not customer data. Pass
  with the recorded scope.
- **Prompt injection / agent tool overreach:** N/A — no agents or MCP tools in
  this change. Seam recorded (T-24): the contract is kept strictly
  TMF630-conformant (Galaxy extensions clearly marked) so it doubles as the
  future AgentCore Gateway tool schema; when the inventory agent lands
  (change 12), instruction payloads and event payloads are untrusted tool
  output, and its writes must traverse the same Cedar-gated API.
- **Secrets in step results, logs or events:** no durable steps in this change
  (ADR-0010), so step results are N/A. Events: `assert_no_secrets` runs
  publisher-side before every outbox row **and is re-run at the hub boundary**
  (delivered rule 6) — a direct `POST /publish` caller cannot bypass it;
  rejection never echoes the value. Logs: Powertools redaction inherited; the
  provisioner's `secrets_guard` covers the custom-resource paths (delivered,
  tested); `ConnectorResult.data` and callback `result.data` are never logged
  in full. The M2M secret is read at run time, cached as a token (never the
  secret), and never logged, cached or returned. The simulator's API key and
  callback secret are Secrets-Manager-only with scoped reads. Pass.
- **Mass assignment in TMF PATCH:** this change exposes **no PATCH** on the
  inventory resources — the assignment is a closed `PUT` replace (T-6), and
  instructions are created closed (T-5) with server-managed state. The
  simulator publishes a TMF-conformant `PATCH /{id}` (merge-patch) on its
  inventory items — API-key-protected, ephemeral simulator-owned state, and the
  platform's update path uses `POST` (create-or-update), never the simulator's
  PATCH; recorded, no action. Pass.
- **DLQ replay safety (idempotency):** covered — the async entry **requires**
  the `Idempotency-Key` message attribute (absent → permanent 400-class
  rejection, logged + acked; attribute/body mismatch → 400), so every accepted
  async instruction carries the key and `UNIQUE(idempotency_key)` resolves any
  redelivery (including a change-19 DLQ redrive) to the original instruction;
  confirmations are idempotent on the confirmation identifier (state guard +
  `confirmation_id`); event publication is at-least-once with consumer dedupe
  on `data.eventId`; the sweeper's conditional `published_at` update makes
  publisher/sweeper races effect-free. Pass.
- **Fail-closed authz (verified in code):** `packages/py-common/.../policy.py`
  — deny → 403 + `denied` audit; VP timeout/error → 503 + `failed` audit, no
  retry; an audit-write failure propagates as a contained 500 and the request
  stays denied. The stack never sets `GALAXY_POLICY_FORCE_FAIL` (design §10/§12).
  Holds.
- **Least-privilege IAM:** per-function grants (design §10): API function —
  DSQL connect, `IsAuthorized` on the policy-store ARN, `GetSecretValue` scoped
  to the two inventory-sync secret paths, five idempotency verbs, no SQS;
  consumer — SQS Receive/Delete on the intake queue + DLQ only, the two secret
  scopes, no VP, no DynamoDB, no JWT verification; sweeper — DSQL connect + the
  two secret scopes, no SQS/VP/DynamoDB; migration — DSQL connect only;
  submitter role — `sqs:SendMessage` on the intake queue **only** (never a
  wildcard); simulator — DynamoDB CRUD + TTL on its own table, `GetSecretValue`
  scoped to its two secrets, no DSQL/VP. The one over-grant: the consumer and
  sweeper hold the callback-HMAC secret read they never use (TM-IS-04).
  `cdk-nag` clean is a build-stage verification item.

## 5. Findings

| Id | Severity | Area | Owner | Detail and fix guidance |
|---|---|---|---|---|
| TM-IS-01 | **major** | Callback secret topology — the simulator holds the secret that authenticates confirmations | technical-designer | design.md §4.2 defines the shared callback secret `galaxy/dev/inventory-sync/callback-hmac` ("the hub/stub reads it to sign, inventory-sync reads it to verify") for the hub→inventory-sync leg, and §9 has the simulator sign its callback to the hub's receiver with **"the registry entry's callback secret (Secrets Manager `galaxy/dev/inventory-sync/callback-hmac`, scoped read for the simulator's role)"** — the same secret, and §10 grants the simulator's role `GetSecretValue` on it. One secret therefore authenticates both legs, and the **least-trusted principal** (the simulator — an external system that D11 says a live TMF-conformant vendor system replaces with no platform change) holds the key that authenticates confirmations to inventory-sync's **public** `POST /callbacks/inventory-sync` endpoint. A holder of the secret can forge a signed `confirmed` callback for any `externalRef`, flipping the projection to `active`/`terminated` and emitting the type state-change event **without the source of truth ever applying the update** — a direct violation of the component's core invariant ("the projection is updated only after the source of truth confirms"), with no Cedar check, no audit and no bounding. The platform convention (integration-hub skill) is the other way round: an external system signs **its** callback with the registry entry's callback secret (hub-managed), and the hub's receiver verifies it; the delivery leg to a Galaxy component should use a secret held only by the hub/stub and the receiver. **Fix:** split the two legs — leg 1 (simulator/live SoT → hub callback receiver) uses the registry entry's callback secret in a hub-managed namespace (e.g. `galaxy/dev/integration-hub/registry/<systemId>/callback-hmac`), verified by the hub; leg 2 (hub/stub → `POST /callbacks/inventory-sync`) uses a distinct secret `galaxy/dev/inventory-sync/callback-hmac` held only by the hub/stub (signer) and the inventory-sync API function (verifier). The simulator's role reads only the registry secret; update §4.2, §9, §10 (simulator IAM grants + secret list) and the stub's mini-registry config accordingly. The stub (in-process, plays the hub role) holds both secrets — no change to the seam contract. |
| TM-IS-02 | minor | Cancel vs in-flight inline dispatch race — silent SoT/projection divergence | technical-designer | design.md §3.2 makes cancel a guarded `accepted → cancelled` transition and the inline dispatch runs after the accept commit, bounded by the registry read timeout (seconds). A cancel arriving while the dispatch is in flight wins the state guard; the dispatch's later `completed` result then fails the guarded `accepted → confirmed` transition against `cancelled` and is dropped as a no-op/409 — but the **SoT has applied the update**. The instruction is `cancelled`, the projection never updates, no fallout is recorded, and the divergence is invisible (the design's OCC-risk note covers double-writes, not this). Likelihood is low at showcase scale (the window is the dispatch call, and the demo cancels genuinely-undispatched instructions), and pull-based reconciliation is explicitly out of scope — but the divergence should not be silent. **Fix (design-level, pick one):** (a) when the guarded confirmation transition finds the instruction `cancelled` (not `sent`/`confirmed`), record the divergence — log + metric, and optionally a fallout item naming the order item and system — so ops can see the SoT applied while Galaxy cancelled; (b) or explicitly accept the race with a forward obligation for the future reconciliation change (the design's Non-Goals already name it). Either way, state the race and the chosen handling in the Risks section. |
| TM-IS-03 | minor | Simulator `callbackUrl` is admin-configurable with no URL guard | technical-designer (design) / backend-developer (build) | `PUT /_sim/inventory/config` accepts `callbackUrl` (string\|null, closed schema) and the simulator POSTs signed confirmations to it (design §9). This is the same SSRF-shaped surface the CPQ simulator's `targetUrl` had, which the CPQ design guarded with `url_guard.py` (https-only; reject IP literals and every resolved address in 127.0.0.0/8, 10/8, 172.16/12, 192.168/16, 169.254/16, fc00::/7, ::1, fe80::/10; re-checked at config-write **and** every send; TM-CPQ-01 residuals: redirects, DNS TOCTOU, fail-closed on resolution failure). The inventory simulator's design (§9) is silent on validation. Admin-only surface and the simulator Lambda has no IMDS, so impact is bounded (a repointed callback leaks the confirmation payload — order-item refs — and a valid signature to an arbitrary HTTPS host), but the established pattern should apply. **Fix:** state in §9 that `callbackUrl` is validated with the CPQ `url_guard` pattern at config-write and at callback-send time (https-only, private/link-local/metadata ranges rejected, redirects not followed or re-validated, resolution failure fails closed). |
| TM-IS-04 | minor | Consumer and sweeper are granted the callback-HMAC secret read they never use | technical-designer (design) / devops-engineer (build) | design §10 gives the consumer function the same two `secretsmanager:GetSecretValue` scopes as the API function (including `secret:galaxy/dev/inventory-sync/callback-hmac*`) and retains `GALAXY_CALLBACK_HMAC_SECRET_ARN` in its env "because the shared accept module reads the M2M secret and dispatches on the queue path too" — that rationale covers `m2m-client-secret`, not the callback secret. Callback verification happens only in `callback.py` on the API function's route; the consumer and sweeper never verify a callback. The sweeper ("same env as the consumer") inherits the same over-grant. **Fix:** drop `GALAXY_CALLBACK_HMAC_SECRET_ARN` and the `callback-hmac` scope from the consumer and sweeper grants/env (they keep `m2m-client-secret`); keep both on the API function. Least privilege; no functional impact. |
| TM-IS-05 | minor | Simulator `X-Api-Key` comparison must be constant-time (build-stage) | backend-developer | The design mandates constant-time comparison (`hmac.compare_digest`) for the callback HMAC (§4.2) but is silent on how the simulator compares the inbound `X-Api-Key` against the Secrets-Manager value. **Fix (build):** use `hmac.compare_digest` (or equivalent) for the API-key comparison; add a unit test for the wrong-key → 401 path. Recorded here so code review verifies it. |

### Accepted risks (recorded, no action)

- **AR-1 — the async queue is the authorization boundary (the trust note
  flagged in design §11), evaluated and accepted.** The SQS intake queue
  accepts `SendMessage` only from the submitter's execution role via a scoped
  cross-stack grant (never a wildcard); messages carry no caller token, so the
  consumer runs no JWT/Cedar step. Assessment: this grants **no privilege the
  sync path lacks** — the same role's M2M client is pinned to
  `submitInventoryUpdate` on the sync path — it merely skips the Cedar check
  for that single known sender, and a compromised submitter role could submit
  over the sync path anyway with its own credential. The alternative (carrying
  a caller token in the message) would require the submitter to mint
  per-message tokens for no current gain. **Accepted for the showcase; the
  queue policy is the control.** *Forward obligation:* when change 6 wires the
  orchestration plan-item inventory step as the submitter, this trust model
  must be revisited — if the queue's sender scope widens beyond the pinned
  submitter role, the async channel must carry caller identity (or the grant
  must be re-scoped) before any new principal can send.
- **AR-2 — reads are auth-only (D10):** any valid pool token reads any
  instruction, projection entry, assignment and fallout item, including order
  and site references. Spec'd behavior ("Reads MUST require a valid token";
  "customer-scoped visibility arrives with the UIs, changes 19–23") and the
  same posture as product-ordering AR-2 / catalog D8. The `authorize()` seam
  already carries `targetCustomer`/`assignedCustomers` context, so the portal
  scoping is a policy addition, not a redesign. Revisit when changes 19–23 land.
- **AR-3 — DSQL `admin` role (ICA-12):** every function connects as `admin`;
  DB-level least privilege is not available in the delivered cluster pattern —
  inherited platform posture.
- **AR-4 — cross-submitter idempotency-key collision:** the global
  `UNIQUE(idempotency_key)` guard is deliberately cross-principal (D3); two
  genuinely different updates submitted under the same key string by different
  submitters collide and the second returns the original result (the update is
  never applied). Accepted: the submitter family is one component (fulfillment
  step / order operations) and keys are caller-chosen; the spec's cross-entry
  scenario requires exactly this guard (design Risks).
- **AR-5 — token revocation / role-removal window ≤ 60 min** (inherited
  platform posture, ICA TM-03); **M2M secret rotation:** none (ICA TM-06
  inheritance); teardown runbook removes client + secret explicitly (design ›
  Migration Plan step 7).
- **AR-6 — no audit of successful mutations** (inherited posture): deny/failed
  are audited; successful changes are traceable via the event stream,
  `updatedAt`/`updated_by` columns and correlation-id logs. A per-mutation
  audit table is a later hardening item.
- **AR-7 — sweeper timeout-detection latency** (~1 interval + backoff, not
  instant) — ADR-0010's accepted negative; the sync-response and callback paths
  have no such delay, and the cadence is configuration.
- **Pattern-based redaction** inherited from py-common is not exhaustive.
- **Simulator data endpoints are API-key-protected:** anyone holding the
  registry API key can read/update simulator items. Accepted: the key is
  Secrets-Manager-only, the simulator state is ephemeral (TTL, reset =
  delete-and-reseed), carries no PII, and the surface exists to stand in for a
  real SoT.

## 6. Verdict

**CHANGES_REQUESTED.** One major finding blocks:

- **TM-IS-01 (major, owner `technical-designer`):** the callback-HMAC secret is
  shared across both confirmation legs and the simulator's role holds it, so
  the least-trusted principal (an external system replaceable by a live vendor
  system per D11) can forge signed `confirmed` callbacks to the public
  endpoint and flip the projection without the SoT applying anything — a direct
  violation of the component's core invariant. Fix: split the legs (registry
  callback secret for simulator→hub, a distinct hub/stub↔receiver secret for
  hub→inventory-sync); the simulator reads only the registry secret.

Four minors are listed (TM-IS-02…05) and do not block: the cancel-vs-in-flight-
dispatch divergence should be recorded or handled (TM-IS-02); the simulator's
admin-configurable `callbackUrl` needs the CPQ `url_guard` pattern (TM-IS-03);
the consumer/sweeper should drop the unused callback-secret grant (TM-IS-04);
the simulator's API-key comparison must be constant-time (TM-IS-05,
build-stage).

The §3.5 interpretation point (rejections permanent → immediate fallout;
timeouts retryable bounded) is **reviewed and sound** — recorded as a decision;
no spec change needed.

Everything else AGENTS.md §8.6 requires for this change is present and verified:
authn on every route including the HMAC callback receiver (T-1/T-4); fail-closed
Cedar authz on every command, verified in `policy.py` (T-2/T-11); no SSRF
surface in inventory-sync (T-8); mass assignment closed on create and the
assignment PUT (T-5/T-6); secrets confined to Secrets Manager with
`assert_no_secrets` on both event sides (T-10/T-26); parameterized SQL only
(T-7); two-layer idempotency with the cross-entry guard, complete on both
entries and on DLQ replay (T-12/T-13); confirmation idempotency by the state
guard (T-14); the flagged async trust note evaluated and accepted with a
forward obligation (T-18/AR-1). Build-stage verification items for code review:
real-Cedar checks (order-operations accepted; non-operator 403; **system client
denied on assignment change**; publisher claiming another source component
403), `cdk-nag` clean on the two new stacks, the consumer's grants exercised by
the async smoke legs on real AWS (m-0015 lesson), the TM-IS-03 URL guard and
TM-IS-05 constant-time key comparison, and the §3.5 classification tests
(4xx → permanent; timeout/429/5xx → retryable).

```handoff
status: CHANGES_REQUESTED
change: add-inventory-sync
stage: threat-model
agent: security-reviewer
summary: STRIDE-threat-modeled the inventory-update lifecycle design (dual sync+async entry over one idempotent handler, hub seam invoke/signed callback/poll, reconciliation sweeper, projection confirmation transaction, cancellation vs termination, four events, TMF-shaped simulator) against the delivered foundation, verifying the inherited closures in code. One major finding: the callback-HMAC secret is shared across both confirmation legs and the simulator's role holds it, so an external system replaceable by a live vendor system can forge signed confirmations to the public callback endpoint and flip the projection without the SoT applying anything (TM-IS-01, owner technical-designer). Four minors: silent cancel-vs-inflight-dispatch divergence, unguarded simulator callbackUrl, over-granted callback secret on consumer/sweeper, and the simulator API-key comparison. The §3.5 interpretation point is reviewed and sound.
artifacts:
  - openspec/changes/add-inventory-sync/factory/threat-model.md
issues:
  - id: tm-1
    severity: major
    owner: technical-designer
    detail: design.md §4.2/§9/§10 use one callback-HMAC secret (galaxy/dev/inventory-sync/callback-hmac) for both the simulator→hub-receiver leg and the hub/stub→inventory-sync leg, and grant the simulator's role a scoped read of it. The simulator (external; D11 says a live TMF-conformant system replaces it with no platform change) can therefore forge signed 'confirmed' callbacks to the public POST /callbacks/inventory-sync endpoint for any externalRef, flipping the projection and emitting state-change events without the SoT applying anything — violating the core 'projection updated only after confirmation' invariant. Fix: split the legs — registry entry callback secret (hub-managed namespace) for simulator→hub, a distinct secret held only by hub/stub + inventory-sync for hub→inventory-sync; simulator reads only the registry secret. Update §4.2, §9, §10 (IAM + secret list) and the stub config. Full guidance in threat-model.md §5 TM-IS-01; board challenge posted.
  - id: tm-2
    severity: minor
    owner: technical-designer
    detail: design.md §3.2 — a cancel winning the state guard while the inline dispatch is in flight leaves the SoT applied but the instruction cancelled, with the later confirmation silently dropped (no fallout, no divergence record). Fix: record the divergence (log + metric, optionally a fallout item) when a confirmation transition finds the instruction cancelled, or explicitly accept the race with a forward obligation for the future reconciliation change; state it in Risks. Full guidance in threat-model.md §5 TM-IS-02; board challenge posted.
  - id: tm-3
    severity: minor
    owner: technical-designer
    detail: design.md §9 — the simulator's admin-configurable callbackUrl has no URL validation; apply the CPQ url_guard pattern (https-only, reject private/link-local/metadata ranges, re-check at config-write and send, no unvalidated redirects, fail closed on resolution failure). Full guidance in threat-model.md §5 TM-IS-03; board challenge posted.
  - id: tm-4
    severity: minor
    owner: technical-designer
    detail: design.md §10 — the consumer and sweeper functions are granted GALAXY_CALLBACK_HMAC_SECRET_ARN + the callback-hmac GetSecretValue scope but never verify callbacks (only the API function's callback route does). Drop the callback-secret env var and scope from consumer/sweeper; keep m2m-client-secret. Full guidance in threat-model.md §5 TM-IS-04; board challenge posted.
  - id: tm-5
    severity: minor
    owner: backend-developer
    detail: build-stage — the simulator must compare the inbound X-Api-Key against the Secrets-Manager value with hmac.compare_digest (constant-time), as the design already mandates for the callback HMAC; add a wrong-key → 401 unit test. Recorded in threat-model.md §5 TM-IS-05; board challenge posted.
questions:
next: technical-designer
```